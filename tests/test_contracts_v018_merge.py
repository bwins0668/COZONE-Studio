"""v0.18 contract merge: the seams the merge step wired between the contract parts, and the rules the groups work by.

* The time left of the 信息 column follows the descriptors' ``eta`` (``gui/task_model.ETA_PLATFORMS``): v0.17's two
  first and unchanged, then every other platform with ``eta`` (niconico and Twitch while built in).
* ``updater.recorded_versions()``: the kernel versions new tasks will use, never importing a kernel (the 平台 page
  reads them on the GUI thread).
* The pin anchors: the lines the old pins plant their mutants on stay in their files verbatim, once each.
"""
from __future__ import annotations

import builtins
from pathlib import Path

import pytest

from cozone.core import platforms as PF

ROOT = Path(__file__).resolve().parent.parent


# ====================================================================== the time left (descriptor field eta)
def test_the_time_left_follows_the_descriptors_eta():
    from cozone.gui import task_model as TM

    assert TM.ETA_PLATFORMS[:2] == ("youtube", "bilibili"), "v0.17's two first, in v0.17's order"
    assert len(set(TM.ETA_PLATFORMS)) == len(TM.ETA_PLATFORMS)
    assert set(TM.ETA_PLATFORMS) == set(PF.keys(eta=True))
    assert {k for k in TM.ETA_PLATFORMS if PF.info(k).since < 17} == {"youtube", "bilibili"}
    for key in ("niconico", "twitch"):
        assert (key in TM.ETA_PLATFORMS) == PF.builtin(key), key
    for key in ("pinterest", "tumblr", "bluesky", "sites", "bt", "instagram"):
        assert key not in TM.ETA_PLATFORMS, key


# ====================================================================== a newer platform never updates the kernels
def test_only_a_platform_with_auto_update_may_start_a_kernel_update():
    from cozone.core import scheduler as S

    sched = S.Scheduler.__new__(S.Scheduler)          # (only the fields _may_auto_update reads)
    sched.updatable_kernels = ("gallery-dl", "yt-dlp")
    sched.check_updates = lambda: True
    sched._updating = False
    sched._last_auto_update = {}
    sched.last_update_time = lambda: 0.0
    now = S.UPDATE_COOLDOWN * 10
    for p in PF.REGISTRY:
        if p.kernel not in ("gallery-dl", "yt-dlp"):
            continue
        assert sched._may_auto_update(now, p.key) is p.auto_update, p.key
        assert p.auto_update is (p.since < 17), f"{p.key}: the ten of v0.16 only (declared v018-no-kernel-update)"
    assert sched._may_auto_update(now, "no-such-platform") is False
    assert sched._may_auto_update(now, "") is False


# ====================================================================== the self-check's heartbeat timer at exit
def test_the_exit_path_stops_the_self_checks_timer_before_the_scheduler():
    """The self-check's own heartbeat QTimer is ``self._selfcheck_timer`` (created in ``_selfcheck_startup``): the
    exit path stops it with the window's other timers, before ``sched.shutdown`` - so a stopped scheduler is never
    told as one that hangs."""
    import inspect

    from cozone.gui import mw_tray

    for fn in (mw_tray.TrayMixin._shutdown, mw_tray.TrayMixin._save_long_tasks):
        src = inspect.getsource(fn)
        assert '"_selfcheck_timer"' in src, fn.__name__
    src = inspect.getsource(mw_tray.TrayMixin._shutdown)
    assert src.index('step("定时器", timers)') < src.index('step("调度器", self.sched.shutdown)')


