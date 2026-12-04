"""Fast soak injection: copied to ``<work>\\inject\\sitecustomize.py`` by ``fast_soak.py`` and put on PYTHONPATH,
so it runs at start-up in the GUI process and in every ``--worker`` process the GUI spawns (they inherit the
environment).  Never imported by the app itself; does nothing unless ``OG_SOAK_DIR`` is set.

Worker (``--worker``): ``cozone.engines.get_engine`` returns :class:`FakeEngine` for every platform -- no
network.  Each run of a subscription "lists" for ~1 s, reports the newest existing files as 已存在, and on every
``OG_SOAK_NEW_EVERY``-th run of that subscription "downloads" 1-2 new posts of 3 small files (+ caption .txt).

GUI (``--tray``): the automatic-update tick runs every ``OG_SOAK_TICK_MS`` (the app's 60 s tick would allow one
batch per minute; ``OG_SUB_INTERVAL_SEC`` sets the interval itself).  At the start of every automatic batch
(``update_subscriptions(auto=True)``: the previous batch is finished, the process is idle) one JSON line goes to
``<soak>\\gui_batches.jsonl``: gc'd live-object counts, private bytes, handles, GDI / USER objects, threads, Qt
widgets / main-window QObjects, scheduler task count and -- from batch ``OG_SOAK_TRACE_FROM`` on -- tracemalloc's
traced bytes.  At the batches listed in ``OG_SOAK_SNAP_AT`` (just before the growth window and its last record) a
tracemalloc snapshot is dumped to ``<soak>\\tracemalloc``, after that batch's record was taken (compared offline by
fast_soak.py, so the GUI never holds two snapshots; a snapshot leaves ~0.5-2 MB of freed-but-kept heap behind, so
none is taken inside the window).  A finished batch adds a ``done`` line.  The probe allocates nothing per batch
(ctypes prototypes are built once).

v0.14 BT batch (``fast_soak.py --bt N``: ``OG_SOAK_BT`` / ``OG_SOAK_BT_DIR``): every automatic batch also asks the
seeding helper (bt_soak_seed.py) for N new magnets and adds them through the input box (``bt_state`` / ``bt`` /
``bt_error`` lines); BT workers keep the real engine, on 127.0.0.1 only (``OG_BT_LOOPBACK=1``).
"""
from __future__ import annotations

import os
import sys

SOAK_DIR = os.environ.get("OG_SOAK_DIR", "")
PACKAGE = os.environ.get("OG_SOAK_PACKAGE", "cozone")


def _role() -> str:
    forced = os.environ.get("OG_SOAK_ROLE", "")
    if forced:
        return forced
    argv = list(getattr(sys, "argv", []) or [])
    if "--worker" in argv:
        return "worker"
    if "--tray" in argv:
        return "gui"
    return ""


# ---------------------------------------------------------------- post-import hooks
_HOOKS: dict = {}


def _install_finder() -> None:
    import importlib.abc

    class PostImport(importlib.abc.MetaPathFinder):
        """Runs ``_HOOKS[name](module)`` right after ``name`` executed (before any importer binds names)."""

        def find_spec(self, fullname, path, target=None):
            if fullname not in _HOOKS:
                return None
            for finder in sys.meta_path:
                if finder is self or not hasattr(finder, "find_spec"):
                    continue
                spec = finder.find_spec(fullname, path, target)
                if spec is not None:
                    break
            else:
                return None
            loader = spec.loader
            orig = getattr(loader, "exec_module", None)
            if orig is None:
                return spec

            def exec_module(module, _orig=orig, _name=fullname):
                _orig(module)
                hook = _HOOKS.pop(_name, None)
                if hook is not None:
                    try:
                        hook(module)
                    except Exception as e:  # noqa: BLE001
                        _note({"event": "hook_error", "module": _name, "error": f"{type(e).__name__}: {e}"})
            loader.exec_module = exec_module
            return spec

    sys.meta_path.insert(0, PostImport())


