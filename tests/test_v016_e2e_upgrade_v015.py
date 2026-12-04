"""v0.16 end to end, the helpers of tests/test_v016_e2e_upgrade.py (upgrade from real v0.15 data, rollback to v0.15 and
forward again): v0.15.0's own app in a child process, the worker children of both sides and a fake Instagram.

* v0.15.0's code - the package of the release commit 6c76890, taken from git (:func:`v015_source`,
  read-only use of git) - runs in a child process (:func:`run_v015`): its MainWindow offscreen, its scheduler, its
  bulk queue and its ``--worker`` children on one %APPDATA% and one download directory.  It performs a list of steps
  (:func:`_steps`: subscribe, updates, links pasted into the input box, 暂停队列 / 继续队列, 继续 / 暂停 of tasks, bulk
  imports and 暂停批次 / 恢复批次, the 批量管理 / 订阅 / 维护 windows, the task list as shown, its settings) and reports
  what it saw; at the end it quits like the app (``_shutdown``: bulk checkpoint, tasks.json, waits).  In the child the
  recycle bin is a folder of the test, message boxes answer at once (their texts are reported), registry writes are
  refused, the network probe says the network is up and the daily platform probe is off.
* :func:`worker_command` / :func:`child_main`: the worker either side's scheduler starts - the real
  ``cozone --worker`` of the tree first on its path, with the fake B站 / X / 微博 of tests/test_v012_e2e_sites.py
  and a fake Instagram (:func:`_instagram`: the anonymous web API the real Instagram engine reads - profile pages, the
  GraphQL timeline and post queries, a CDN - described in the JSON file ``$OG_E2E_IG``; every media file it serves is
  recorded in the folder ``log`` of that file, one small file per request).  The children refuse any network but this
  machine's (``SITES._guard_sockets``).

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
from urllib.parse import urlparse

import test_v012_e2e_sites as SITES
from tools.archive_package import ARCHIVE_PACKAGE

__builtins__ = SITES.driver_builtins()

TESTS = Path(__file__).resolve().parent
V015_COMMIT = "6c768900806486694dc6d27a98ea26b83821eb1a"      # v0.15.0
STEPS_ENV, RESULT_ENV, BIN_ENV = "OG_E2E_STEPS", "OG_E2E_RESULT", "OG_E2E_BIN"
IG_ENV = "OG_E2E_IG"
IG_CDN = "scontent-og.cdninstagram.com"
LSD = '<script>"LSD",[],{"token":"lsd-e2e"}</script>'


def v015_source(dest: Path) -> Path | None:
    """The archived package in ``dest`` is the v0.15.0 package (``git archive`` of the release commit, read-only use of git); None
    when git or the commit is not available here."""
    dest = Path(dest)
    if (dest / ARCHIVE_PACKAGE / "__init__.py").is_file():
        return dest
    try:
        p = subprocess.run(["git", "-C", str(SITES.ROOT), "archive", "--format=tar", V015_COMMIT, ARCHIVE_PACKAGE],
                           capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode != 0 or not p.stdout:
        return None
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(p.stdout)) as tar:
        tar.extractall(dest, filter="data")
    init = (dest / ARCHIVE_PACKAGE / "__init__.py").read_text("utf-8")
    return dest if '"0.15.0"' in init else None


def run_v015(code_root: Path, env: dict, steps: dict, tmp: Path, timeout: float = 420) -> dict:
    """Run :func:`v015_main` (v0.15's MainWindow, offscreen, its own scheduler, bulk queue and workers) with
    ``steps``.  ``env``: the child's environment (its %APPDATA% and the fakes' files); only ``code_root`` and tests/ are
    on its path.  Returns its result (``error`` holds a traceback when it failed, or where the child stopped)."""
    tmp = Path(tmp)
    tmp.mkdir(parents=True, exist_ok=True)
    sp, rp = tmp / "steps.json", tmp / "result.json"
    sp.write_text(json.dumps(steps, ensure_ascii=False), "utf-8")
    rp.unlink(missing_ok=True)
    env = {k: v for k, v in env.items() if k not in ("PYTHONPATH", "PYTEST_CURRENT_TEST")}
    env.update({"QT_QPA_PLATFORM": "offscreen", "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "OG_VISITOR": "0",
                "OG_XHS_BROWSER": "0", STEPS_ENV: str(sp), RESULT_ENV: str(rp), BIN_ENV: str(tmp / "bin"),
                "NO_PROXY": "127.0.0.1,localhost"})
    code = ("import sys; sys.path[:0] = [{root!r}, {tests!r}]; import test_v016_e2e_upgrade_v015 as D; D.v015_main()"
            ).format(root=str(code_root), tests=str(TESTS))
    p = subprocess.run([sys.executable, "-X", "utf8", "-c", code], env=env, cwd=str(tmp), capture_output=True,
                       timeout=timeout)
    try:
        res = json.loads(rp.read_text("utf-8"))
    except (OSError, ValueError):
        res = {"error": "no result"}
    if res.get("partial") or p.returncode != 0:
        n = int(res.get("done_steps") or 0)
        ops = [s.get("op") for s in steps.get("steps") or []]
        res["error"] = (res.get("error") or "") + (f"\n[the child ended after {n} of {len(ops)} steps: {ops[:n + 1]}"
                                                   f"{'' if res.get('partial') else ', then at its exit'}]")
    if p.returncode != 0 or res.get("error"):
        err = p.stderr.decode("utf-8", "replace")[-4000:]
        res["error"] = (res.get("error") or "") + f"\n[exit {p.returncode}]\n" + err
    return res


# ====================================================================== the fake Instagram (test side)
class IGSite:
    """The fake Instagram the worker children serve (``$OG_E2E_IG``): ``data["users"]`` {name: {id, posts, page,
    wall, cut, refuse, missing}} and ``data["posts"]`` {code: {t, user, gated}} (single posts); :meth:`save` writes
    it.  The grid comes in pages of ``page`` posts; ``wall`` = HTTP 429 for every page that starts at or after that
    post, ``cut`` = a field_exception there (``refuse``: on the first page), ``missing`` = no such account.  Every
    media file served is one file in ``log``."""

    def __init__(self, path: Path, log: Path):
        self.path, self.log = Path(path), Path(log)
        self.log.mkdir(parents=True, exist_ok=True)
        self.data: dict = {"users": {}, "posts": {}, "log": str(self.log)}
        self.save()

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), "utf-8")
        os.replace(tmp, self.path)

    def user(self, name: str, n: int, tag: str, *, page: int = 4, t0: int = 1767000000, **flags) -> list[str]:
        """An account of ``n`` posts (newest first, codes ``tag`` + number); returns their codes."""
        codes = [f"{tag}{i:04d}" for i in range(n)]
        self.data["users"][name] = {"id": str(5100000000 + len(self.data["users"]) + 1), "page": page,
                                    "posts": [{"code": c, "t": t0 - i * 86400} for i, c in enumerate(codes)], **flags}
        self.save()
        return codes

    def set(self, name: str, **flags) -> None:
        """Change an account (``wall=None`` lifts a wall)."""
        self.data["users"][name].update(flags)
        self.save()

    def newer(self, name: str, n: int, tag: str) -> list[str]:
        """``n`` new posts on top of an account's grid (codes ``tag`` + number); returns their codes."""
        u = self.data["users"][name]
        top = max((p["t"] for p in u["posts"]), default=1767000000)
        codes = [f"{tag}{i:04d}" for i in range(n)]
        u["posts"] = [{"code": c, "t": top + (n - i) * 86400} for i, c in enumerate(codes)] + u["posts"]
        self.save()
        return codes

    def posts(self, codes: list[str], *, user: str = "og_bulk", gated: bool = False, t0: int = 1766000000) -> list:
        """Single posts (links ``/p/<code>/``) of ``user``; ``gated``: hidden from visitors (needs a login)."""
        for i, c in enumerate(codes):
            self.data["posts"][c] = {"t": t0 - i * 3600, "user": user, "gated": gated}
        self.save()
        return [f"https://www.instagram.com/p/{c}/" for c in codes]

    def fetched(self) -> list[str]:
        """The media links served so far, in the order they were asked for."""
        out = []
        for f in sorted(self.log.glob("*.txt")):
            try:
                out.append(f.read_text("utf-8").strip())
            except OSError:
                pass
        return out


