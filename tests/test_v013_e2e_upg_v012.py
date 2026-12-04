"""v0.13 end to end, the v0.12.0 side of tests/test_v013_e2e_upgrade.py (upgrade from real v0.12 data, rollback to
v0.12 and back).

v0.12.0's own code - the package of the release commit 69745f2, taken from git (:func:`v012_source`,
read-only use of git) - runs in a child process (:func:`run_v012`): its MainWindow offscreen, its scheduler and its
``--worker`` children on the fake sites of tests/test_v012_e2e_sites.py, on one %APPDATA% and one download directory.
It performs a list of steps (:func:`_steps`: subscribe, 暂停 in the 订阅 window, updates, links pasted into the input
box, 暂停队列, ★ / 标签 / seen, 删除到回收站 and 重建索引 in 已下载内容, the 订阅 / 已下载内容 / 已删除的作品
windows, 清理, a listing marker written with v0.12's own marker API) and reports what it saw; at the end it quits like
the app (``_shutdown``: tasks.json, waits, index).

Only the standard library is imported at module level: the child imports this module with v0.12's package first
on ``sys.path``.  In the child the recycle bin is a folder of the test (``trash._shell_recycle`` moves the files
there), message boxes answer at once, registry writes are refused (and reported), the scheduler's network probe says
the network is up and the daily platform probe is off; the child and its worker children refuse any network but this
machine's (``test_v012_e2e_sites._guard_sockets`` / ``child_main``).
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
V012_COMMIT = "69745f283770f7f161079ed59023c67b5760f120"      # v0.12.0
STEPS_ENV, RESULT_ENV, BIN_ENV = "OG_E2E_STEPS", "OG_E2E_RESULT", "OG_E2E_BIN"


def v012_source(dest: Path) -> Path | None:
    """The archived package in ``dest`` is the v0.12.0 package (``git archive`` of the release commit, read-only use of git); None
    when git or the commit is not available here."""
    dest = Path(dest)
    if (dest / ARCHIVE_PACKAGE / "__init__.py").is_file():
        return dest
    try:
        p = subprocess.run(["git", "-C", str(SITES.ROOT), "archive", "--format=tar", V012_COMMIT, ARCHIVE_PACKAGE],
                           capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode != 0 or not p.stdout:
        return None
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(p.stdout)) as tar:
        tar.extractall(dest, filter="data")
    init = (dest / ARCHIVE_PACKAGE / "__init__.py").read_text("utf-8")
    return dest if '"0.12.0"' in init else None


def run_v012(code_root: Path, env: dict, site, netlog: Path, steps: dict, tmp: Path, timeout: float = 300) -> dict:
    """Run :func:`v012_main` (v0.12's MainWindow, offscreen, its own scheduler and workers) with ``steps``.  ``env``:
    the child's environment (``conftest.make_child_env(appdata)``: %APPDATA%, the session's %USERPROFILE%); only
    ``code_root`` and tests/ are on its path.  Returns its result (``error`` holds a traceback when it failed)."""
    tmp = Path(tmp)
    tmp.mkdir(parents=True, exist_ok=True)
    sp, rp = tmp / "steps.json", tmp / "result.json"
    sp.write_text(json.dumps(steps, ensure_ascii=False), "utf-8")
    rp.unlink(missing_ok=True)
    env = {k: v for k, v in env.items() if k not in ("PYTHONPATH", "PYTEST_CURRENT_TEST")}
    env.update({"QT_QPA_PLATFORM": "offscreen", "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "OG_VISITOR": "0",
                "OG_XHS_BROWSER": "0", SITES.SITE_ENV: str(site.path), SITES.NETLOG_ENV: str(netlog),
                STEPS_ENV: str(sp), RESULT_ENV: str(rp), BIN_ENV: str(tmp / "bin")})
    code = ("import sys; sys.path[:0] = [{root!r}, {tests!r}]; import test_v013_e2e_upg_v012 as D; D.v012_main()"
            ).format(root=str(code_root), tests=str(TESTS))
    p = subprocess.run([sys.executable, "-X", "utf8", "-c", code], env=env, cwd=str(tmp), capture_output=True,
                       timeout=timeout)
    try:
        res = json.loads(rp.read_text("utf-8"))
    except (OSError, ValueError):
        res = {"error": "no result"}
    if p.returncode != 0 or res.get("error"):
        err = p.stderr.decode("utf-8", "replace")[-4000:]
        res["error"] = (res.get("error") or "") + f"\n[exit {p.returncode}]\n" + err
    return res


# ====================================================================== the child
def v012_main() -> None:
    """The child: v0.12's MainWindow runs ``$OG_E2E_STEPS`` and writes ``$OG_E2E_RESULT`` (then a hard exit, as the
    GUI test scripts do)."""
    import traceback

    SITES._guard_sockets(os.environ.get(SITES.NETLOG_ENV, ""))
    result: dict = {"error": "", "runs": [], "states": [], "notices": [], "balloons": [], "registry": []}
    try:
        _guard_registry(result["registry"])
        steps = json.loads(Path(os.environ[STEPS_ENV]).read_text("utf-8"))
        _steps(steps, result)
    except BaseException:  # noqa: BLE001 - reported to the test
        result["error"] = traceback.format_exc()
    Path(os.environ[RESULT_ENV]).write_text(json.dumps(result, ensure_ascii=False, indent=1), "utf-8")
    sys.stdout.flush()
    os._exit(0)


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


def _steps(steps: dict, result: dict) -> None:
    import dataclasses

    from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton

    app = QApplication.instance() or QApplication([sys.argv[0]])
    import cozone
    from cozone.core import scheduler as S
    from cozone.core import trash
    from cozone.core.settings import Settings
    from cozone.gui.main_window import MainWindow

    result["version"] = cozone.__version__
    code_root = Path(cozone.__file__).resolve().parents[1]
    S.worker_command = lambda: (SITES.worker_command(code_root), None)
    # the scheduler's network probe (a DNS lookup after a TRANSIENT failure): the network is up here
    S.net_reachable = lambda target: True
    bin_dir = Path(os.environ[BIN_ENV])
    trash._shell_recycle = _fake_bin(bin_dir)
    trash.recycle_guard = lambda path, size=None, _cache=None: None
    QMessageBox.information = lambda *a, **k: None
    QMessageBox.warning = lambda *a, **k: None
    QMessageBox.critical = lambda *a, **k: None
    QMessageBox.question = lambda *a, _yes=QMessageBox.Yes, **k: _yes
    s = Settings.load()
    for k, v in (steps.get("settings") or {}).items():
        if hasattr(s, k):
            setattr(s, k, v)
    s.sleep = {p: 0.0 for p in s.sleep}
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
                  and not (batch and set(getattr(w, "_auto_batch", set())) & ids), 90)
        if not ok:
            raise RuntimeError("v0.12 tasks did not finish: "
                               + repr([(t.spec.url, t.status, t.message) for t in tasks]))
        quiet_index()

    def report(tasks) -> list:
        return [{"url": t.spec.url, "status": t.status, "ok": t.ok, "skip": t.skip, "fail": t.fail,
                 "message": t.message, "folder": t.folder, "kind": t.spec.kind, "login": bool(t.spec.cookies),
                 "log": "\n".join(str(m) for _ts, _lv, m in t.logs)} for t in tasks]

    def new_tasks(before) -> list:
        return [t for i, t in list(w.sched.tasks.items()) if i not in before]

    def library_window():
        dlg = w._open_library()
        if dlg is None:
            raise RuntimeError("v0.12: 已下载内容 did not open: " + repr(result["notices"][-3:]))
        if not dlg.wait_idle(20):
            raise RuntimeError("v0.12: 已下载内容 stayed busy")
        return dlg

    def item_ids(step) -> list:
        lib = w.library
        if step.get("work_ids"):
            want = set(step["work_ids"])
            return sorted(i for i in lib.item_ids() if lib.row(i)["work_id"] in want)
        return sorted(lib.item_ids(step["platform"], step["author"]))[:int(step.get("n", 1))]

    def state() -> dict:
        lib = w.library
        posts = []
        for i in lib.item_ids():
            r = lib.row(i)
            posts.append({"work_id": r["work_id"], "folder": r["folder"], "favorite": bool(r["favorite"]),
                          "is_new": bool(r["is_new"]), "added_at": r["added_at"], "tags": lib.tags_of(i),
                          "caption": r["caption"] if "caption" in r.keys() else None,
                          "files": sorted(Path(f["path"]).name for f in lib.files_of(i))})
        return {"subs": [dict(dataclasses.asdict(x), key=x.key) for x in w.subs.items],
                "new_counts": lib.new_counts(), "posts": posts,
                "tasks": [{"url": t.spec.url, "status": t.status, "message": t.message, "kind": t.spec.kind,
                           "priority": t.priority, "login": bool(t.spec.cookies)} for t in w.sched.tasks.values()],
                "queue_paused": bool(w.sched.paused)}

    try:
        for step in steps.get("steps") or []:
            op = step["op"]
            if op == "add":
                sub, created = w.subs.add(step["url"], step.get("name", ""))
                result["runs"].append({"op": "add", "url": step["url"], "created": created,
                                       "key": sub.key if sub else ""})
            elif op == "update":                     # the timer / tray path (auto) or 更新选中 (manual)
                subs = list(w.subs.items) if step.get("all") else [w.subs.find(u) for u in step["urls"]]
                before = set(w.sched.tasks)
                added = w.update_subscriptions([x for x in subs if x is not None], auto=step.get("auto", True))
                tasks = new_tasks(before)
                leave = set(step.get("leave") or ())     # (tasks that cannot start here: not waited for)
                if step.get("settle", True):
                    settle([t for t in tasks if t.spec.url not in leave], batch=not leave)
                result["runs"].append({"op": "update", "added": list(added), "tasks": report(tasks)})
            elif op == "paste":                      # links pasted into the input box, 「开始下载」
                before = set(w.sched.tasks)
                w.input.setPlainText("\n".join(step["urls"]))
                w._add_tasks()
                tasks = new_tasks(before)
                if step.get("settle", True):
                    settle(tasks)
                result["runs"].append({"op": "paste", "tasks": report(tasks)})
            elif op == "queue":                      # 暂停队列 / 继续队列
                w._set_paused(bool(step.get("paused", True)))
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
            elif op == "marker":                     # a listing marker as v0.12's engines write it (its own API)
                from cozone.engines.common import INCOMPLETE_FILE, IncompleteMarker

                now = time.time()
                fields = dict(step.get("fields") or {})
                fields.update({k: int(now + float(v)) for k, v in (step.get("times") or {}).items()})
                IncompleteMarker(Path(step["folder"])).set(step.get("reason", ""), **fields)
                result["runs"].append({"op": "marker",
                                       "text": (Path(step["folder"]) / INCOMPLETE_FILE).read_text("utf-8")})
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
                result["runs"].append({"op": "rebuild", "done": done, "hint": dlg.hint.text()})
            elif op == "library":                    # 已下载内容: what the window lists
                dlg = library_window()
                result["runs"].append({"op": "library", "status": dlg.status.text(),
                                       "rows": [{"work_id": r.get("work_id"), "author": r.get("author"),
                                                 "platform": r.get("platform")} for r in dlg.rows]})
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
                rows = dlg.table.rowCount()
                texts = [[dlg.table.item(r, c).text() if dlg.table.item(r, c) else ""
                          for c in range(dlg.table.columnCount())] for r in range(rows)]
                result["runs"].append({"op": "subs_window", "rows": texts,
                                       "buttons": sorted(b.text() for b in dlg.findChildren(QPushButton)
                                                         if b.isVisible())})
                dlg.close()
            elif op == "state":
                result["states"].append(state())
            elif op == "cleanup":                    # 维护 → 清理: what it would remove
                from cozone.core import cleanup
                from cozone.core.settings import app_dir

                plan = cleanup.scan(w.s.out_dir, app_dir())
                result["cleanup"] = [it.path for c in plan.categories for it in c.items]
            else:
                raise ValueError(f"unknown step {op!r}")
    finally:
        for name in ("_subs_dlg", "_lib_dlg"):
            dlg = getattr(w, name, None)
            if dlg is not None:
                dlg.close()
        app.processEvents()
        w.hide()
        w._shutdown()                                # the app's own exit: scheduler, tasks.json, waits, index


# ====================================================================== self-test
def test_the_childs_recycle_bin_moves_and_never_deletes(og_tmp):
    """``_fake_bin``: what v0.12's 「删除到回收站」 sends lands in the test's folder, numbered (a second file of the
    same name never replaces the first), and nothing is gone."""
    src = og_tmp / "a"
    src.mkdir()
    for n, body in (("x.jpg", b"1"), ("y.txt", b"2")):
        (src / n).write_bytes(body)
    recycle = _fake_bin(og_tmp / "bin")
    assert recycle([str(src / "x.jpg"), str(src / "y.txt")]) == 0
    (src / "x.jpg").write_bytes(b"3")
    assert recycle([str(src / "x.jpg")]) == 0
    assert sorted(p.name for p in src.iterdir()) == []
    assert {p.name: p.read_bytes() for p in (og_tmp / "bin").iterdir()} == {"0_x.jpg": b"1", "1_y.txt": b"2",
                                                                            "2_x.jpg": b"3"}