def _note(obj: dict) -> None:
    if not SOAK_DIR:
        return
    import json
    import time

    obj.setdefault("t", round(time.time(), 3))
    obj.setdefault("pid", os.getpid())
    try:
        with open(os.path.join(SOAK_DIR, "gui_batches.jsonl" if obj.get("event") != "worker" else "workers.jsonl"),
                  "a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False) + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------- worker: the fake engine
class FakeEngine:
    """One subscription run without network: list (~1 s), report existing files, sometimes add new posts."""

    name = "fake"
    NEW_EVERY = int(os.environ.get("OG_SOAK_NEW_EVERY", "5") or 5)
    LIST_S = float(os.environ.get("OG_SOAK_LIST_S", "1.0") or 1.0)

    def run(self, spec, em):
        import random
        import time

        from importlib import import_module

        base = import_module(f"{PACKAGE}.engines.base")
        user_dir, write_caption = base.user_dir, base.write_caption

        user = (spec.url.rstrip("/").rsplit("/", 1)[-1] or "user").lstrip("@") or "user"
        folder = user_dir(spec, user)
        counter = folder / "_soak_runs.txt"
        try:
            runs = int(counter.read_text("utf-8").strip() or 0) + 1
        except (OSError, ValueError):
            runs = 1
        counter.write_text(str(runs), encoding="utf-8")
        em.log(f"soak 假引擎：{spec.platform} @{user} 第 {runs} 次运行")
        time.sleep(self.LIST_S * (0.6 + 0.8 * random.random()))
        new_posts = 0
        if runs == 1 or runs % self.NEW_EVERY == 0:
            new_posts = 2 if runs == 1 else 1 + runs % 2
        day = time.strftime("%Y%m%d")
        for p in range(new_posts):
            pid = f"{runs:05d}{p}"
            em.add_total(3)
            for n, ext in enumerate((".jpg", ".jpg", ".mp4"), 1):
                path = folder / f"{day}_{pid}_{n}{ext}"
                data = os.urandom(random.randint(4, 40) * 1024)
                half = len(data) // 2
                with open(path, "wb") as fh:
                    fh.write(data[:half])
                    em.bytes(path.name, half, len(data))
                    time.sleep(0.05)
                    fh.write(data[half:])
                em.bytes(path.name, len(data), len(data))
                em.file("ok", str(path))
            write_caption(folder, f"{day}_{pid}", platform=spec.platform, author=f"@{user}", date=day,
                          url=spec.url, title="", text=f"soak post {pid} (run {runs})")
        def run_of(stem: str) -> str:
            parts = stem.split("_")
            return parts[1][:5] if len(parts) >= 3 else ""

        existing = sorted((x for x in folder.iterdir()
                           if x.suffix in (".jpg", ".mp4") and run_of(x.stem) != f"{runs:05d}"), reverse=True)[:12]
        em.add_total(len(existing))
        for x in existing:
            em.file("skip", str(x), "已存在")
        if existing:
            em.log("增量更新：连续 10 个作品的文件都已存在，停止继续翻页（想完整重新扫描可取消勾选「只补新内容」）")
        _note({"event": "worker", "platform": spec.platform, "run": runs, "new_posts": new_posts,
               "skipped": len(existing)})


def _patch_engines(mod) -> None:
    real = mod.get_engine
    # v0.14 (--bt): BT tasks keep the real engine (loopback seeders, OG_BT_LOOPBACK=1)
    mod.get_engine = lambda platform: real(platform) if platform == "bt" else FakeEngine()


# ---------------------------------------------------------------- GUI: tick, batch records, tracemalloc
class _Probe:
    def __init__(self):
        self.batch = 0
        self.trace_from = int(os.environ.get("OG_SOAK_TRACE_FROM", "10") or 10)
        self.snap_at = {int(x) for x in (os.environ.get("OG_SOAK_SNAP_AT") or "20,101").split(",") if x.strip()}
        self.frames = int(os.environ.get("OG_SOAK_TRACE_FRAMES", "12") or 12)
        self.done = 0

    _api = None

    @classmethod
    def _win_api(cls):
        """ctypes prototypes, built ONCE: a ``Structure`` subclass / ``POINTER`` type made per call is never freed
        (ctypes caches pointer types by class) - the first soak run measured ~7.5 KB / batch of exactly that."""
        if cls._api is None:
            import ctypes
            from ctypes import wintypes

            class PMC(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                            ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                            ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
                            ("PrivateUsage", ctypes.c_size_t)]

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            u32 = ctypes.WinDLL("user32", use_last_error=True)
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
            k32.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            u32.GetGuiResources.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            u32.GetGuiResources.restype = wintypes.DWORD
            cls._api = (ctypes, wintypes, PMC, k32, psapi, u32, PMC(), wintypes.DWORD())
        return cls._api

    @classmethod
    def _win_metrics(cls) -> dict:
        out: dict = {}
        try:
            ctypes, wintypes, PMC, k32, psapi, u32, pmc, n = cls._win_api()
            h = k32.GetCurrentProcess()
            pmc.cb = ctypes.sizeof(PMC)
            if psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
                out["private_b"] = int(pmc.PrivateUsage)
                out["ws_b"] = int(pmc.WorkingSetSize)
            if k32.GetProcessHandleCount(h, ctypes.byref(n)):
                out["handles"] = int(n.value)
            out["gdi"] = int(u32.GetGuiResources(h, 0))
            out["user"] = int(u32.GetGuiResources(h, 1))
        except Exception as e:  # noqa: BLE001
            out["win_error"] = f"{type(e).__name__}: {e}"
        return out

    def batch_start(self, mw) -> None:
        import gc
        import threading
        import time
        import tracemalloc

        self.batch += 1
        t0 = time.perf_counter()
        gc.collect()
        rec: dict = {"event": "batch", "batch": self.batch, "gc_objects": len(gc.get_objects()),
                     "py_threads": threading.active_count()}
        rec.update(self._win_metrics())
        try:
            from PySide6.QtCore import QObject
            from PySide6.QtWidgets import QApplication

            rec["qt_widgets"] = len(QApplication.allWidgets())
            rec["qt_objects"] = len(mw.findChildren(QObject))
        except Exception as e:  # noqa: BLE001
            rec["qt_error"] = f"{type(e).__name__}: {e}"
        try:
            rec["sched_tasks"] = len(mw.sched.tasks)
            rec["subs"] = len(mw.subs)
        except Exception:  # noqa: BLE001
            pass
        if self.batch >= self.trace_from and not tracemalloc.is_tracing():
            tracemalloc.start(self.frames)
        if tracemalloc.is_tracing():
            cur, peak = tracemalloc.get_traced_memory()
            rec["traced_b"] = cur
            rec["traced_peak_b"] = peak
        rec["measure_s"] = round(time.perf_counter() - t0, 3)
        _note(rec)
        if tracemalloc.is_tracing() and self.batch in self.snap_at:
            t1 = time.perf_counter()
            snap_dir = os.path.join(SOAK_DIR, "tracemalloc")
            os.makedirs(snap_dir, exist_ok=True)
            snap = tracemalloc.take_snapshot()
            snap.dump(os.path.join(snap_dir, f"snap_{self.batch:03d}.pickle"))
            del snap
            gc.collect()
            _note({"event": "snapshot", "batch": self.batch, "seconds": round(time.perf_counter() - t1, 2)})


PROBE = _Probe()


# ---------------------------------------------------------------- GUI: the BT batch (fast_soak.py --bt N)
class _BtFeed:
    """``OG_SOAK_BT`` = N > 0: at every automatic batch, N new magnets from the seeding helper (bt_soak_seed.py, folder
    ``OG_SOAK_BT_DIR``) go into the input box and are added as a user would add them (``_add_tasks``)."""

    WAIT_S = 60.0

    def __init__(self):
        self.count = int(os.environ.get("OG_SOAK_BT", "0") or 0)
        self.dir = os.environ.get("OG_SOAK_BT_DIR", "")

    @property
    def on(self) -> bool:
        return self.count > 0 and bool(self.dir)

    def request(self, mw, batch: int) -> None:
        import json
        import time

        if not self.on:
            return
        path = os.path.join(self.dir, f"req_{batch}.json")
        try:
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                json.dump({"batch": batch, "count": self.count}, f)
            os.replace(path + ".tmp", path)
        except OSError as e:
            _note({"event": "bt_error", "batch": batch, "error": f"{type(e).__name__}: {e}"})
            return
        self._poll(mw, batch, time.monotonic() + self.WAIT_S)

    def _poll(self, mw, batch: int, deadline: float) -> None:
        import json
        import time

        from PySide6.QtCore import QTimer

        try:
            with open(os.path.join(self.dir, f"magnets_{batch}.json"), encoding="utf-8") as f:
                magnets = list(json.load(f).get("magnets") or [])
        except (OSError, ValueError):
            if time.monotonic() > deadline:
                _note({"event": "bt_error", "batch": batch, "error": "no magnets from the seeding helper"})
            else:
                QTimer.singleShot(250, lambda: self._poll(mw, batch, deadline))
            return
        before = self.tasks(mw)
        mw.input.setPlainText("\n".join(magnets))
        mw._add_tasks()
        _note({"event": "bt", "batch": batch, "magnets": len(magnets), "added": self.tasks(mw) - before})

    @staticmethod
    def tasks(mw) -> int:
        return sum(1 for st in list(mw.sched.tasks.values()) if st.spec.platform == "bt")

    @staticmethod
    def statuses(mw) -> dict:
        out: dict = {}
        for st in list(mw.sched.tasks.values()):
            if st.spec.platform == "bt":
                out[st.status] = out.get(st.status, 0) + 1
        return out


BT_FEED = _BtFeed()


def _patch_subscriptions(mod) -> None:
    tick = int(os.environ.get("OG_SOAK_TICK_MS", "1000") or 1000)
    mod.AUTO_SUB_TICK_MS = tick
    mixin = mod.SubscriptionsMixin
    orig_update = mixin.update_subscriptions
    orig_check = getattr(mixin, "_check_auto_batch", None)      # no "done" lines without it (the harness copes)

    def update_subscriptions(self, subs, auto=False, **kw):       # (v0.12: tray=True from the tray menu)
        if auto:
            try:
                PROBE.batch_start(self)
            except Exception as e:  # noqa: BLE001  (the soak must never break the app it measures)
                _note({"event": "probe_error", "error": f"{type(e).__name__}: {e}"})
        res = orig_update(self, subs, auto=auto, **kw)
        if auto:
            _note({"event": "started", "batch": PROBE.batch, "added": res[0] if isinstance(res, tuple) else None,
                   "skipped": res[1] if isinstance(res, tuple) else None})
            if BT_FEED.on:
                try:
                    _note({"event": "bt_state", "batch": PROBE.batch, "tasks": BT_FEED.statuses(self)})
                    BT_FEED.request(self, PROBE.batch)
                except Exception as e:  # noqa: BLE001  (the soak must never break the app it measures)
                    _note({"event": "bt_error", "batch": PROBE.batch, "error": f"{type(e).__name__}: {e}"})
        return res

    def _check_auto_batch(self, st):
        had = bool(getattr(self, "_auto_batch", None))
        out = orig_check(self, st)
        if had and not getattr(self, "_auto_batch", None):
            PROBE.done += 1
            _note({"event": "done", "batch": PROBE.batch})
        return out

    mixin.update_subscriptions = update_subscriptions
    if orig_check is not None:
        mixin._check_auto_batch = _check_auto_batch
    _note({"event": "gui_hooked", "tick_ms": tick, "interval_s": os.environ.get("OG_SUB_INTERVAL_SEC")})


def _patch_scheduler(mod) -> None:
    # no network at all: the probe after a TRANSIENT attempt (a DNS lookup of the platform's host) always says "up"
    mod.net_reachable = lambda target: True


def _main() -> None:
    role = _role()
    if not SOAK_DIR or role not in ("worker", "gui"):
        return
    _install_finder()
    if role == "worker":
        _HOOKS[f"{PACKAGE}.engines"] = _patch_engines
    else:
        _HOOKS[f"{PACKAGE}.gui.mw_subscriptions"] = _patch_subscriptions
        _HOOKS[f"{PACKAGE}.core.scheduler"] = _patch_scheduler


_main()