def media_url(code: str) -> str:
    return f"https://{IG_CDN}/v/{code}.jpg"


# ====================================================================== the fake Instagram (worker side)
_FETCHES = [0]


def _note_fetch(folder: str, url: str) -> None:
    if not folder:
        return
    _FETCHES[0] += 1
    name = f"{time.time_ns():020d}_{os.getpid()}_{_FETCHES[0]}.txt"
    try:
        Path(folder, name).write_text(url, "utf-8")
    except OSError:
        pass


def _instagram(desc: dict, IE, IA) -> None:
    """The fake Instagram of this worker: ``instagram_engine.make_session`` answers like Instagram's anonymous web
    API (``ig_api.IGClient``), ``ig_api.time`` without its pauses (the client waits 30 / 90 s on a 429)."""
    users = desc.get("users") or {}
    posts: dict = {}
    for name, u in users.items():
        for p in u.get("posts") or []:
            posts[p["code"]] = dict(p, user=name)
    for code, p in (desc.get("posts") or {}).items():
        posts[code] = dict(p, code=code)
    by_id = {IA.shortcode_to_id(c): c for c in posts}
    by_uid = {str(u["id"]): name for name, u in users.items()}
    log = str(desc.get("log") or "")

    def node(p: dict) -> dict:
        return {"code": p["code"], "pk": IA.shortcode_to_id(p["code"]), "taken_at": int(p["t"]), "media_type": 1,
                "image_versions2": {"candidates": [{"url": media_url(p["code"]), "width": 640, "height": 640}]},
                "user": {"username": p.get("user") or "og_bulk"}}

    def field_exception():
        return SITES._Resp(200, body={"data": None, "errors": [{"message": "field_exception (e2e)", "code": 1}]})

    def timeline(var: dict):
        name = by_uid.get(str(var.get("owner_id") or ""))
        u = users.get(name or "")
        if u is None:
            return field_exception()
        after = var.get("after")
        start = int(str(after)[1:]) if after else 0
        if u.get("refuse") and start == 0:
            return field_exception()
        if u.get("wall") is not None and start >= int(u["wall"]):
            return SITES._Resp(429, text="")
        if u.get("cut") is not None and start >= int(u["cut"]):
            return field_exception()
        mine = u.get("posts") or []
        end = min(start + max(1, int(u.get("page") or 4)), len(mine))
        info = {"has_next_page": end < len(mine)}
        if end < len(mine):
            info["end_cursor"] = f"c{end}"
        conn = {"edges": [{"node": node(dict(p, user=name))} for p in mine[start:end]], "page_info": info}
        return SITES._Resp(200, body={"data": {"xdt_get_owner_to_timeline_media_logged_out": conn}})

    def respond(method, url, kw):
        u = urlparse(url)
        host, path = (u.hostname or "").lower(), u.path
        if host == IG_CDN:
            _note_fetch(log, url)
            return SITES._Resp(200, content=SITES.IMG + url.encode("utf-8"), url=url)
        if host != "www.instagram.com":
            return SITES._Resp(404, text="")
        if method == "POST" and path == "/api/graphql":
            body = kw.get("data") or {}
            op = str(body.get("fb_api_req_friendly_name") or "")
            try:
                var = json.loads(body.get("variables") or "{}")
            except ValueError:
                var = {}
            if op == IA.Q_TIMELINE:
                return timeline(var)
            if op == IA.Q_POST:
                p = posts.get(by_id.get(str(var.get("media_id") or ""), ""))
                if p is None or p.get("gated"):
                    return SITES._Resp(200, body={"data": {"xig_polaris_media": {}}})
                return SITES._Resp(200, body={"data": {"xig_polaris_media": {"if_not_gated_logged_out": node(p)}}})
            return SITES._Resp(200, body={"data": None, "errors": [{"message": "unknown operation"}]})
        parts = [x for x in path.split("/") if x]
        if parts == ["instagram"]:
            return SITES._Resp(200, text=f"<html>{LSD}</html>")
        if len(parts) == 1 and parts[0] in users and not users[parts[0]].get("missing"):
            uid = users[parts[0]]["id"]
            return SITES._Resp(200, text=f'<html>{LSD}<script>{{"profile_id":"{uid}","is_private":false}}</script>'
                                         '</html>')
        return SITES._Resp(404, text="")

    IA.time = SITES._FastTime()
    IE.make_session = lambda spec, headers=None: SITES._Session(respond)


