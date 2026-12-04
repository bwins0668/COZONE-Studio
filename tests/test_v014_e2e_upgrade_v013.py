"""v0.14 end to end, the helpers of tests/test_v014_e2e_upgrade.py (upgrade from real v0.13 data, rollback to v0.13 and
forward again): v0.13.0's own app in a child process, and the worker children of the v0.14 side.

* v0.13.0's code - the package of the release commit 64574b0, taken from git (:func:`v013_source`,
  read-only use of git) - runs in a child process (:func:`run_v013`): its MainWindow offscreen, its scheduler and its
  ``--worker`` children (``test_v012_e2e_sites.child_main``: the fake B站 / 微博 / X) on one %APPDATA% and one download
  directory.  It performs a list of steps (:func:`_steps`: subscribe, 暂停 in the 订阅 window, updates, links pasted
  into the input box, 暂停队列 / 继续队列, 继续 / 重试 / 暂停 of tasks, ★ / 标签 / seen, 删除到回收站 and 重建索引 in
  已下载内容, the 订阅 / 已下载内容 / 已删除的作品 / 维护 windows, 清理, the task list as shown, its settings, its
  extractor updater against a fake PyPI on 127.0.0.1) and reports what it saw; at the end it quits like the app
  (``_shutdown``: tasks.json, waits, index).  Like the app it routes the updated extractors first
  (``updater.bootstrap``).  In the child the recycle bin is a folder of the test, message boxes answer at once (their
  texts are reported), registry writes are refused, the network probe says the network is up and the daily platform
  probe is off; the child and its workers refuse any network but this machine's.
* :func:`worker_command` / :func:`child_main`: the v0.14 worker the scheduler of the test process starts - the fake
  B站 / 微博 / X of test_v012_e2e_sites, a fake YouTube (both extractors, described in the JSON file ``$OG_E2E_YT``;
  the streams come from a fake googlevideo on 127.0.0.1, tests/yt_local.py), nothing fake for BT (the real libtorrent
  engine, on 127.0.0.1 only: OG_BT_LOOPBACK).  The spec is read the way the real ``--worker`` reads it (``os.read`` on
  fd 0, which stays open as a BT task's control channel) and handed on to the real ``cozone.__main__.main()``.

Only the standard library is imported at module level: the children import this module with its selected package
first on ``sys.path``.
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import test_v012_e2e_sites as SITES
from tools.archive_package import ARCHIVE_PACKAGE

__builtins__ = SITES.driver_builtins()

TESTS = Path(__file__).resolve().parent
V013_COMMIT = "64574b0ff11609a2724f2b707628a06665888a70"      # v0.13.0
STEPS_ENV, RESULT_ENV, BIN_ENV = "OG_E2E_STEPS", "OG_E2E_RESULT", "OG_E2E_BIN"
YT_ENV, YT_LOG_ENV = "OG_E2E_YT", "OG_E2E_YT_LOG"


def v013_source(dest: Path) -> Path | None:
    """The archived package in ``dest`` is the v0.13.0 package (``git archive`` of the release commit, read-only use of git); None
    when git or the commit is not available here."""
    dest = Path(dest)
    if (dest / ARCHIVE_PACKAGE / "__init__.py").is_file():
        return dest
    try:
        p = subprocess.run(["git", "-C", str(SITES.ROOT), "archive", "--format=tar", V013_COMMIT, ARCHIVE_PACKAGE],
                           capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode != 0 or not p.stdout:
        return None
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(p.stdout)) as tar:
        tar.extractall(dest, filter="data")
    init = (dest / ARCHIVE_PACKAGE / "__init__.py").read_text("utf-8")
    return dest if '"0.13.0"' in init else None


def run_v013(code_root: Path, env: dict, site, netlog: Path, steps: dict, tmp: Path, timeout: float = 420) -> dict:
    """Run :func:`v013_main` (v0.13's MainWindow, offscreen, its own scheduler and workers) with ``steps``.  ``env``:
    the child's environment (like ``conftest.make_child_env(appdata)``); only ``code_root`` and tests/ are on its
    path.  Returns its result (``error`` holds a traceback when it failed, or where the child stopped)."""
    tmp = Path(tmp)
    tmp.mkdir(parents=True, exist_ok=True)
    sp, rp = tmp / "steps.json", tmp / "result.json"
    sp.write_text(json.dumps(steps, ensure_ascii=False), "utf-8")
    rp.unlink(missing_ok=True)
    env = {k: v for k, v in env.items() if k not in ("PYTHONPATH", "PYTEST_CURRENT_TEST")}
    env.update({"QT_QPA_PLATFORM": "offscreen", "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "OG_VISITOR": "0",
                "OG_XHS_BROWSER": "0", SITES.SITE_ENV: str(site.path), SITES.NETLOG_ENV: str(netlog),
                STEPS_ENV: str(sp), RESULT_ENV: str(rp), BIN_ENV: str(tmp / "bin"), "NO_PROXY": "127.0.0.1,localhost"})
    code = ("import sys; sys.path[:0] = [{root!r}, {tests!r}]; import test_v014_e2e_upgrade_v013 as D; D.v013_main()"
            ).format(root=str(code_root), tests=str(TESTS))
    p = subprocess.run([sys.executable, "-X", "utf8", "-c", code], env=env, cwd=str(tmp), capture_output=True,
                       timeout=timeout)
    try:
        res = json.loads(rp.read_text("utf-8"))
    except (OSError, ValueError):
        res = {"error": "no result"}
    if res.get("partial"):
        n = int(res.get("done_steps") or 0)
        ops = [s.get("op") for s in steps.get("steps") or []]
        res["error"] = (res.get("error") or "") + f"\n[the child ended after {n} of {len(ops)} steps: {ops[:n + 1]}]"
    if p.returncode != 0 or res.get("error"):
        err = p.stderr.decode("utf-8", "replace")[-4000:]
        res["error"] = (res.get("error") or "") + f"\n[exit {p.returncode}]\n" + err
    return res


# ====================================================================== the v0.13 child
def v013_main() -> None:
    """The child: v0.13's MainWindow runs ``$OG_E2E_STEPS`` and writes ``$OG_E2E_RESULT`` (then a hard exit, as the
    GUI test scripts do)."""
    import traceback

    SITES._guard_sockets(os.environ.get(SITES.NETLOG_ENV, ""))
    result: dict = {"error": "", "runs": [], "states": [], "notices": [], "balloons": [], "boxes": [],
                    "registry": []}
    try:
        _guard_registry(result["registry"])
        steps = json.loads(Path(os.environ[STEPS_ENV]).read_text("utf-8"))
        _steps(steps, result)
    except BaseException:  # noqa: BLE001 - reported to the test
        result["error"] = traceback.format_exc()
    _write(result)
    sys.stdout.flush()
    os._exit(0)


def _write(result: dict, partial: bool = False) -> None:
    """The result file (``partial``: after a step, marked unfinished - the end writes it once more)."""
    data = dict(result, partial=True) if partial else result
    p = Path(os.environ[RESULT_ENV])
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, default=str), "utf-8")
    os.replace(tmp, p)


def _guard_registry(seen: list) -> None:
    """The real registry is never written from the child: every write function refuses and is reported."""
    try:
        import winreg
    except ImportError:
        return

    def refuse(name):
        def blocked(*a, **k):
            seen.append(name)
            raise PermissionError(f"e2e child: no registry writes ({name})")
        return blocked
    for name in ("CreateKey", "CreateKeyEx", "DeleteKey", "DeleteKeyEx", "DeleteValue", "SetValue", "SetValueEx"):
        if hasattr(winreg, name):
            setattr(winreg, name, refuse(name))


def _fake_bin(folder: Path):
    """The recycle bin of the child: the files are moved into ``folder`` (numbered, never deleted)."""
    folder.mkdir(parents=True, exist_ok=True)

    def recycle(paths) -> int:
        for p in paths:
            os.replace(p, folder / f"{len(os.listdir(folder))}_{os.path.basename(p)}")
        return 0
    return recycle


def _listing(folder: Path) -> list[str]:
    """Every file below ``folder`` (relative, '/' separated), sorted."""
    if not folder.is_dir():
        return []
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file())


def _steps(steps: dict, result: dict) -> None:
    import dataclasses

    from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton

    app = QApplication.instance() or QApplication([sys.argv[0]])
    import cozone
    from cozone.core import updater as U

    U.bootstrap()                                    # (the app's start routes the updated extractors first)
    from cozone.core import scheduler as S
    from cozone.core import trash
    from cozone.core.settings import Settings, app_dir
    from cozone.gui.main_window import MainWindow

    result["version"] = cozone.__version__
    code_root = Path(cozone.__file__).resolve().parents[1]
    S.worker_command = lambda: (SITES.worker_command(code_root), None)
    S.net_reachable = lambda target: True
    bin_dir = Path(os.environ[BIN_ENV])
    trash._shell_recycle = _fake_bin(bin_dir)
    trash.recycle_guard = lambda path, size=None, _cache=None: None
    boxes = result["boxes"]

    def box(kind):
        def show(*a, **k):
            texts = [str(x) for x in a if isinstance(x, str)]
            boxes.append([kind] + texts)
            return QMessageBox.Yes if kind == "question" else None
        return show
    for kind in ("information", "warning", "critical", "question"):
        setattr(QMessageBox, kind, box(kind))
    s = Settings.load()
    result["load_errors"] = list(getattr(s, "load_errors", ()) or ())
    for k, v in (steps.get("settings") or {}).items():
        if hasattr(s, k):
            setattr(s, k, v)
    s.sleep = {p: 0.0 for p in s.sleep}
    if steps.get("settings") is not None:
        s.save()
    w = MainWindow(s)
    w._health_timer.stop()                           # (the daily platform probe would ask the real sites)
    w._tray_message = lambda title, text, force=False: result["balloons"].append([title, text])
    real_notify = w.notify

    def notify(text, *a, **k):
        result["notices"].append(str(text))
        return real_notify(text, *a, **k)
    w.notify = notify
    if w._indexer is not None:
        w._indexer.retry_after = 0.01

    def pump(pred, timeout=120.0) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            app.processEvents()
            if pred():
                return True
            time.sleep(0.01)
        return pred()

    def quiet_index() -> None:
        idx, n = w._indexer, [0, -1]

        def quiet():
            cur = idx.processed + idx.errors
            n[0] = n[0] + 1 if (idx.idle() and cur == n[1]) else 0
            n[1] = cur
            return n[0] >= 20
        if idx is not None:
            pump(quiet, 30)

    def settle(tasks, batch: bool = True) -> None:
        """Until ``tasks`` ended, were recorded and (``batch``) their batch settled; then the index is quiet."""
        ids = {t.id for t in tasks}
        ok = pump(lambda: all(not t.unfinished for t in tasks) and ids <= w._sub_done
                  and not (batch and set(getattr(w, "_auto_batch", set())) & ids), 120)
        if not ok:
            raise RuntimeError("v0.13 tasks did not finish: "
                               + repr([(t.spec.url, t.status, t.message) for t in tasks]))
        quiet_index()

    def report(tasks) -> list:
        return [{"url": t.spec.url, "platform": t.spec.platform, "status": t.status, "ok": t.ok, "skip": t.skip,
                 "fail": t.fail, "message": t.message, "folder": t.folder, "kind": t.spec.kind,
                 "login": bool(t.spec.cookies), "retries": t.retries,
                 "log": "\n".join(str(m) for _ts, _lv, m in t.logs)} for t in tasks]

    def new_tasks(before) -> list:
        return [t for i, t in list(w.sched.tasks.items()) if i not in before]

    def by_url(urls) -> list:
        """The newest task of each link."""
        out = []
        for u in urls:
            found = [t for t in w.sched.tasks.values() if t.spec.url == u]
            if not found:
                raise RuntimeError(f"no task of {u!r}: {[t.spec.url for t in w.sched.tasks.values()]}")
            out.append(found[-1])
        return out

    def library_window():
        dlg = w._open_library()
        if dlg is None:
            raise RuntimeError("v0.13: 已下载内容 did not open: " + repr(result["notices"][-3:]))
        if not dlg.wait_idle(20):
            raise RuntimeError("v0.13: 已下载内容 stayed busy")
        return dlg

    def item_ids(step) -> list:
        lib = w.library
        want = set(step["work_ids"])
        return sorted(i for i in lib.item_ids() if lib.row(i)["work_id"] in want)

    def state() -> dict:
        lib = w.library
        posts = []
        for i in lib.item_ids():
            r = lib.row(i)
            posts.append({"work_id": r["work_id"], "platform": r["platform"], "author": r["author"],
                          "folder": r["folder"], "favorite": bool(r["favorite"]), "is_new": bool(r["is_new"]),
                          "added_at": r["added_at"], "tags": lib.tags_of(i),
                          "files": sorted(Path(f["path"]).name for f in lib.files_of(i))})
        return {"subs": [dict(dataclasses.asdict(x), key=x.key) for x in w.subs.items],
                "new_counts": lib.new_counts(), "posts": posts,
                "tasks": [{"url": t.spec.url, "platform": t.spec.platform, "status": t.status, "message": t.message,
                           "kind": t.spec.kind, "priority": t.priority, "login": bool(t.spec.cookies),
                           "folder": t.folder, "out_dir": t.spec.out_dir} for t in w.sched.tasks.values()],
                "queue_paused": bool(w.sched.paused)}

    def table_rows(table) -> list:
        return [[table.item(r, c).text() if table.item(r, c) else "" for c in range(table.columnCount())]
                for r in range(table.rowCount())]

    try:
        for step in steps.get("steps") or []:
            op = step["op"]
            n_notes, n_boxes = len(result["notices"]), len(boxes)
            if op == "add":
                sub, created = w.subs.add(step["url"], step.get("name", ""))
                result["runs"].append({"op": "add", "url": step["url"], "created": created,
                                       "key": sub.key if sub else ""})
            elif op == "update":                     # the timer / tray path (auto) or 更新选中 (manual)
                subs = list(w.subs.items) if step.get("all") else [w.subs.find(u) for u in step["urls"]]
                before = set(w.sched.tasks)
                added = w.update_subscriptions([x for x in subs if x is not None], auto=step.get("auto", True))
                tasks = new_tasks(before)
                if step.get("settle", True):
                    settle(tasks)
                result["runs"].append({"op": "update", "added": list(added), "tasks": report(tasks),
                                       "last_queue": dict(getattr(w, "_last_queue", None) or {}),
                                       "notices": result["notices"][n_notes:]})
            elif op == "paste":                      # links pasted into the input box, 「开始下载」
                before = set(w.sched.tasks)
                w.input.setPlainText("\n".join(step["urls"]))
                w._add_tasks()
                tasks = new_tasks(before)
                if step.get("settle", True):
                    settle(tasks)
                result["runs"].append({"op": "paste", "tasks": report(tasks), "boxes": boxes[n_boxes:],
                                       "left": w.input.toPlainText(), "notices": result["notices"][n_notes:]})
            elif op == "queue":                      # 暂停队列 / 继续队列
                w._set_paused(bool(step.get("paused", True)))
            elif op in ("resume", "retry", "pause"):     # a task's 继续 / 重试 / 暂停
                tasks = by_url(step["urls"])
                for t in tasks:
                    getattr(w.sched, op)(t.id)
                if step.get("settle", True):
                    settle(tasks, batch=False)
                result["runs"].append({"op": op, "tasks": report(tasks)})
            elif op == "wait":                       # until these tasks ended (the queue ran them)
                tasks = by_url(step["urls"])
                settle(tasks, batch=False)
                result["runs"].append({"op": "wait", "tasks": report(tasks)})
            elif op == "override":                   # 订阅 window, 「下载内容…」 → OK (its store call)
                n = w.subs.set_override([w.subs.find(u).key for u in step["urls"]], step.get("images"),
                                        step.get("videos"), step.get("max_height"))
                result["runs"].append({"op": "override", "n": n})
            elif op == "sub_pause":                  # 订阅 window, right-click 暂停 / 恢复
                dlg = w._open_subscriptions()
                n = dlg.set_paused([w.subs.find(u) for u in step["urls"]], bool(step.get("paused", True)))
                result["runs"].append({"op": "sub_pause", "n": n, "status": dlg.status.text()})
                dlg.close()
            elif op == "site":
                Path(os.environ[SITES.SITE_ENV]).write_text(json.dumps(step["data"], ensure_ascii=False), "utf-8")
            elif op in ("star", "tag", "seen"):
                ids = item_ids(step)
                if not ids:
                    raise RuntimeError(f"{op}: no post for {step!r}")
                if op == "star":
                    w.library.set_favorite(ids)
                elif op == "tag":
                    w.library.add_tags(ids, step["tag"])
                else:
                    w.library.mark_seen(ids)
                result["runs"].append({"op": op, "work_ids": [w.library.row(i)["work_id"] for i in ids]})
            elif op == "delete":                     # 已下载内容: 删除到回收站
                dlg = library_window()
                want = set(step["work_ids"])
                rows = [r for r in dlg.rows if r["work_id"] in want]
                if len(rows) != len(want):
                    raise RuntimeError(f"delete: {sorted(want)} not all shown: {[r['work_id'] for r in dlg.rows]}")
                started = dlg.delete_selected(rows, confirm=False)
                done = pump(lambda d=dlg: d._op is None, 60)
                dlg.wait_idle(20)
                quiet_index()
                result["runs"].append({"op": "delete", "started": started, "done": done,
                                       "bin": sorted(os.listdir(bin_dir)) if bin_dir.is_dir() else []})
            elif op == "rebuild":                    # 已下载内容: 重建索引
                dlg = library_window()
                dlg.rebuild()
                done = pump(lambda d=dlg: d._scan is None, 120)
                dlg.wait_idle(20)
                result["runs"].append({"op": "rebuild", "done": done, "hint": dlg.hint.text(),
                                       "boxes": boxes[n_boxes:]})
            elif op == "library":                    # 已下载内容: what the window lists and its platform filter
                dlg = library_window()
                result["runs"].append({"op": "library", "status": dlg.status.text(),
                                       "platforms": [[dlg.platform.itemText(i), dlg.platform.itemData(i)]
                                                     for i in range(dlg.platform.count())],
                                       "rows": [{"work_id": r.get("work_id"), "author": r.get("author"),
                                                 "platform": r.get("platform"), "folder": r.get("folder")}
                                                for r in dlg.rows]})
            elif op == "deleted":                    # 已下载内容 → 整理 → 已删除的作品
                dlg = library_window()
                d = dlg.open_deleted()
                result["runs"].append({"op": "deleted", "status": d.status.text(),
                                       "records": [{"folder": Path(r["folder"]).name, "names": list(r["names"])}
                                                   for r in d.records]})
                d.close()
            elif op == "subs_window":                # the 订阅 window as it opens
                dlg = w._open_subscriptions()
                app.processEvents()
                result["runs"].append({"op": "subs_window", "rows": table_rows(dlg.table),
                                       "header": [dlg.table.horizontalHeaderItem(c).text()
                                                  for c in range(dlg.table.columnCount())],
                                       "status": dlg.status.text(),
                                       "buttons": sorted(b.text() for b in dlg.findChildren(QPushButton)
                                                         if b.isVisible())})
                dlg.close()
            elif op == "tasks_view":                 # the task list as it shows (every column of every row)
                pump(lambda: False, 0.5)             # (the rows come with the queued change events)
                m = w.model
                rows = []
                for r in range(m.rowCount()):
                    st = m.rows[r]
                    cells = [m.data(m.index(r, c)) for c in range(m.columnCount())]
                    rows.append({"url": st.spec.url, "platform": st.spec.platform, "status": st.status,
                                 "message": st.message, "folder": st.folder,
                                 "cells": [c if isinstance(c, str) else repr(c) for c in cells]})
                result["runs"].append({"op": "tasks_view", "rows": rows, "status_bar": w.statusBar().currentMessage(),
                                       "queue_paused": bool(w.sched.paused)})
            elif op == "state":
                result["states"].append(state())
            elif op == "cleanup":                    # 维护 → 清理: what it would remove (as the dialog scans it)
                from cozone.core import cleanup

                exclude = [str(t.folder) for t in w.sched.tasks.values() if t.unfinished and t.folder]
                plan = cleanup.scan(w.s.out_dir, app_dir(), exclude_dirs=exclude)
                result["runs"].append({"op": "cleanup", "exclude": exclude,
                                       "items": [[c.key, it.path] for c in plan.categories for it in c.items]})
            elif op == "maintenance":                # 维护: 存储占用 and 清理 as the window shows them
                from cozone.gui.maintenance_dialog import MaintenanceDialog

                dlg = MaintenanceDialog(w.s, w.library, w.sched, w)
                try:
                    dlg.wait_idle(60)
                    usage = [{k: r.get(k) for k in ("name", "files", "posts", "bytes")} for r in dlg.usage_rows]
                    usage_text = table_rows(dlg.table)
                    dlg.rescan()
                    dlg.wait_idle(60)
                    plan = dlg.plan
                    cats = {c.key: [it.path for it in c.items] for c in (plan.categories if plan else [])}
                    checked = dlg.selected_keys()
                    result["runs"].append({"op": "maintenance", "usage": usage, "usage_text": usage_text,
                                           "plan": cats, "checked": checked, "total": dlg.clean_total.text()})
                finally:
                    dlg.close()
                    dlg.deleteLater()
            elif op == "daily":                      # the window's minute timer: the day's snapshot of ★ / 标签 / 新
                w._daily_tick()
                result["runs"].append({"op": "daily", "userdata": _listing(app_dir() / "userdata")})
            elif op == "settings":                   # settings.json as v0.13 reads it now
                t = Settings.load()
                result["runs"].append({"op": "settings", "errors": list(getattr(t, "load_errors", ()) or ()),
                                       "values": {k: getattr(t, k) for k in step.get("keys") or ()
                                                  if hasattr(t, k)}})
            elif op == "updater":                    # the extractor updater (更新 dialog), a fake PyPI given
                out: dict = {"op": "updater"}
                if step.get("pypi"):
                    U.SOURCES = [{"name": "pypi.org", "json": step["pypi"] + "/pypi/{pkg}/json",
                                  "files": step["pypi"] + "/files/"}]
                    U._proxies = lambda: None
                    U._preferred_source = None
                    U._latest_cache.clear()
                if step.get("check"):
                    got: list = []
                    th = U.start_background_check(got.append, force=True)
                    th.join(120)
                    out["check"] = got[0] if got else None
                if step.get("apply"):
                    out["apply"] = U.apply_updates(None, out.get("check"))
                if step.get("prune"):
                    U.PRUNE_GRACE = 0                # (as when the grace period of an hour has passed)
                    U._prune_stale()
                ext = U.extractors_dir()
                out.update({"record": U._read_record(), "active_dirs": U.active_dirs(),
                            "active": {k: list(v) for k, v in U.active_versions().items()},
                            "dirs": sorted(p.name for p in ext.iterdir() if p.is_dir())})
                result["runs"].append(out)
            else:
                raise ValueError(f"unknown step {op!r}")
            result["done_steps"] = result.get("done_steps", 0) + 1
            _write(result, partial=True)             # (a crash later still shows how far it got)
    finally:
        for name in ("_subs_dlg", "_lib_dlg"):
            dlg = getattr(w, name, None)
            if dlg is not None:
                dlg.close()
        app.processEvents()
        w.hide()
        w._shutdown()                                # the app's own exit: scheduler, tasks.json, waits, index
        _drain(app)


def _drain(app) -> None:
    """What the app does after its event loop (gui/app.py, qthreads' exit hook): pending dialogs and threads finish
    before the process goes - a QThread still running when Qt is torn down aborts the process (0xC0000409)."""
    from PySide6.QtCore import QCoreApplication, QEvent

    for mod, fn in (("mw_dialogs", "drain_pending_dialogs"), ("mw_health", "drain_orphans")):
        try:
            getattr(__import__(f"cozone.gui.{mod}", fromlist=[fn]), fn)()
        except Exception:  # noqa: BLE001 - an older tree may lack one of them
            pass
    try:
        from cozone.gui import qthreads

        qthreads.cancel_orphans()
        qthreads.wait_orphans(5000)
    except Exception:  # noqa: BLE001
        pass
    end = time.monotonic() + 0.3
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


# ====================================================================== the v0.14 worker children
def worker_command(code_root: Path | str = SITES.ROOT) -> list[str]:
    """The v0.14 worker the scheduler starts (``scheduler.worker_command`` returns ``(this, None)``)."""
    code = ("import sys; sys.path[:0] = [{root!r}, {tests!r}]; import test_v014_e2e_upgrade_v013 as D; "
            "raise SystemExit(D.child_main())").format(root=str(code_root), tests=str(TESTS))
    return [sys.executable, "-X", "utf8", "-c", code]


def child_main() -> int:
    """The worker subprocess: guard, the spec read as ``--worker`` reads it, the fakes of its platform, then the real
    ``cozone.__main__.main()`` with ``--worker`` (it gets the spec already read; a BT task's fd 0 stays the
    scheduler's pipe, its control channel)."""
    # Upgrade e2e flows (test_v014_e2e_upgrade / test_v021_result_e2e) pin the in-process
    # current code to the legacy sandbox profile so the archived old versions and the
    # current code agree on one %APPDATA%\<name>; their worker children must do the same.
    # An archived old tree has no cozone.core.legacy_names: skip then.
    if os.environ.get("OG_E2E_LEGACY_PROFILE") == "1":
        try:
            from cozone.core import legacy_names
            legacy_names.profile_directory = legacy_names.legacy_profile_directory
        except ImportError:
            pass
    SITES._guard_sockets(os.environ.get(SITES.NETLOG_ENV, ""))
    from cozone.core import worker_proc

    head = worker_proc.read_spec()
    try:
        spec = json.loads(head)
    except ValueError:
        spec = {}
    url, platform = str(spec.get("url") or ""), str(spec.get("platform") or "")
    from cozone.core.updater import bootstrap

    bootstrap()                                      # (main() does it again: the updated extractors, before any import)
    if platform == "youtube":
        _youtube(json.loads(Path(os.environ[YT_ENV]).read_text("utf-8")), url)
    elif platform != "bt":
        try:
            site = json.loads(Path(os.environ[SITES.SITE_ENV]).read_text("utf-8"))
        except (KeyError, OSError, ValueError):
            site = {}
        from cozone.engines import bilibili_engine as BLE
        from cozone.engines import weibo_engine as WBE
        from cozone.engines import x_engine as XE

        SITES._bili(site, BLE)
        SITES._weibo(site, WBE)
        SITES._x(site, XE, url)
        if "x.com/" not in url.lower():
            SITES._hold(site, url)
    worker_proc.read_spec = lambda *a, **k: head
    sys.argv = [sys.argv[0], "--worker"]
    from cozone.__main__ import main

    return int(main() or 0)


class _Patch:
    """The part of pytest's monkeypatch that ``yt_local.FakeYouTube`` uses (a worker child has no pytest)."""

    @staticmethod
    def setattr(obj, name, value) -> None:
        setattr(obj, name, value)


class _Logged(list):
    """A list that also appends each item to the YouTube request log (``$OG_E2E_YT_LOG``): ``<what> <item>``."""

    def __init__(self, what: str, url: str):
        super().__init__()
        self.what, self.url = what, url

    def append(self, item) -> None:
        super().append(item)
        log = os.environ.get(YT_LOG_ENV, "")
        if log:
            with open(log, "a", encoding="utf-8") as f:
                f.write(json.dumps([self.what, item if isinstance(item, str) else list(item), self.url]) + "\n")


def _listed(YT, d: dict):
    return YT.Listed([YT.Page(p) for p in d.get("pages") or [[]]], title=d.get("title", ""),
                     webpage_url=d.get("webpage_url", ""), meta=d.get("meta") or {})


def _youtube(desc: dict, url: str) -> None:
    """The fake YouTube of this worker (``yt_local.FakeYouTube``) from ``desc``: ``videos`` {id: an info dict, or
    {"error": text} raised as yt-dlp's ExtractorError}, ``listings`` {key: {pages, title, webpage_url, meta} or
    {"tabs": [[name, {...}], ...]}}; the solver checks pass and the waits between videos are skipped (as
    yt_local.World does).  Every video extraction and listing page request goes into ``$OG_E2E_YT_LOG``."""
    import yt_local as YT
    from yt_dlp.utils import ExtractorError

    from cozone.engines import js_runtime
    from cozone.engines import youtube_engine as YE

    fake = YT.FakeYouTube(_Patch())
    fake.calls = _Logged("video", url)
    fake.page_log = _Logged("page", url)
    for vid, info in (desc.get("videos") or {}).items():
        if isinstance(info, dict) and "error" in info:
            fake.videos[vid] = ExtractorError(info["error"], expected=True, video_id=vid)
        else:
            info["_format_sort_fields"] = tuple(info.get("_format_sort_fields") or ())
            fake.videos[vid] = info
    for key, item in (desc.get("listings") or {}).items():
        if "tabs" in item:
            fake.listings[key] = [(name, _listed(YT, d)) for name, d in item["tabs"]]
        else:
            fake.listings[key] = _listed(YT, item)
    js_runtime.runtime_status = lambda: dict(YT.SOLVER_OK)
    YE.YouTubeEngine._solver_runs = lambda self: None
    YE._sleep = lambda s: None
    os.environ["NO_PROXY"] = "127.0.0.1,localhost"


# ====================================================================== self-tests
def test_the_childs_recycle_bin_moves_and_never_deletes(og_tmp):
    """``_fake_bin``: what v0.13's 「删除到回收站」 sends lands in the test's folder, numbered, and nothing is gone."""
    src = og_tmp / "a"
    src.mkdir()
    for n, body in (("x.jpg", b"1"), ("y.txt", b"2")):
        (src / n).write_bytes(body)
    recycle = _fake_bin(og_tmp / "bin")
    assert recycle([str(src / "x.jpg"), str(src / "y.txt")]) == 0
    assert sorted(p.name for p in src.iterdir()) == []
    assert {p.name: p.read_bytes() for p in (og_tmp / "bin").iterdir()} == {"0_x.jpg": b"1", "1_y.txt": b"2"}


def test_the_fake_youtube_description_comes_back_in_a_worker(og_tmp, monkeypatch):
    """``_youtube``: a description written by the test (videos, an error, a channel without a tab and a playlist)
    is the fake the worker child installs - the same listings, the same info dicts, the error as ExtractorError."""
    pytest = __import__("pytest")
    YT = pytest.importorskip("yt_local")
    from yt_dlp.extractor.youtube import YoutubeIE, YoutubeTabIE

    entries = [YT.entry(v) for v in ("aa_1-bbbbbb", "cc-2_dddddd")]
    desc = {"videos": {"aa_1-bbbbbb": YT.video_info("aa_1-bbbbbb", []), "cc-2_dddddd": {"error": "Join this channel"}},
            "listings": {"/@t": {"tabs": [["videos", {"pages": [entries], "title": "t - Videos"}]]},
                         "/playlist?list=PL1": {"pages": [entries[:1]], "title": "列表", "meta": {"id": "PL1"}}}}
    for cls in (YoutubeIE, YoutubeTabIE):                     # (_youtube patches the classes for good)
        monkeypatch.setattr(cls, "_real_extract", cls._real_extract)
    from cozone.engines import js_runtime
    from cozone.engines import youtube_engine as YE

    monkeypatch.setattr(js_runtime, "runtime_status", js_runtime.runtime_status)
    monkeypatch.setattr(YE.YouTubeEngine, "_solver_runs", YE.YouTubeEngine._solver_runs)
    monkeypatch.setattr(YE, "_sleep", YE._sleep)
    monkeypatch.setenv("NO_PROXY", os.environ.get("NO_PROXY", ""))
    monkeypatch.setenv(YT_LOG_ENV, str(og_tmp / "yt.log"))
    _youtube(json.loads(json.dumps(desc)), "https://www.youtube.com/@t")
    assert js_runtime.runtime_status()["ok"] and YE._sleep(30) is None
    from yt_dlp import YoutubeDL

    with YoutubeDL({"quiet": True, "extract_flat": "in_playlist", "skip_download": True}) as ydl:
        got = ydl.extract_info("https://www.youtube.com/playlist?list=PL1", download=False)
    assert [e["id"] for e in got["entries"]] == ["aa_1-bbbbbb"] and got["title"] == "列表"
    lines = [json.loads(ln) for ln in (og_tmp / "yt.log").read_text("utf-8").splitlines()]
    assert lines and lines[0][0] == "page"