# ====================================================================== kernel versions without an import
@pytest.fixture
def no_kernel_import(monkeypatch):
    """Any import of gallery_dl / yt_dlp (or a module of theirs) fails the test."""
    real = builtins.__import__

    def guarded(name, *a, **k):
        if name.split(".")[0] in ("gallery_dl", "yt_dlp"):
            raise AssertionError(f"imported {name}")
        return real(name, *a, **k)

    import importlib

    real_im = importlib.import_module

    def guarded_im(name, *a, **k):
        if str(name).split(".")[0] in ("gallery_dl", "yt_dlp"):
            raise AssertionError(f"imported {name}")
        return real_im(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", guarded)
    monkeypatch.setattr(importlib, "import_module", guarded_im)


def test_recorded_versions_reads_the_bundled_versions_without_an_import(fresh_appdata, monkeypatch):
    from cozone.core import updater as U

    monkeypatch.setattr(U, "_bundled_cache", {})
    want = {pkg: U._version_from_path(pkg, U._bundled_search_path()) for pkg in U.PACKAGES}
    assert all(want.values()), want
    import importlib

    real_im = importlib.import_module

    def guarded_im(name, *a, **k):
        if str(name).split(".")[0] in ("gallery_dl", "yt_dlp"):
            raise AssertionError(f"imported {name}")
        return real_im(name, *a, **k)

    monkeypatch.setattr(importlib, "import_module", guarded_im)
    got = U.recorded_versions()
    assert got == {pkg: (want[pkg], U.BUILTIN) for pkg in U.PACKAGES}
    assert list(got) == list(U.PACKAGES)


def test_recorded_versions_says_unknown_rather_than_importing(fresh_appdata, monkeypatch, no_kernel_import):
    from cozone.core import updater as U

    monkeypatch.setattr(U, "_bundled_cache", {})
    monkeypatch.setattr(U, "_version_from_path", lambda pkg, path: None)
    assert U.recorded_versions() == {pkg: ("?", U.BUILTIN) for pkg in U.PACKAGES}


def test_recorded_versions_names_an_updated_kernel_by_current_json(fresh_appdata, monkeypatch, no_kernel_import):
    from cozone.core import updater as U

    monkeypatch.setattr(U, "recorded_dirs", lambda: {"gallery_dl": str(fresh_appdata / "gdl")})
    monkeypatch.setattr(U, "_read_record", lambda: {"gallery_dl": {"version": "9.9.9", "status": "ok"}})
    monkeypatch.setattr(U, "_bundled_cache", {"yt_dlp": "2026.10.26"})
    assert U.recorded_versions() == {"gallery_dl": ("9.9.9", U.UPDATED), "yt_dlp": ("2026.10.26", U.BUILTIN)}


# ====================================================================== the pin anchors
# (file, line part): what tests/test_v016_pins.py / tests/test_v014_pins.py MUTANTS and tests/test_behaviour_diff.py
# replace in a copy of the tree - each must stay in its file verbatim, exactly once (keep these lines as they are)
PIN_ANCHORS = (
    ("cozone/core/platforms.py", '_p(3, "weibo", "微博", "微",'),
    ("cozone/core/router.py", 'X_RESERVED = {"i", "home",'),
    ("cozone/core/task_state.py", "SHARE_MAX = 0.999"),
    ("cozone/core/scheduler.py", "return sorted(queued, key=lambda t: (t.priority, t.order or 0,"),
    ("cozone/engines/gdl_runner.py", r'RATE_HINTS = re.compile(r"(?<![\w/])429(?![\w/])|'),
    ("cozone/engines/ytdl_runner.py", '"trim_file_name": 120,'),
    ("cozone/core/library.py", "return parts[0], parts[1] or stem"),
    ("cozone/core/worker.py", "识别为 {PLATFORM_LABELS[route.platform]}"),
    ("cozone/core/scheduler_runner.py", "平台限流：下载进程等待"),
)


def test_the_anchor_table_is_the_pins_own():
    from tests import test_v014_pins, test_v016_pins

    planted = {(rel, old) for table in (test_v014_pins.MUTANTS, test_v016_pins.MUTANTS)
               for rel, old, _new in table.values()}
    planted.add(("cozone/core/scheduler_runner.py", "平台限流：下载进程等待"))       # (test_behaviour_diff)
    assert planted == set(PIN_ANCHORS)


@pytest.mark.parametrize("rel,line", PIN_ANCHORS, ids=[f"{r.rsplit('/', 1)[-1]}:{t[:24]}" for r, t in PIN_ANCHORS])
def test_every_pin_anchor_is_in_its_file_once(rel, line):
    text = (ROOT / rel).read_text("utf-8")
    assert text.count(line) == 1, f"{rel}: keep {line!r} verbatim (the pins plant their mutants on it)"