# ====================================================================== the worker children (both trees)
def worker_command(code_root: Path | str = SITES.ROOT) -> list[str]:
    """The worker a scheduler starts (``scheduler.worker_command`` returns ``(this, None)``): ``code_root``'s own
    ``cozone --worker`` with the fakes."""
    code = ("import sys; sys.path[:0] = [{root!r}, {tests!r}]; import test_v016_e2e_upgrade_v015 as D; "
            "raise SystemExit(D.child_main())").format(root=str(code_root), tests=str(TESTS))
    return [sys.executable, "-X", "utf8", "-c", code]


def child_main() -> int:
    """The worker subprocess: guard, the fake sites of its platform, then the real ``cozone.__main__.main()`` with
    ``--worker`` and the TaskSpec from stdin."""
    # Upgrade e2e flows (test_v01[2346]_e2e_upgrade) pin the in-process current code to the
    # legacy sandbox profile so the archived old versions and the current code agree on one
    # %APPDATA%\<name>; their worker children must do the same. An archived old tree has no
    # cozone.core.legacy_names (its own package name already is the legacy one): skip then.
    if os.environ.get("OG_E2E_LEGACY_PROFILE") == "1":
        try:
            from cozone.core import legacy_names
            legacy_names.profile_directory = legacy_names.legacy_profile_directory
        except ImportError:
            pass
    SITES._guard_sockets(os.environ.get(SITES.NETLOG_ENV, ""))
    try:
        site = json.loads(Path(os.environ[SITES.SITE_ENV]).read_text("utf-8"))
    except (KeyError, OSError, ValueError):
        site = {}
    data = sys.stdin.buffer.read()
    try:
        spec = json.loads(data.decode("utf-8-sig"))
    except ValueError:
        spec = {}
    url, platform = str(spec.get("url") or ""), str(spec.get("platform") or "")
    if platform == "instagram":
        try:
            ig = json.loads(Path(os.environ[IG_ENV]).read_text("utf-8"))
        except (KeyError, OSError, ValueError):
            ig = {}
        from cozone.engines import ig_api as IA
        from cozone.engines import instagram_engine as IE

        _instagram(ig, IE, IA)
    else:
        from cozone.engines import bilibili_engine as BLE
        from cozone.engines import weibo_engine as WBE
        from cozone.engines import x_engine as XE

        SITES._bili(site, BLE)
        SITES._weibo(site, WBE)
        SITES._x(site, XE, url)
    if "x.com/" not in url.lower():
        SITES._hold(site, url)
    SITES.hand_on_spec(data)
    sys.argv = [sys.argv[0], "--worker"]
    from cozone.__main__ import main

    return int(main() or 0)


# ====================================================================== the v0.15 child
def v015_main() -> None:
    """The child: v0.15's MainWindow runs ``$OG_E2E_STEPS`` and writes ``$OG_E2E_RESULT`` (then a hard exit, as the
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
    from qt_helpers import end_process

    end_process(0)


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


def _table_rows(table) -> list:
    return [[table.item(r, c).text() if table.item(r, c) else "" for c in range(table.columnCount())]
            for r in range(table.rowCount())]


def _steps(steps: dict, result: dict) -> None:
    import dataclasses

    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton

    app = QApplication.instance() or QApplication([sys.argv[0]])
    import cozone
    from cozone.core import scheduler as S
    from cozone.core import trash
    from cozone.core.settings import Settings, app_dir
    from cozone.gui import task_model as TM
    from cozone.gui.main_window import MainWindow

    result["version"] = cozone.__version__
    code_root = Path(cozone.__file__).resolve().parents[1]
    S.worker_command = lambda: (worker_command(code_root), None)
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
        ok = pump(lambda: all(not t.unfinished for t in tasks) and (not batch or (
            ids <= w._sub_done and not any(b.ids & ids for b in w._batch_list()))), 120)
        if not ok:
            raise RuntimeError("v0.15 tasks did not finish: "
                               + repr([(t.spec.url, t.status, t.message) for t in tasks]))
        quiet_index()

    def report(tasks) -> list:
        return [{"url": t.spec.url, "platform": t.spec.platform, "status": t.status, "ok": t.ok, "skip": t.skip,
                 "fail": t.fail, "message": t.message, "folder": t.folder, "kind": t.spec.kind,
                 "incomplete": bool(t.incomplete), "retries": t.retries, "priority": t.priority,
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

    def batches() -> list:
        store = w._bulk_store
        return [dict(b, counts=store.counts(b["id"])) for b in store.list_batches(100)]

    def batch_id(name: str) -> str:
        found = [b["id"] for b in w._bulk_store.list_batches(100) if b.get("name") == name]
        if not found:
            raise RuntimeError(f"no batch {name!r}: {[b.get('name') for b in w._bulk_store.list_batches(100)]}")
        return found[-1]

    def bulk_rows(name: str) -> list:
        store = w._bulk_store
        bid = batch_id(name)
        return [{"url": r["url"], "platform": r["platform"], "status": r["status"], "error": r.get("error") or ""}
                for r in store.page_items(bid, limit=500)]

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
                "posts": posts, "batches": batches(),
                "tasks": [{"id": t.id, "url": t.spec.url, "platform": t.spec.platform, "status": t.status,
                           "message": t.message, "kind": t.spec.kind, "priority": t.priority,
                           "incomplete": bool(t.incomplete), "ok": t.ok, "skip": t.skip, "folder": t.folder,
                           "bulk": t.id in w._bulk_dispatcher.task_ids if w._bulk_dispatcher else False}
                          for t in w.sched.tasks.values()],
                "cooldown_until": dict(w.sched.cooldown_until), "queue_paused": bool(w.sched.paused)}

    dlg_bulk = [None]

    def bulk_window():
        dlg = w._open_bulk()
        if dlg is None:
            raise RuntimeError("v0.15: 批量管理 did not open: " + repr(result["notices"][-3:]))
        dlg.wait_idle(20)
        dlg_bulk[0] = dlg
        return dlg

    def bulk_view(dlg) -> dict:
        dlg.wait_idle(20)
        app.processEvents()
        return {"batches": _table_rows(dlg.batch_table), "items": _table_rows(dlg.item_table),
                "page": dlg.item_page_label.text(), "summary": dlg.summary.text(),
                "progress": dlg.progress_label.text(),
                "enabled": sorted(b.text() for b in dlg.findChildren(QPushButton) if b.isEnabled())}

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
                    settle(tasks, batch=False)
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
            elif op == "until_file":                 # until a worker reached a point (the fake's hold)
                p = Path(step["path"])
                if not pump(p.exists, float(step.get("timeout", 60))):
                    raise RuntimeError(f"until_file: {p} never appeared")
            elif op == "sleep":
                pump(lambda: False, float(step.get("seconds", 0.5)))
            elif op == "bulk_import":                # 批量管理 → 粘贴 (the paste path of a long list), then 继续
                dlg = bulk_window()
                if not dlg.import_text("\n".join(step["lines"]), step["name"]):
                    raise RuntimeError("bulk_import: the import did not start: " + dlg.progress_label.text())
                if not pump(lambda d=dlg: d._import_worker is None, 60):
                    raise RuntimeError("bulk_import: the import did not end")
                bid = batch_id(step["name"])
                if not pump(lambda b=bid: w._bulk_store.batch_status(b) in ("ready", "complete"), 30):
                    raise RuntimeError(f"bulk_import: not approved: {w._bulk_store.batch_status(bid)} "
                                       + repr(boxes[n_boxes:]))
                result["runs"].append({"op": "bulk_import", "name": step["name"], "id": bid,
                                       "status": w._bulk_store.batch_status(bid),
                                       "progress": dlg.progress_label.text(), "boxes": boxes[n_boxes:]})
            elif op == "bulk_action":                # 暂停这批 / 继续这批 / 重试失败 of one batch
                bid = batch_id(step["name"])
                w._bulk_action(bid, step["action"])
                want = {"pause": "paused", "resume": ("ready", "complete")}.get(step["action"])
                if want:
                    want = (want,) if isinstance(want, str) else want
                    if not pump(lambda b=bid, want=want: w._bulk_store.batch_status(b) in want, 30):
                        raise RuntimeError(f"bulk_action {step['action']}: {w._bulk_store.batch_status(bid)}")
                result["runs"].append({"op": "bulk_action", "name": step["name"], "action": step["action"],
                                       "status": w._bulk_store.batch_status(bid), "boxes": boxes[n_boxes:]})
            elif op == "bulk_wait":                  # until a batch's rows reached a state (counts)
                bid = batch_id(step["name"])
                want = dict(step.get("counts") or {})
                no_claims = bool(step.get("no_claims"))

                def reached(b=bid, want=want, no_claims=no_claims) -> bool:
                    c = w._bulk_store.counts(b)
                    return all(int(c.get(k, 0) or 0) >= int(n) for k, n in want.items()) and (
                        not no_claims or not int(c.get("claimed", 0) or 0))
                if not pump(reached, float(step.get("timeout", 90))):
                    raise RuntimeError(f"bulk_wait {step['name']}: {w._bulk_store.counts(bid)} "
                                       + repr(bulk_rows(step["name"])))
                quiet_index()
                result["runs"].append({"op": "bulk_wait", "name": step["name"], "counts": w._bulk_store.counts(bid),
                                       "rows": bulk_rows(step["name"])})
            elif op == "bulk_window":                # 批量管理 as it shows: select a batch, page, 继续这批
                dlg = bulk_window()
                out = {"op": "bulk_window", "open": bulk_view(dlg)}
                if step.get("select"):
                    dlg.select_batch(batch_id(step["select"]))
                    out["selected"] = bulk_view(dlg)
                for _ in range(int(step.get("pages") or 0)):
                    dlg._move_items(1)
                    out.setdefault("pages", []).append(bulk_view(dlg))
                if step.get("click"):
                    btn = getattr(dlg, step["click"])
                    out["clicked"] = [btn.text(), btn.isEnabled()]
                    btn.click()
                    app.processEvents()
                    out["after_click"] = bulk_view(dlg)
                out["boxes"] = boxes[n_boxes:]
                result["runs"].append(out)
            elif op == "bulk_rows":                  # the rows of a batch as the database has them
                result["runs"].append({"op": "bulk_rows", "name": step["name"], "rows": bulk_rows(step["name"]),
                                       "counts": w._bulk_store.counts(batch_id(step["name"]))})
            elif op == "subs_window":                # the 订阅 window as it opens
                dlg = w._open_subscriptions()
                app.processEvents()
                result["runs"].append({"op": "subs_window", "rows": _table_rows(dlg.table),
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
                                 "message": st.message, "priority": st.priority, "auto": TM.is_auto_task(st),
                                 "bulk": st.id in w._bulk_dispatcher.task_ids if w._bulk_dispatcher else False,
                                 "status_tip": m.data(m.index(r, 3), Qt.ToolTipRole) or "",
                                 "cells": [c if isinstance(c, str) else repr(c) for c in cells]})
                result["runs"].append({"op": "tasks_view", "rows": rows, "status_bar": w.statusBar().currentMessage(),
                                       "queue_paused": bool(w.sched.paused),
                                       "order": [t.spec.url for t in w.sched.queue_order()]
                                       if hasattr(w.sched, "queue_order") else []})
            elif op == "state":
                result["states"].append(state())
            elif op == "maintenance":                # 维护: 存储占用 and 清理 as the window shows them
                from cozone.gui.maintenance_dialog import MaintenanceDialog

                dlg = MaintenanceDialog(w.s, w.library, w.sched, w)
                try:
                    dlg.wait_idle(60)
                    usage = [{k: r.get(k) for k in ("name", "files", "posts", "bytes")} for r in dlg.usage_rows]
                    usage_text = _table_rows(dlg.table)
                    dlg.rescan()
                    dlg.wait_idle(60)
                    plan = dlg.plan
                    cats = {c.key: [it.path for it in c.items] for c in (plan.categories if plan else [])}
                    result["runs"].append({"op": "maintenance", "usage": usage, "usage_text": usage_text,
                                           "plan": cats, "checked": dlg.selected_keys(),
                                           "total": dlg.clean_total.text()})
                finally:
                    dlg.close()
                    dlg.deleteLater()
            elif op == "settings":                   # settings.json as v0.15 reads it now
                t = Settings.load()
                result["runs"].append({"op": "settings", "errors": list(getattr(t, "load_errors", ()) or ()),
                                       "values": {k: getattr(t, k) for k in step.get("keys") or ()
                                                  if hasattr(t, k)}})
            elif op == "files":                      # what the app folder holds now (relative paths)
                base = app_dir()
                result["runs"].append({"op": "files", "names": sorted(p.relative_to(base).as_posix()
                                                                      for p in base.rglob("*") if p.is_file())})
            else:
                raise ValueError(f"unknown step {op!r}")
            result["done_steps"] = result.get("done_steps", 0) + 1
            _write(result, partial=True)             # (a crash later still shows how far it got)
    finally:
        for name in ("_subs_dlg", "_lib_dlg"):
            dlg = getattr(w, name, None)
            if dlg is not None:
                dlg.close()
        if dlg_bulk[0] is not None:
            # (deleted while Qt runs: left to the process teardown, v0.15's 批量管理 crashes it, 0xC0000005)
            dlg_bulk[0].wait_idle(20)
            dlg_bulk[0].close()
            dlg_bulk[0].deleteLater()
            w._bulk_dialog = None
        app.processEvents()
        w.hide()
        w._shutdown()                                # the app's own exit: bulk queue, scheduler, tasks.json, waits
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


# ====================================================================== self-tests
def test_the_childs_recycle_bin_moves_and_never_deletes(og_tmp):
    """``_fake_bin``: what v0.15's 「删除到回收站」 sends lands in the test's folder, numbered, and nothing is gone."""
    src = og_tmp / "a"
    src.mkdir()
    for n, body in (("x.jpg", b"1"), ("y.txt", b"2")):
        (src / n).write_bytes(body)
    recycle = _fake_bin(og_tmp / "bin")
    assert recycle([str(src / "x.jpg"), str(src / "y.txt")]) == 0
    assert sorted(p.name for p in src.iterdir()) == []
    assert {p.name: p.read_bytes() for p in (og_tmp / "bin").iterdir()} == {"0_x.jpg": b"1", "1_y.txt": b"2"}


def test_the_fake_instagram_answers_the_real_engine(og_tmp, monkeypatch):
    """``_instagram``: the real Instagram engine (anonymous: profile page, GraphQL timeline, post query, the CDN) reads
    the accounts of an IGSite - a grid cut by a 429 wall (the files before it saved, the listing incomplete, the
    platform told to cool down), a post hidden from visitors (needs a login), a second run that finds every file -
    and every media file served is one entry of its log."""
    import io

    from cozone.core import worker
    from cozone.core.events import Emitter, parse_line
    from cozone.core.models import TaskOptions, TaskSpec
    from cozone.engines import ig_api as IA
    from cozone.engines import instagram_engine as IE

    for mod, name in ((IA, "time"), (IE, "make_session")):     # (_instagram patches them for good)
        monkeypatch.setattr(mod, name, getattr(mod, name))
    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: None)
    site = IGSite(og_tmp / "ig.json", og_tmp / "log")
    codes = site.user("og_t", 6, "OGT", page=2, wall=4)
    (gated,) = site.posts(["OGZ0001"], gated=True)
    _instagram(json.loads(site.path.read_text("utf-8")), IE, IA)

    def run(url: str, kind: str) -> list:
        buf = io.StringIO()
        spec = TaskSpec(url=url, platform="instagram", kind=kind, out_dir=str(og_tmp / "dl"),
                        options=TaskOptions(sleep=0.0, captions=False, file_workers=1, chunks=1))
        worker.run_worker(spec, Emitter(buf))
        return [e for e in (parse_line(ln) for ln in buf.getvalue().splitlines()) if e]
    first = run("https://www.instagram.com/og_t/", "profile")
    files = [e for e in first if e["t"] == "file"]
    assert [(e["status"], Path(e["path"]).name.split("_")[1]) for e in files] == [("ok", c) for c in codes[:4]]
    assert first[-1]["t"] == "done" and first[-1]["incomplete"] is True, first[-1]
    assert any(e["t"] == "rate_limited" and e.get("cut") for e in first), "a rate limit cut the listing"
    assert site.fetched() == [media_url(c) for c in codes[:4]]
    again = run("https://www.instagram.com/og_t/", "profile")
    assert [e["status"] for e in again if e["t"] == "file"] == ["skip"] * 4 and len(site.fetched()) == 4
    hidden = run(gated, "single")
    assert [e.get("need_login") for e in hidden if e["t"] == "error"] == [True], hidden
