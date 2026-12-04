"""v0.17 contract step, durable writes and the scheduler (C3's settings / scheduler part, C6, C7, C13 and the
diagnostics line of C8): offline.

What the contract adds and the groups build on (the plan's CONTRACTS):

* C6  core/durable.py: ``atomic_write_text`` (temp file of its own, flush + fsync, the short retry while another
  program holds the file, ``keep_bak`` None / 0 / N), ``fsync_replace``, ``read_json`` with its five sources (main /
  bak / none / missing / locked: a file that is only in use is never set aside or renamed), ``set_aside``'s names,
  ``WriteHealth``.  ``settings.atomic_write_text(path, text)`` keeps its signature and is durable's; ``Settings.load``
  reads through ``read_json`` (``load_recovered`` / ``read_only``; ``load_errors`` keeps the corrected values).
* C7  ``Scheduler.retry(task_id, hold='', *, full_scan=False, options=None, priority=None)``, the ``on_health`` hook,
  「平台多次失败」 only for platforms with ``failure_notice``, the two keys scheduler_state.json gains.
* C3  ``settings.DEFAULT_LIMITS`` / ``DEFAULT_SLEEP`` / ``DEFAULT_BULK_PACING`` and ``scheduler.RATE_MIN_COOLDOWN``: the
  entries of the 10 older platforms are v0.16's literals (written out again here), the new platforms' come from the
  registry, after them; the registry's own values for the older platforms reproduce those literals exactly.
* C8  the diagnostics bundle never holds notices.json or a ``*.bak`` / ``*.bad`` copy.
* C13 tests/tools/fault_inject.py: ``hold_open`` / ``damage`` / ``disk_full``.

Old tests changed by this step: tests/test_contracts_v014.py (``DEFAULT_LIMITS`` gained the new platforms' keys:
``declared_append``).
"""
from __future__ import annotations

import ast
import copy
import dataclasses
import errno
import importlib.util
import inspect
import json
import os
import re
import threading
import time
import types
import zipfile
from pathlib import Path

import pytest

from cozone.core import diagnostics as DG
from cozone.core import durable as D
from cozone.core import platforms as P
from cozone.core import scheduler as S
from cozone.core import settings as SET
from cozone.core.models import TaskOptions, TaskSpec
from tests.test_contracts_v017_platforms import declared_append

ROOT = Path(__file__).resolve().parents[1]
REQUIRED = "<required>"
# the tables as v0.16.0 (51a023a) had them
V016_LIMITS = {"instagram": 1, "x": 2, "threads": 2, "weibo": 3, "bilibili": 3, "douyin": 3, "tiktok": 2,
               "xiaohongshu": 1, "youtube": 1, "bt": 2}
V016_SLEEP = {"instagram": 3.0, "x": 1.0, "threads": 2.0, "weibo": 1.0, "bilibili": 1.0, "douyin": 1.0,
              "tiktok": 1.0, "xiaohongshu": 3.0, "youtube": 1.0}
V016_BULK_PACING = {"instagram": {"gap_s": [20, 40], "daily_cap": 300},
                    "youtube": {"gap_s": [10, 20], "daily_cap": 0},
                    "*": {"gap_s": [0, 2], "daily_cap": 0}}
V016_RATE_MIN_COOLDOWN = {"youtube": 3600.0}
V016_WAITS_KEYS = {"saved", "paused", "cooldown_until", "throttle", "throttle_raised", "soft_block"}
DONE_EV = {"t": "done", "ok": 0, "skip": 0, "fail": 0, "incomplete": False}


def _tool(name: str):
    spec_ = importlib.util.spec_from_file_location(f"{name}_c017", ROOT / "tests" / "tools" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec_)
    spec_.loader.exec_module(mod)
    return mod


FI = _tool("fault_inject")


def _shape(fn) -> list:
    """[(name, kind, default)] of a callable's parameters (without self)."""
    out = []
    for p in inspect.signature(fn).parameters.values():
        if p.name == "self":
            continue
        out.append((p.name, p.kind.name, REQUIRED if p.default is inspect.Parameter.empty else p.default))
    return out


def _names(folder: Path, prefix: str = "") -> list:
    return sorted(p.name for p in folder.iterdir() if p.name.startswith(prefix))


def _here(fake, real):
    """``fake`` for the calls of this thread, ``real`` for any other (a thread an earlier test left behind)."""
    me = threading.get_ident()
    return lambda *a, **k: fake(*a, **k) if threading.get_ident() == me else real(*a, **k)


POS, KW = "POSITIONAL_OR_KEYWORD", "KEYWORD_ONLY"


# ====================================================================== C6 the interface
def test_the_durable_interface_is_the_contracts():
    assert _shape(D.atomic_write_text) == [("path", POS, REQUIRED), ("text", POS, REQUIRED), ("encoding", KW, "utf-8"),
                                           ("keep_bak", KW, None), ("retries", KW, 2), ("max_wait", KW, 0.15)]
    assert _shape(D.fsync_replace) == [("tmp", POS, REQUIRED), ("path", POS, REQUIRED)]
    assert _shape(D.read_json) == [("path", POS, REQUIRED), ("expect", KW, dict), ("retries", KW, 8),
                                   ("max_wait", KW, 2.0)]
    assert D.ReadResult._fields == ("data", "source", "set_aside", "bak_mtime", "error")
    assert D.ReadResult() == (None, "missing", None, None, "")
    assert D.SOURCES == ("main", "bak", "none", "missing", "locked")
    assert _shape(D.set_aside) == [("path", POS, REQUIRED)]
    assert _shape(D.WriteHealth.__init__) == [("threshold", POS, 3)]
    assert _shape(D.WriteHealth.record) == [("what", POS, REQUIRED), ("ok", POS, REQUIRED), ("exc", POS, None)]
    # the budgets the plan names: the GUI thread's (the defaults) and a background thread's
    assert (D.GUI_RETRIES, D.GUI_MAX_WAIT, D.BACKGROUND_RETRIES, D.BACKGROUND_MAX_WAIT) == (2, 0.15, 5, 1.0)
    assert (D.READ_RETRIES, D.READ_MAX_WAIT) == (8, 2.0)
    # the settings' function keeps its two parameters
    assert _shape(SET.atomic_write_text) == [("path", POS, REQUIRED), ("text", POS, REQUIRED)]


def test_durable_imports_nothing_of_omnigrab():
    tree = ast.parse((ROOT / "cozone" / "core" / "durable.py").read_text("utf-8"))
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom):
            assert n.level == 0 and not (n.module or "").startswith("cozone"), ast.dump(n)
        elif isinstance(n, ast.Import):
            assert not any(a.name.startswith("cozone") for a in n.names), ast.dump(n)


# ====================================================================== C6 atomic_write_text
def test_a_write_is_flushed_and_fsynced_before_it_replaces_the_file(og_tmp, monkeypatch):
    f = og_tmp / "state.json"
    f.write_text("old", "utf-8")
    events = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd):
        events.append(("fsync", os.fstat(fd).st_size))      # (flushed: the whole text is in the file already)
        return real_fsync(fd)

    def replace(src, dst):
        events.append(("replace", Path(src).name, Path(dst).name, Path(src).read_text("utf-8"), f.read_text("utf-8")))
        return real_replace(src, dst)

    monkeypatch.setattr(D.os, "fsync", _here(fsync, real_fsync))
    monkeypatch.setattr(D.os, "replace", _here(replace, real_replace))
    D.atomic_write_text(f, "new text")
    assert events == [("fsync", len("new text")),
                      ("replace", f"state.json.{os.getpid()}.{threading.get_ident()}.tmp", "state.json", "new text",
                       "old")]
    assert D.tmp_path(f).name == events[1][1]
    assert f.read_text("utf-8") == "new text" and _names(og_tmp) == ["state.json"]


def test_the_bytes_on_disk_are_what_v016_wrote(og_tmp):
    text = json.dumps({"a": 1, "名字": ["x", "y"]}, ensure_ascii=False, indent=2)
    ref = og_tmp / "ref.json"
    ref.write_text(text, "utf-8")                           # v0.16: tmp.write_text(text, "utf-8")
    D.atomic_write_text(og_tmp / "new.json", text)
    SET.atomic_write_text(og_tmp / "set.json", text)
    assert (og_tmp / "new.json").read_bytes() == (og_tmp / "set.json").read_bytes() == ref.read_bytes()
    # a folder that is not there yet is made, as before
    D.atomic_write_text(og_tmp / "a" / "b" / "c.json", "{}")
    assert (og_tmp / "a" / "b" / "c.json").read_text("utf-8") == "{}"


def test_no_two_writers_share_a_temp_file(og_tmp, monkeypatch):
    f = og_tmp / "tasks.json"
    n = 4
    together = threading.Barrier(n, timeout=20)
    seen, errors = [], []
    one_at_a_time = threading.Lock()
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd):
        if threading.current_thread().name.startswith("c017-writer"):
            together.wait()                                 # every writer has its temp file open now
        return real_fsync(fd)

    def replace(src, dst):
        if not threading.current_thread().name.startswith("c017-writer"):
            return real_replace(src, dst)
        with one_at_a_time:
            seen.append((Path(src).name, Path(src).read_text("utf-8")))
            return real_replace(src, dst)

    monkeypatch.setattr(D.os, "fsync", fsync)
    monkeypatch.setattr(D.os, "replace", replace)

    def write(i):
        try:
            D.atomic_write_text(f, f"writer {i}")
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=write, args=(i,), name=f"c017-writer-{i}") for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not errors and len(seen) == n
    assert len({name for name, _ in seen}) == n, "one temp file per writer"
    assert sorted(text for _, text in seen) == [f"writer {i}" for i in range(n)], "none wrote into another's"
    assert all(re.fullmatch(rf"tasks\.json\.{os.getpid()}\.\d+\.tmp", name) for name, _ in seen)
    assert f.read_text("utf-8") in {f"writer {i}" for i in range(n)} and _names(og_tmp) == ["tasks.json"]


def test_a_held_file_is_retried_briefly_and_never_longer_than_max_wait(og_tmp, monkeypatch):
    f = og_tmp / "settings.json"
    f.write_text("old", "utf-8")
    sleeps, calls = [], []
    monkeypatch.setattr(D, "_sleep", sleeps.append)
    real_replace = os.replace

    def busy(src, dst):
        calls.append(1)
        raise PermissionError(errno.EACCES, "another program holds it")

    monkeypatch.setattr(D.os, "replace", _here(busy, real_replace))
    with pytest.raises(PermissionError):
        D.atomic_write_text(f, "new")
    assert len(calls) == 3 and len(sleeps) == 2, "the GUI thread's budget: 2 retries"
    assert sum(sleeps) <= 0.15 + 1e-9 and all(w > 0 for w in sleeps) and sleeps == sorted(sleeps)
    assert f.read_text("utf-8") == "old" and _names(og_tmp) == ["settings.json"], "old file intact, no temp left"
    calls.clear()
    sleeps.clear()
    with pytest.raises(OSError):
        D.atomic_write_text(f, "new", retries=5, max_wait=1.0)      # a background thread's
    assert len(calls) == 6 and len(sleeps) == 5 and sum(sleeps) <= 1.0 + 1e-9
    calls.clear()
    sleeps.clear()
    with pytest.raises(OSError):
        D.atomic_write_text(f, "new", retries=0)
    assert len(calls) == 1 and sleeps == []

    # WinError 32 on a plain OSError counts as held too; a full disk does not: no retry
    def sharing(src, dst):
        calls.append(1)
        e = OSError("sharing violation")
        e.winerror = 32
        raise e

    calls.clear()
    monkeypatch.setattr(D.os, "replace", _here(sharing, real_replace))
    with pytest.raises(OSError):
        D.atomic_write_text(f, "new")
    assert len(calls) == 3

    def full(src, dst):
        calls.append(1)
        raise OSError(errno.ENOSPC, "No space left on device")

    calls.clear()
    sleeps.clear()
    monkeypatch.setattr(D.os, "replace", _here(full, real_replace))
    with pytest.raises(OSError) as ei:
        D.atomic_write_text(f, "new")
    assert len(calls) == 1 and sleeps == [] and ei.value.errno == errno.ENOSPC
    assert _names(og_tmp) == ["settings.json"]

    # the holder lets go during the retries: the write gets through
    def twice(src, dst):
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError(errno.EACCES, "still held")
        return real_replace(src, dst)

    calls.clear()
    monkeypatch.setattr(D.os, "replace", _here(twice, real_replace))
    D.atomic_write_text(f, "new")
    assert len(calls) == 3 and f.read_text("utf-8") == "new" and _names(og_tmp) == ["settings.json"]


def test_a_file_really_held_by_another_program_cannot_be_replaced_until_it_lets_go(og_tmp, monkeypatch):
    f = og_tmp / "tasks.json"
    f.write_text("[1]", "utf-8")
    sleeps = []
    monkeypatch.setattr(D, "_sleep", sleeps.append)
    with FI.hold_open(f):
        with pytest.raises(OSError) as ei:
            D.atomic_write_text(f, "[2]")
        assert D.is_busy(ei.value) and len(sleeps) == 2
        assert f.read_text("utf-8") == "[1]" and _names(og_tmp) == ["tasks.json"]
    D.atomic_write_text(f, "[2]")
    assert f.read_text("utf-8") == "[2]"


def test_keep_bak_none_zero_and_n(og_tmp):
    f = og_tmp / "tasks.json"
    bak = og_tmp / "tasks.json.bak"
    assert D.bak_path(f) == bak
    D.atomic_write_text(f, "[1]", keep_bak=0)
    assert not bak.exists(), "nothing to keep at the first write"
    D.atomic_write_text(f, "[2]")
    assert not bak.exists(), "None: no backup"
    D.atomic_write_text(f, "[3]", keep_bak=0)
    assert bak.read_text("utf-8") == "[2]", "0: the version about to be replaced, every time"
    D.atomic_write_text(f, "[4]", keep_bak=0)
    assert bak.read_text("utf-8") == "[3]"
    # N: only when the backup's content is older than N seconds
    D.atomic_write_text(f, "[5]", keep_bak=600)
    assert bak.read_text("utf-8") == "[3]", "recent enough: kept"
    old = time.time() - 601
    os.utime(bak, (old, old))
    D.atomic_write_text(f, "[6]", keep_bak=600)
    assert bak.read_text("utf-8") == "[5]", "older than N: refreshed with the version replaced"
    D.atomic_write_text(f, "[7]", keep_bak=600)
    assert bak.read_text("utf-8") == "[5]"
    # the backup carries the time its content was written, not the time of the copy
    stamp = time.time() - 3000
    os.utime(f, (stamp, stamp))
    D.atomic_write_text(f, "[8]", keep_bak=0)
    assert bak.read_text("utf-8") == "[7]" and abs(bak.stat().st_mtime - stamp) < 2
    assert _names(og_tmp) == ["tasks.json", "tasks.json.bak"], "no temp file of the backup either"


@pytest.mark.parametrize("wreck", [b"", b"\x00" * 64, b"  \r\n", b'{"good": 2', b"\xff\xfe junk", b"[" * 100_000])
def test_a_damaged_version_is_never_copied_over_a_good_backup(og_tmp, wreck):
    f = og_tmp / "settings.json"
    D.atomic_write_text(f, '{"good": 1}')
    D.atomic_write_text(f, '{"good": 2}', keep_bak=0)
    f.write_bytes(wreck)                                    # what a power cut or a bad sector leaves
    D.atomic_write_text(f, '{"good": 3}', keep_bak=0)
    assert f.read_text("utf-8") == '{"good": 3}' and D.bak_path(f).read_text("utf-8") == '{"good": 1}'
    D.atomic_write_text(f, '{"good": 4}', keep_bak=0)
    assert D.bak_path(f).read_text("utf-8") == '{"good": 3}', "a good version is kept again"


def test_a_file_that_is_no_json_file_is_backed_up_as_it_is(og_tmp):
    f = og_tmp / "cookies.txt"
    D.atomic_write_text(f, "# Netscape HTTP Cookie File")
    D.atomic_write_text(f, "second", keep_bak=0)
    assert D.bak_path(f).read_text("utf-8") == "# Netscape HTTP Cookie File"
    f.write_bytes(b"\x00" * 8)
    D.atomic_write_text(f, "third", keep_bak=0)
    assert D.bak_path(f).read_text("utf-8") == "# Netscape HTTP Cookie File", "but never a zero-filled one"


def test_a_backup_that_cannot_be_written_does_not_fail_the_write(og_tmp, caplog):
    f = og_tmp / "settings.json"
    D.atomic_write_text(f, "[1]")
    D.bak_path(f).mkdir()                                   # (nothing can replace a folder)
    with caplog.at_level("WARNING", logger="cozone.durable"):
        D.atomic_write_text(f, "[2]", keep_bak=0)
        D.atomic_write_text(f, "[3]", keep_bak=0)
    assert f.read_text("utf-8") == "[3]" and _names(og_tmp) == ["settings.json", "settings.json.bak"]
    assert len([r for r in caplog.records if "settings.json.bak" in r.getMessage()]) == 1, "logged once"


def test_a_volume_that_cannot_flush_still_gets_the_write_a_full_disk_does_not(og_tmp, monkeypatch, caplog):
    f = og_tmp / "tasks.json"
    f.write_text("[1]", "utf-8")
    calls = []
    real_fsync = os.fsync

    def no_flush(fd):
        calls.append(fd)
        raise OSError(errno.EBADF, "Bad file descriptor")       # what Windows reports when it cannot flush

    monkeypatch.setattr(D, "_sync_failed", [])
    monkeypatch.setattr(D.os, "fsync", _here(no_flush, real_fsync))
    with caplog.at_level("WARNING", logger="cozone.durable"):
        D.atomic_write_text(f, "[2]", keep_bak=0)
        D.atomic_write_text(f, "[3]", keep_bak=0)
    assert f.read_text("utf-8") == "[3]" and D.bak_path(f).read_text("utf-8") == "[2]"
    assert len(calls) == 4, "each write and each backup still asks for the flush"
    assert len([r for r in caplog.records if "fsync" in r.getMessage()]) == 1, "logged once"

    def full(fd):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(D.os, "fsync", _here(full, real_fsync))
    with pytest.raises(OSError) as ei:
        D.atomic_write_text(f, "[4]")
    assert D.is_full(ei.value) and f.read_text("utf-8") == "[3]"
    assert _names(og_tmp) == ["tasks.json", "tasks.json.bak"]


def test_fsync_replace_syncs_the_callers_temp_file_then_replaces(og_tmp, monkeypatch):
    f, tmp = og_tmp / ".og_account", og_tmp / ".og_account.1.2.tmp"
    f.write_text("old", "utf-8")
    tmp.write_text("new", "utf-8", newline="\n")
    events = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(D.os, "fsync", _here(lambda fd: events.append(("fsync", os.fstat(fd).st_size))
                                             or real_fsync(fd), real_fsync))
    monkeypatch.setattr(D.os, "replace", _here(lambda a, b: events.append(("replace", Path(a).name, Path(b).name))
                                               or real_replace(a, b), real_replace))
    D.fsync_replace(tmp, f)
    assert events == [("fsync", 3), ("replace", ".og_account.1.2.tmp", ".og_account")]
    assert f.read_text("utf-8") == "new" and not tmp.exists()
    with pytest.raises(OSError):
        D.fsync_replace(og_tmp / "missing.tmp", f)
    assert f.read_text("utf-8") == "new"
    # a held target: the short retry, then OSError; the temp file stays the caller's
    monkeypatch.undo()
    sleeps = []
    monkeypatch.setattr(D, "_sleep", sleeps.append)
    tmp.write_text("newer", "utf-8")
    with FI.hold_open(f):
        with pytest.raises(OSError):
            D.fsync_replace(tmp, f)
    assert len(sleeps) == 2 and sum(sleeps) <= 0.15 + 1e-9 and tmp.exists() and f.read_text("utf-8") == "new"


# ====================================================================== C6 read_json
def test_read_json_main_and_missing(og_tmp):
    f = og_tmp / "settings.json"
    assert D.read_json(f) == D.ReadResult(None, "missing", None, None, "")
    f.write_text('{"a": 1}', "utf-8")
    assert D.read_json(f) == D.ReadResult({"a": 1}, "main", None, None, "")
    f.write_bytes('{"名": "值"}'.encode("utf-8-sig"))
    assert D.read_json(f).data == {"名": "值"}, "a Notepad BOM is fine"
    g = og_tmp / "tasks.json"
    g.write_text("[1, 2]", "utf-8")
    assert D.read_json(g, expect=list) == D.ReadResult([1, 2], "main", None, None, "")
    assert D.read_json(g, expect=(dict, list)).source == "main"
    assert _names(og_tmp) == ["settings.json", "tasks.json"], "reading leaves nothing behind"
    assert D.read_json(og_tmp / "no" / "such" / "folder.json").source == "missing"


@pytest.mark.parametrize("mode", FI.DAMAGE_MODES)
def test_a_damaged_file_is_set_aside_and_the_backup_is_read(og_tmp, mode):
    f = og_tmp / "tasks.json"
    D.atomic_write_text(f, "[1]")
    D.atomic_write_text(f, "[1, 2]", keep_bak=0)            # the backup is [1]
    stamp = D.bak_path(f).stat().st_mtime
    FI.damage(f, mode)
    wreck = f.read_bytes()
    r = D.read_json(f, expect=list)
    assert (r.data, r.source) == ([1], "bak") and r.bak_mtime == stamp and r.error
    assert r.set_aside == og_tmp / "tasks.json.bad" and r.set_aside.read_bytes() == wreck
    assert _names(og_tmp) == ["tasks.json.bad", "tasks.json.bak"], "the damaged file went aside, nothing was deleted"
    # no file now (nothing wrote it back): still the backup, nothing more to set aside
    again = D.read_json(f, expect=list)
    assert (again.data, again.source, again.set_aside, again.error) == ([1], "bak", None, "")
    assert again.bak_mtime == stamp


@pytest.mark.parametrize("mode", FI.DAMAGE_MODES)
def test_a_damaged_file_without_a_usable_backup_is_none(og_tmp, mode):
    f = og_tmp / "login_guard.json"
    D.atomic_write_text(f, '{"instagram": {"since": 1}}')
    FI.damage(f, mode)
    r = D.read_json(f)
    assert (r.data, r.source, r.bak_mtime) == (None, "none", None) and r.error
    assert r.set_aside == og_tmp / "login_guard.json.bad" and _names(og_tmp) == ["login_guard.json.bad"]
    assert D.read_json(f) == D.ReadResult(None, "missing", None, None, "")
    # a damaged backup is no backup; it is left where it is
    D.atomic_write_text(f, '{"x": {}}')
    D.atomic_write_text(f, '{"x": {}, "y": {}}', keep_bak=0)
    FI.damage(f, mode)
    FI.damage(D.bak_path(f), "garble")
    r = D.read_json(f)
    assert (r.data, r.source) == (None, "none") and r.set_aside is not None
    assert D.bak_path(f).exists() and not f.exists()


def test_the_wrong_type_is_damage_and_the_error_names_its_kind(og_tmp):
    f = og_tmp / "settings.json"
    for text, kind in (("[1, 2]", "ValueError"), ("null", "ValueError"), ('"text"', "ValueError"),
                       ("{oops", "JSONDecodeError"), ("", "JSONDecodeError")):
        f.write_text(text, "utf-8")
        r = D.read_json(f)
        assert r.source == "none" and r.error.split(":", 1)[0] == kind, (text, r)
    f.write_bytes(b"\xff\xfe\x00{")
    assert D.read_json(f).error.split(":", 1)[0] == "UnicodeDecodeError"
    f.write_text("[" * 200_000, "utf-8")
    assert D.read_json(f).source == "none", "nesting too deep to parse is damage, not a crash"
    f.write_text("{}", "utf-8")
    assert D.read_json(f, expect=list).source == "none"


def test_a_file_another_program_holds_is_locked_never_set_aside(og_tmp, monkeypatch):
    f = og_tmp / "settings.json"
    f.write_text('{"a": 1}', "utf-8")
    before = f.read_bytes()
    sleeps = []
    monkeypatch.setattr(D, "_sleep", sleeps.append)
    with FI.hold_open(f, share_read=False, share_write=False):
        r = D.read_json(f)
        assert (r.data, r.source, r.set_aside, r.bak_mtime) == (None, "locked", None, None)
        assert r.error.startswith("PermissionError:")
        assert len(sleeps) == 8 and sum(sleeps) <= 2.0 + 1e-9, "a start waits about 2 s at most"
        assert _names(og_tmp) == ["settings.json"], "not renamed, nothing beside it"
    assert f.read_bytes() == before
    # with a backup: its content for this run, the file still untouched
    D.atomic_write_text(f, '{"a": 2}', keep_bak=0)
    stamp = D.bak_path(f).stat().st_mtime
    sleeps.clear()
    with FI.hold_open(f, share_read=False, share_write=False):
        r = D.read_json(f, retries=1, max_wait=0.01)
        assert (r.data, r.source, r.set_aside, r.bak_mtime) == ({"a": 1}, "locked", None, stamp)
        assert len(sleeps) == 1 and _names(og_tmp) == ["settings.json", "settings.json.bak"]
    assert json.loads(f.read_text("utf-8")) == {"a": 2}
    assert D.read_json(f) == D.ReadResult({"a": 2}, "main", None, None, "")


def test_any_error_of_the_disk_is_locked_not_damage(og_tmp, monkeypatch):
    f = og_tmp / "tasks.json"
    f.write_text("[1]", "utf-8")
    monkeypatch.setattr(D, "_sleep", lambda s: None)
    real_open = open

    def flaky(path, mode="r", *a, **k):
        if Path(path).name == "tasks.json":
            raise OSError(errno.EIO, "I/O error")
        return real_open(path, mode, *a, **k)

    monkeypatch.setattr(D, "open", flaky, raising=False)
    r = D.read_json(f, expect=list)
    assert (r.data, r.source, r.set_aside) == (None, "locked", None) and r.error.startswith("OSError:")
    assert _names(og_tmp) == ["tasks.json"]


def test_a_reader_that_polls_logs_the_same_trouble_once(og_tmp, caplog):
    f = og_tmp / "login_guard.json"
    D.atomic_write_text(f, "{}")
    D.atomic_write_text(f, '{"x": {}}', keep_bak=0)
    f.unlink()
    with caplog.at_level("WARNING", logger="cozone.durable"):
        for _ in range(5):
            assert D.read_json(f).source == "bak"
    assert len([r for r in caplog.records if "login_guard.json" in r.getMessage()]) == 1


def test_a_damaged_file_whose_backup_is_held_is_left_alone(og_tmp, monkeypatch):
    f = og_tmp / "tasks.json"
    D.atomic_write_text(f, "[1]")
    D.atomic_write_text(f, "[1, 2]", keep_bak=0)
    FI.damage(f, "zero")
    monkeypatch.setattr(D, "_sleep", lambda s: None)
    with FI.hold_open(D.bak_path(f), share_read=False, share_write=False):
        r = D.read_json(f, expect=list)
        assert (r.data, r.source, r.set_aside) == (None, "locked", None)
        assert _names(og_tmp) == ["tasks.json", "tasks.json.bak"], "nothing moved: a later start can still recover"
    assert D.read_json(f, expect=list).data == [1]


# ====================================================================== C6 set_aside
def test_set_aside_keeps_v016s_name_then_adds_the_time_and_never_overwrites(og_tmp, monkeypatch):
    f = og_tmp / "tasks.json"
    assert D.set_aside(f) is None, "nothing to move"
    f.write_text("1", "utf-8")
    first = D.set_aside(f)
    assert first == og_tmp / "tasks.json.bad" and first.read_text("utf-8") == "1" and not f.exists()
    monkeypatch.setattr(D, "time", types.SimpleNamespace(strftime=lambda fmt: time.strftime(fmt, time.gmtime(0)),
                                                         time=time.time, monotonic=time.monotonic))
    f.write_text("2", "utf-8")
    second = D.set_aside(f)
    assert second == og_tmp / "tasks.json.bad-19700101-000000" and second.read_text("utf-8") == "2"
    f.write_text("3", "utf-8")
    third = D.set_aside(f)                                  # the same second
    assert third == og_tmp / "tasks.json.bad-19700101-000000-2" and third.read_text("utf-8") == "3"
    assert (first.read_text("utf-8"), second.read_text("utf-8")) == ("1", "2"), "never over another file"
    assert _names(og_tmp) == ["tasks.json.bad", "tasks.json.bad-19700101-000000", "tasks.json.bad-19700101-000000-2"]
    monkeypatch.undo()
    f.write_text("4", "utf-8")
    assert re.fullmatch(r"tasks\.json\.bad-\d{8}-\d{6}", D.set_aside(f).name)
    # a file that cannot be moved stays where it is
    f.write_text("5", "utf-8")
    with FI.hold_open(f):
        assert D.set_aside(f) is None and f.read_text("utf-8") == "5"
    with FI.hold_open(f, share_delete=True):                # (a holder that allows it: moved while it is open)
        moved = D.set_aside(f)
        assert moved is not None and moved.read_text("utf-8") == "5" and not f.exists()


def test_a_folder_in_the_files_place_is_damage_as_in_v016(og_tmp):
    f = og_tmp / "settings.json"
    f.mkdir()
    r = D.read_json(f)
    assert (r.data, r.source) == (None, "none") and r.set_aside == og_tmp / "settings.json.bad"
    assert (og_tmp / "settings.json.bad").is_dir() and not f.exists()


# ====================================================================== C6 WriteHealth
def test_write_health_tells_the_third_failure_in_a_row_and_the_recovery_once():
    h = D.WriteHealth()
    held = PermissionError(errno.EACCES, "held")
    assert h.threshold == 3
    assert h.record("tasks", False, held) is None and h.record("tasks", False, held) is None
    assert h.record("tasks", False, held) == D.describe(held) == "文件被其他程序占用或没有写入权限"
    assert h.record("tasks", False, held) is None and h.failures("tasks") == 4, "told once"
    assert h.record("settings", True) is None and h.record("settings", False, held) is None, "counted per kind"
    assert h.record("tasks", True) == "ok" and h.record("tasks", True) is None and h.failures("tasks") == 0
    # failures that never reached the threshold: nothing to take back
    assert h.record("tasks", False, held) is None and h.record("tasks", True) is None
    # in a row only
    for _ in range(4):
        assert h.record("tasks", False, held) is None
        assert h.record("tasks", False, held) is None
        assert h.record("tasks", True) is None
    once = D.WriteHealth(threshold=1)
    assert once.record("settings", False, OSError(errno.ENOSPC, "full")) == "磁盘已满"
    assert once.record("settings", True) == "ok"


def test_describe_words_a_failed_write():
    assert D.describe(OSError(errno.ENOSPC, "No space left on device")) == "磁盘已满"
    assert D.describe(PermissionError(errno.EACCES, "denied")) == "文件被其他程序占用或没有写入权限"
    sharing = OSError("in use")
    sharing.winerror = 32
    assert D.is_busy(sharing) and not D.is_full(sharing) and D.describe(sharing) == "文件被其他程序占用或没有写入权限"
    assert D.describe(OSError(SET.SETTINGS_LOCKED)) == SET.SETTINGS_LOCKED, "a message of our own stays as it is"
    assert D.describe(OSError(errno.EIO, "I/O error")).startswith("OSError: ")
    assert D.describe(None) == "写入失败" and D.describe(ValueError("x")) == "ValueError: x"


# ====================================================================== C6 the settings
def test_settings_atomic_write_text_is_durables_without_a_backup(fresh_appdata, monkeypatch):
    calls = []
    real = D.atomic_write_text
    monkeypatch.setattr(D, "atomic_write_text", lambda path, text, **kw: calls.append((Path(path).name, text, kw))
                        or real(path, text, **kw))
    SET.atomic_write_text(fresh_appdata / "x.json", "{}")
    SET.atomic_write_text(fresh_appdata / "x.json", "[]")
    mine = [c for c in calls if c[0] == "x.json"]
    assert mine == [("x.json", "{}", {}), ("x.json", "[]", {})], "durable's defaults: fsync, the GUI retry, no backup"
    assert _names(fresh_appdata, "x.json") == ["x.json"]
    # every module that writes through the settings' function gets the fsync with it
    for mod in ("cookies", "health", "notify_policy"):
        m = importlib.import_module(f"cozone.core.{mod}")
        assert m.atomic_write_text is SET.atomic_write_text, mod


def test_settings_load_recovered_and_read_only_are_never_saved():
    names = {f.name for f in dataclasses.fields(SET.Settings)}
    assert not {"load_recovered", "read_only", "load_errors"} & names
    assert SET.Settings.load_recovered is None and SET.Settings().read_only is False
    assert not {"load_recovered", "read_only"} & set(SET.asdict(SET.Settings()))
    assert SET.SETTINGS_LOCKED == "设置文件被占用，本次改动不会保存，关闭占用程序后重启应用"


def test_settings_load_from_the_file_the_backup_or_nothing(fresh_appdata):
    f = fresh_appdata / "settings.json"
    s = SET.Settings.load()
    assert (s.load_recovered, s.read_only, s.load_errors) == (None, False, []), "no file yet: the defaults"
    s.out_dir, s.max_tasks = "D:\\dl", 3
    s.save()
    t = SET.Settings.load()
    assert (t.load_recovered, t.read_only, t.load_errors) == (None, False, []) and t.out_dir == "D:\\dl"
    # damaged and no backup ('none'): v0.16's line, the defaults, the file kept aside
    FI.damage(f, "garble")
    n = SET.Settings.load()
    assert n.load_recovered == {"source": "none", "at": None, "aside": "settings.json.bad"} and n.read_only is False
    assert len(n.load_errors) == 1 and n.load_errors[0].startswith("settings.json 无法解析（")
    assert n.load_errors[0].endswith("），已恢复全部默认值")
    assert n.out_dir == SET.Settings().out_dir and n.max_tasks == SET.Settings().max_tasks
    assert _names(fresh_appdata, "settings.json") == ["settings.json.bad"]
    # damaged with a backup ('bak'): the backup's values, no load_errors line about the file
    D.atomic_write_text(f, json.dumps(SET.asdict(t)))
    D.atomic_write_text(f, json.dumps({**SET.asdict(t), "max_tasks": 9}), keep_bak=0)
    stamp = D.bak_path(f).stat().st_mtime
    FI.damage(f, "zero")
    b = SET.Settings.load()
    assert b.load_recovered["source"] == "bak" and b.load_recovered["at"] == stamp
    assert re.fullmatch(r"settings\.json\.bad-\d{8}-\d{6}", b.load_recovered["aside"])
    assert (b.out_dir, b.max_tasks, b.load_errors, b.read_only) == ("D:\\dl", 3, [], False)
    b.save()                                                # (whoever writes the file back: it is whole again)
    assert SET.Settings.load().load_recovered is None


def test_a_value_the_backup_holds_wrong_is_a_load_error_the_recovery_is_not(fresh_appdata):
    f = fresh_appdata / "settings.json"
    D.atomic_write_text(f, json.dumps({"out_dir": "D:\\dl", "max_tasks": "six"}))
    D.atomic_write_text(f, "{}", keep_bak=0)
    FI.damage(f, "truncate")
    s = SET.Settings.load()
    assert s.load_recovered["source"] == "bak" and s.out_dir == "D:\\dl"
    assert len(s.load_errors) == 1 and s.load_errors[0].startswith("max_tasks = 'six'")


@pytest.mark.parametrize("backup", [True, False])
def test_settings_held_by_another_program_are_read_only_and_never_overwritten(fresh_appdata, monkeypatch, backup):
    f = fresh_appdata / "settings.json"
    s = SET.Settings()
    s.out_dir, s.max_tasks = "D:\\dl", 3
    s.save()
    if backup:
        D.atomic_write_text(f, f.read_text("utf-8"), keep_bak=0)
    before, listing = f.read_bytes(), _names(fresh_appdata, "settings.json")
    monkeypatch.setattr(D, "_sleep", lambda secs: None)
    with FI.hold_open(f, share_read=False, share_write=False):
        k = SET.Settings.load()
        assert k.read_only is True and k.load_errors == []
        assert k.load_recovered["source"] == "locked" and k.load_recovered["aside"] == ""
        if backup:
            assert isinstance(k.load_recovered["at"], float) and (k.out_dir, k.max_tasks) == ("D:\\dl", 3)
        else:
            assert k.load_recovered["at"] is None and k.out_dir == SET.Settings().out_dir, "the defaults, in memory"
        with pytest.raises(OSError) as ei:
            k.save()
        assert str(ei.value) == SET.SETTINGS_LOCKED
        assert _names(fresh_appdata, "settings.json") == listing, "not set aside, not renamed, nothing written"
    # ... and not once the other program let go either: this run never writes it
    k.max_tasks = 1
    with pytest.raises(OSError):
        k.save()
    assert f.read_bytes() == before and _names(fresh_appdata, "settings.json") == listing
    assert SET.Settings.load().read_only is False, "the next start reads it as ever"


def test_a_settings_file_cannot_set_what_is_never_saved(fresh_appdata):
    f = fresh_appdata / "settings.json"
    f.write_text(json.dumps({"read_only": True, "load_recovered": {"source": "locked"}, "load_errors": ["x"],
                             "save": 1, "probe_scope": "x", "_probe_pair": [1, 2], "max_tasks": 5}), "utf-8")
    s = SET.Settings.load()
    assert s.read_only is False and s.load_recovered is None and s.load_errors == [] and s.max_tasks == 5
    assert callable(s.save) and s.probe_scope() == "mine"
    s.save()
    assert json.loads(f.read_text("utf-8"))["max_tasks"] == 5


# ====================================================================== C3 the default tables
def test_the_default_tables_keep_v016s_entries_and_append_the_new_platforms():
    new = [p for p in P.REGISTRY if p.since >= 17]
    # (v0.18: every platform added since v0.17 - platforms.ADDED; NEW_IN_V017 still names v0.17's)
    assert [p.key for p in new] == list(P.ADDED) and "sites" in P.NEW_IN_V017
    assert declared_append(V016_LIMITS, SET.DEFAULT_LIMITS) == [p.key for p in new]
    assert declared_append(V016_SLEEP, SET.DEFAULT_SLEEP) == [p.key for p in new if p.web]
    assert declared_append(V016_BULK_PACING, SET.DEFAULT_BULK_PACING) == [p.key for p in new if p.bulk is not None]
    assert declared_append(V016_RATE_MIN_COOLDOWN, S.RATE_MIN_COOLDOWN) == [p.key for p in new if p.min_cooldown > 0]
    # the new entries are the registry's
    for p in new:
        assert SET.DEFAULT_LIMITS[p.key] == p.limit and type(SET.DEFAULT_LIMITS[p.key]) is int
        if p.web:
            assert SET.DEFAULT_SLEEP[p.key] == p.sleep and type(SET.DEFAULT_SLEEP[p.key]) is float
        if p.bulk is not None:
            assert SET.DEFAULT_BULK_PACING[p.key] == {"gap_s": [p.bulk[0], p.bulk[1]], "daily_cap": p.bulk[2]}
    assert SET.DEFAULT_LIMITS["sites"] == 1 and SET.DEFAULT_SLEEP["sites"] == 3.0
    assert SET.DEFAULT_BULK_PACING["sites"] == {"gap_s": [15, 30], "daily_cap": 200}
    assert "sites" not in S.RATE_MIN_COOLDOWN
    if P.BLUESKY_BUILTIN:
        assert (SET.DEFAULT_LIMITS["bluesky"], SET.DEFAULT_SLEEP["bluesky"]) == (1, 1.0)
        assert SET.DEFAULT_BULK_PACING["bluesky"] == {"gap_s": [3, 6], "daily_cap": 0}


def test_the_registry_reproduces_the_tables_exactly():
    """The same tables built from the descriptors alone (what v0.18 will do): contents, order and types equal."""
    limits = {p.key: p.limit for p in P.REGISTRY}
    sleep = {p.key: p.sleep for p in P.REGISTRY if p.web}
    rate = {p.key: p.min_cooldown for p in P.REGISTRY if p.min_cooldown > 0}

    def bulk_of(entries) -> dict:
        return {p.key: {"gap_s": [p.bulk[0], p.bulk[1]], "daily_cap": p.bulk[2]} for p in entries
                if p.bulk is not None}

    old = [p for p in P.REGISTRY if p.since < 17]
    bulk = {**bulk_of(old), "*": {"gap_s": [0, 2], "daily_cap": 0},
            **bulk_of(p for p in P.REGISTRY if p.since >= 17)}
    for derived, table in ((limits, SET.DEFAULT_LIMITS), (sleep, SET.DEFAULT_SLEEP), (bulk, SET.DEFAULT_BULK_PACING),
                           (rate, S.RATE_MIN_COOLDOWN)):
        assert list(derived.items()) == list(table.items())
        assert [type(v) for v in derived.values()] == [type(v) for v in table.values()]
    # ... and for the 10 platforms of v0.16 they are v0.16's literals
    assert {p.key: p.limit for p in old} == V016_LIMITS and {p.key: p.sleep for p in old if p.web} == V016_SLEEP
    assert {**bulk_of(old), "*": V016_BULK_PACING["*"]} == V016_BULK_PACING
    assert {p.key: p.min_cooldown for p in old if p.min_cooldown > 0} == V016_RATE_MIN_COOLDOWN
    assert [type(g) for e in SET.DEFAULT_BULK_PACING.values() for g in e["gap_s"]] == [int] * 2 * len(bulk)


def test_fresh_settings_and_an_old_file_get_the_new_platforms_defaults(fresh_appdata):
    s = SET.Settings()
    assert s.limits == SET.DEFAULT_LIMITS and s.limits is not SET.DEFAULT_LIMITS
    assert s.sleep == SET.DEFAULT_SLEEP and s.bulk_pacing == SET.DEFAULT_BULK_PACING
    assert s.bulk_pacing["sites"] is not SET.DEFAULT_BULK_PACING["sites"]
    assert s.bulk_pacing_for("sites") == {"gap_s": (15, 30), "daily_cap": 200}
    assert s.bulk_pacing_for("weibo") == {"gap_s": (0, 2), "daily_cap": 0}, "an older platform without one: '*'"
    # a settings.json of v0.16: its values stay, the new platforms are filled in, nothing is noted
    old = {"limits": {**V016_LIMITS, "x": 4}, "sleep": {**V016_SLEEP, "x": 2.5},
           "bulk_pacing": {**copy.deepcopy(V016_BULK_PACING), "instagram": {"gap_s": [30, 60], "daily_cap": 100}}}
    (fresh_appdata / "settings.json").write_text(json.dumps(old), "utf-8")
    t = SET.Settings.load()
    assert t.load_errors == []
    assert t.limits == {**SET.DEFAULT_LIMITS, "x": 4} and t.sleep == {**SET.DEFAULT_SLEEP, "x": 2.5}
    assert t.bulk_pacing == {**SET.DEFAULT_BULK_PACING, "instagram": {"gap_s": [30, 60], "daily_cap": 100}}


# ====================================================================== C7 the scheduler
def spec(url: str = "https://x.com/someone/status/1", platform: str = "x", kind: str = "single",
         out: str = ".", **options) -> TaskSpec:
    return TaskSpec(url=url, platform=platform, kind=kind, out_dir=out, options=TaskOptions(**options))


@pytest.fixture
def sched(monkeypatch, fresh_appdata):
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    changes: list = []
    s = S.Scheduler(lambda: (6, {"x": 1}), changes.append)
    s.changes = changes
    yield s
    s.shutdown()


@pytest.fixture
def runner(monkeypatch, og_tmp, fresh_appdata):
    """A Scheduler whose ``run(st, events)`` drives one attempt through the real ``_run`` / ``_finish`` (the worker's
    events scripted); ``fed`` collects the spec each attempt's worker got.  The queue is paused, no automatic retry."""
    box = {"events": []}

    class _Proc:
        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    s_fed: list = []
    monkeypatch.setattr(S, "spawn_worker", lambda job=None: _Proc())
    monkeypatch.setattr(S, "feed_spec", lambda proc, sp: s_fed.append(sp))
    monkeypatch.setattr(S, "iter_events", lambda proc: iter(list(box["events"])))
    s = S.Scheduler(lambda: (4, {}), lambda st: None, auto_retry=lambda: 0)
    s.set_paused(True)
    s.fed, s.notices, s.updates = s_fed, [], []
    s.check_updates = lambda: True
    s.last_update_time = lambda: 0.0
    s.apply_updates = lambda: s.updates.append(1) or {}
    s.on_notice = lambda title, text: s.notices.append((title, text))

    def run(st, events):
        box["events"] = events
        st.status = S.RUNNING
        s._run(st)

    s.run = run
    try:
        yield s
    finally:
        s.shutdown()


def _finish(sched, st, status=None):
    with sched._lock:
        st.status = status or S.DONE


def test_retry_has_the_contracts_signature():
    assert _shape(S.Scheduler.retry) == [("task_id", POS, REQUIRED), ("hold", POS, ""), ("full_scan", KW, False),
                                         ("options", KW, None), ("priority", KW, None), ("intent_id", KW, None)]


def test_retry_full_scan_marks_the_next_attempt_and_never_touches_the_options(sched):
    st = sched.add(spec("https://www.instagram.com/someone/", "instagram", "profile", stop_on_existing=10))
    _finish(sched, st)
    before = dataclasses.asdict(st.spec.options)
    sched.retry(st.id)
    assert st.status == S.QUEUED and st.interrupted is False, "a plain 重试 stays incremental"
    _finish(sched, st)
    sched.changes.clear()
    sched.retry(st.id, full_scan=True)
    assert st.status == S.QUEUED and st.interrupted is True
    assert dataclasses.asdict(st.spec.options) == before and st.spec.options.rescan is False
    assert sched.changes == [st]
    # with a hold: paused with the note and marked in the same step
    _finish(sched, st, S.FAILED)
    st.interrupted = False
    sched.retry(st.id, "等你选", full_scan=True)
    assert (st.status, st.message, st.interrupted) == (S.PAUSED, "等你选", True)
    # a queued or running task is left as it is
    other = sched.add(spec("https://x.com/a/status/2"))
    sched.retry(other.id, full_scan=True)
    assert other.status == S.QUEUED and other.interrupted is False


def test_full_scan_is_one_full_scan_then_the_task_is_incremental_again(runner, og_tmp):
    s = runner
    st = s.add(spec("https://www.instagram.com/someone/", "instagram", "profile", str(og_tmp), stop_on_existing=3))

    def file_ev(n):
        return {"t": "file", "status": "ok", "path": str(og_tmp / f"20260101_P{n:04d}_1.jpg"), "msg": ""}

    s.run(st, [file_ev(1), {**DONE_EV, "ok": 1, "incomplete": True}])
    assert st.status == S.DONE and st.incomplete and s.fed[-1].options.stop_on_existing == 3
    s.retry(st.id, full_scan=True)
    s.run(st, [file_ev(2), {**DONE_EV, "ok": 1}])
    assert (s.fed[-1].options.stop_on_existing, s.fed[-1].options.rescan) == (0, True), "the worker scans everything"
    assert (st.spec.options.stop_on_existing, st.spec.options.rescan) == (3, False), "the task keeps its own options"
    assert any("本次忽略「只补新内容」做一次完整扫描" in m for _, _, m in st.logs)
    assert st.status == S.DONE and not st.incomplete and st.interrupted is False, "a complete run ends it"
    s.retry(st.id)
    s.run(st, [file_ev(3), {**DONE_EV, "ok": 1}])
    assert (s.fed[-1].options.stop_on_existing, s.fed[-1].options.rescan) == (3, False), "incremental again"
    assert json.loads(json.dumps(st.to_dict()))["spec"]["options"]["stop_on_existing"] == 3


def test_retry_replaces_options_and_priority_in_one_locked_step(sched, monkeypatch):
    st = sched.add(spec("https://www.instagram.com/someone/", "instagram", "profile", stop_on_existing=10),
                   priority=S.PRIORITY_AUTO)
    _finish(sched, st)
    owned, seen = [], []
    real = S.Scheduler._requeue
    monkeypatch.setattr(S.Scheduler, "_requeue",
                        lambda self, *a, **k: owned.append(self._lock._is_owned()) or real(self, *a, **k))
    sched.on_change = lambda t: seen.append((t.status, t.spec.options.max_items, t.priority, t.interrupted))
    new = TaskOptions(max_items=5, stop_on_existing=0, captions=True, yt={"codec": "best"})
    sched.retry(st.id, options=new, priority=S.PRIORITY_NORMAL, full_scan=True)
    assert owned == [True]
    assert seen == [(S.QUEUED, 5, S.PRIORITY_NORMAL, True)], "the owner never sees a half-changed row"
    assert st.spec.options == new and st.spec.options is not new and st.spec.options.yt is not new.yt, "a copy"
    assert S.priority_tier(st.priority) == "manual"
    # None leaves both as they are
    _finish(sched, st)
    sched.retry(st.id)
    assert st.spec.options == new and st.priority == S.PRIORITY_NORMAL
    # only the priority, only the options
    _finish(sched, st)
    sched.retry(st.id, priority=S.PRIORITY_BULK)
    assert st.spec.options == new and st.priority == S.PRIORITY_BULK
    _finish(sched, st)
    sched.retry(st.id, "等你选", options=TaskOptions(max_items=1))
    assert (st.status, st.message, st.spec.options.max_items, st.priority) == (S.PAUSED, "等你选", 1, S.PRIORITY_BULK)
    # a queued task keeps its options; junk is refused before anything changes
    q = sched.add(spec("https://x.com/a/status/2", max_items=7))
    sched.retry(q.id, options=new, priority=S.PRIORITY_BULK)
    assert (q.spec.options.max_items, q.priority) == (7, S.PRIORITY_NORMAL)
    _finish(sched, q, S.FAILED)
    with pytest.raises(TypeError):
        sched.retry(q.id, options={"max_items": 1})
    assert (q.status, q.spec.options.max_items) == (S.FAILED, 7)


def test_on_health_is_a_hook_that_does_nothing_until_it_is_set(sched):
    assert S.HEALTH_STATES == ("loop_error", "ok")
    assert sched.on_health("loop_error", "下载队列调度出错") is None and sched.on_health("ok", "") is None
    assert _shape(sched.on_health) == [("state", POS, REQUIRED), ("text", POS, REQUIRED)]
    told = []
    sched.on_health = lambda state, text: told.append((state, text))
    sched.on_health("ok", "")
    assert told == [("ok", "")]


def _fail_three(s, og_tmp, platform: str, url: str):
    tasks = []
    for i in range(3):
        st = s.add(spec(url.format(i), platform, "single", str(og_tmp)))
        s.run(st, [{"t": "error", "msg": "JSONDecodeError: Expecting value", "kind": "transient"}, DONE_EV])
        tasks.append(st)
    return tasks


def test_failure_notice_follows_the_registry():
    assert S.failure_notice("sites") is False
    assert all(S.failure_notice(p.key) is p.failure_notice for p in P.REGISTRY)
    assert all(S.failure_notice(p.key) for p in P.REGISTRY if p.since < 17 and p.key != "bt"), "every active v0.16 platform keeps it"
    assert S.failure_notice("bt") is False  # v0.26.2: built-in BT retired
    assert S.failure_notice("nope") is True and S.failure_notice("") is True and S.failure_notice(None) is True
    assert P.kernel_of("sites") == "own" and "own" not in S.UPDATABLE_KERNELS, "no kernel update for 其他网站 either"


def test_repeated_failures_of_other_sites_are_no_platform_failure(runner, og_tmp):
    s = runner
    tasks = _fail_three(s, og_tmp, "sites", "https://example.org/gallery/{}")
    assert [t.status for t in tasks] == [S.FAILED] * 3 and all(t.message.startswith("JSONDecodeError") for t in tasks)
    assert s.notices == [] and s.updates == [] and s._failures == {} and not s._notified
    assert not any(S.PLATFORM_FAIL_NOTE in t.message for t in tasks)
    assert not any(S.PLATFORM_FAIL_NOTE in m for t in tasks for _, _, m in t.logs)
    # the control: a platform of v0.16 the kernel update cannot help says it once, as before
    tasks = _fail_three(s, og_tmp, "weibo", "https://weibo.com/1234567890/R{}")
    assert [t for t, _ in s.notices] == ["平台多次失败"] and all(S.PLATFORM_FAIL_NOTE in t.message for t in tasks)
    assert s.updates == []


def test_scheduler_state_keeps_v016s_keys_and_reserves_two(sched):
    assert S.WAITS_V017_KEYS == ("rest_until", "pace_session")
    out = sched.export_waits()
    assert V016_WAITS_KEYS <= set(out) <= V016_WAITS_KEYS | set(S.WAITS_V017_KEYS)
    assert all(k in (S.Scheduler.export_waits.__doc__ or "") for k in S.WAITS_V017_KEYS)
    # a file that carries them (written by a later build) is taken as ever, never an error
    now = sched.clock()
    sched.import_waits({"saved": now, "paused": False, "cooldown_until": {"x": now + 300},
                        "rest_until": {"instagram": now + 60, "junk": "soon"},
                        "pace_session": {"instagram": {"since": now - 100, "last_end": now - 5}, "x": None}})
    assert sched.cooldown_until["x"] == now + 300 and sched.platform_block("x") == "cooldown"


# ====================================================================== C8 the diagnostics bundle
def test_the_bundle_never_holds_the_notice_history_or_a_backup(og_tmp):
    app = og_tmp / "app"
    day = time.strftime("%Y-%m-%d")
    files = {
        "settings.json": '{"out_dir": "D:\\\\dl"}',
        "settings.json.bak": '{"out_dir": "D:\\\\dl", "proxy": "http://u:SECRETBAK@h:1"}',
        "settings.json.bad": "SECRETBAD",
        "tasks.json": "[]",
        "tasks.json.bak": '[{"spec": {"url": "https://www.instagram.com/secret_author_bak/"}}]',
        "tasks.json.bad-20261112-041000": "SECRETBADTIME",
        "login_guard.json": '{"instagram": {"since": 1, "reason": "r", "url": ""}}',
        "login_guard.json.bak": '{"instagram": {"since": 1, "reason": "SECRETGUARD", "url": ""}}',
        "notices.json": json.dumps({"v": 1, "seen": 0, "entries": [{"t": 1, "title": "订阅更新",
                                                                    "text": "secret_author_notice 有 3 个新作品"}]}),
        "notify_state.json": '{"login:instagram": {"day": "2026-11-12", "at": 1, "sig": "", "n": 1}}',
        "health.json": '{"runs": []}',
        "captures/x/20261112-000000_a.json": '{"k": "str"}',
        "captures/x/notices.json": '{"k": "SECRETCAP"}',
        "captures/x/20261112-000001_b.json.bak": '{"k": "SECRETCAPBAK"}',
        "logs/app.log": "app line\n",
        "logs/app.log.bak": "SECRETLOGBAK\n",
        f"logs/{day}/120000_abc.log": "task line\n",
        f"logs/{day}/120000_abc.log.bak": "SECRETTASKBAK\n",
        f"logs/{day}/notices.json": "SECRETDAY\n",
    }
    for name, text in files.items():
        p = app / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, "utf-8")
    path = DG.build_bundle(og_tmp / "out", app_dir=app)
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        blob = "\n".join(z.read(n).decode("utf-8", "replace") for n in names)
        manifest = z.read("MANIFEST.txt").decode("utf-8")
    assert not [n for n in names if DG.never_bundled(n)], names
    assert not [n for n in names if "notices" in n or n.endswith(".bak") or ".bad" in n], names
    assert "SECRET" not in blob and "secret_author" not in blob
    # what was in the bundle before still is
    for kept in ("settings.json", "login_guard.json", "notify_state.json", "health.json", "logs/app.log",
                 f"logs/{day}/120000_abc.log", "captures/x/20261112-000000_a.json", "MANIFEST.txt"):
        assert kept in names, kept
    assert "notices.json" not in manifest and ".bak" not in manifest and ".bad" not in manifest


def test_never_bundled_names():
    for name in ("notices.json", "NOTICES.JSON", "logs/2026-11-12/notices.json", "settings.json.bak",
                 "x\\tasks.json.BAK", "tasks.json.bad", "tasks.json.bad-20261112-041000",
                 "tasks.json.bad-20261112-041000-2"):
        assert DG.never_bundled(name), name
    for name in ("settings.json", "notify_state.json", "tasks_summary.json", "logs/app.log", "logs/app.log.1",
                 "captures/x/a.json", "notices.json.txt", "bak", "x.bakery", "bad.json", "", None):
        assert not DG.never_bundled(name), name


# ====================================================================== C13 fault_inject
def test_fault_inject_interface():
    assert _shape(FI.hold_open) == [("path", POS, REQUIRED), ("share_delete", KW, False), ("share_write", KW, True),
                                    ("share_read", KW, True)]
    assert _shape(FI.damage) == [("path", POS, REQUIRED), ("mode", POS, REQUIRED)]
    assert _shape(FI.disk_full) == [("monkeypatch", POS, REQUIRED), ("folder", POS, REQUIRED)]
    assert FI.DAMAGE_MODES == ("zero", "truncate", "garble")
    tree = ast.parse((ROOT / "tests" / "tools" / "fault_inject.py").read_text("utf-8"))
    imported = {(n.module if isinstance(n, ast.ImportFrom) else a.name).split(".")[0]
                for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
    assert imported <= {"__future__", "builtins", "contextlib", "errno", "io", "os", "sys", "pathlib", "ctypes"}, \
        "the standard library only"


def test_hold_open_holds_a_file_the_way_another_program_does(og_tmp):
    f = og_tmp / "tasks.json"
    f.write_text("[1]", "utf-8")
    with FI.hold_open(f) as held:
        assert held == f
        assert f.read_text("utf-8") == "[1]", "readable"
        with open(f, "r+", encoding="utf-8") as fh:         # writable in place
            fh.write("[2]")
        (og_tmp / "new").write_text("[3]", "utf-8")
        with pytest.raises(PermissionError):
            os.replace(og_tmp / "new", f)
        with pytest.raises(PermissionError):
            os.remove(f)
        with pytest.raises(PermissionError):
            os.rename(f, og_tmp / "moved")
    os.replace(og_tmp / "new", f)
    assert f.read_text("utf-8") == "[3]"
    with FI.hold_open(f, share_read=False, share_write=False):          # held exclusively
        with pytest.raises(PermissionError) as ei:
            f.read_text("utf-8")
        assert ei.value.errno == errno.EACCES and D.is_busy(ei.value)
    with FI.hold_open(f, share_write=False):
        assert f.read_text("utf-8") == "[3]"
        with pytest.raises(PermissionError):
            open(f, "r+")                                               # noqa: SIM115
    with FI.hold_open(f, share_delete=True):                            # a polite holder
        (og_tmp / "new").write_text("[4]", "utf-8")
        with pytest.raises(PermissionError):
            os.replace(og_tmp / "new", f)                               # (Windows never replaces an open file)
        os.rename(f, og_tmp / "moved")                                  # ... but it can be moved away
        os.replace(og_tmp / "new", f)
    assert f.read_text("utf-8") == "[4]" and (og_tmp / "moved").read_text("utf-8") == "[3]"
    with pytest.raises(OSError):
        with FI.hold_open(og_tmp / "missing.json"):
            pass
    try:                                                    # the handle is closed when the block raises
        with FI.hold_open(f):
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    os.remove(f)


def test_damage_zero_truncate_garble(og_tmp):
    f = og_tmp / "settings.json"
    text = json.dumps({"out_dir": "D:\\dl", "max_tasks": 3})
    f.write_text(text, "utf-8")
    assert FI.damage(f, "zero") == len(text) and f.read_bytes() == b"\x00" * len(text)
    f.write_text(text, "utf-8")
    assert FI.damage(f, "truncate") == len(text) // 2 and f.read_bytes() == text.encode()[:len(text) // 2]
    f.write_text(text, "utf-8")
    assert FI.damage(f, "garble") == len(text) and f.read_bytes() != text.encode()
    with pytest.raises(UnicodeDecodeError):
        f.read_bytes().decode("utf-8")
    for tiny in ("{}", "[]", "1"):
        for mode in FI.DAMAGE_MODES:
            f.write_text(tiny, "utf-8")
            FI.damage(f, mode)
            with pytest.raises(ValueError):
                json.loads(f.read_bytes().decode("utf-8-sig"))
    with pytest.raises(ValueError):
        FI.damage(f, "shred")
    with pytest.raises(OSError):
        FI.damage(og_tmp / "missing.json", "zero")


def test_disk_full_refuses_every_write_into_the_folder_and_nothing_else(og_tmp, monkeypatch):
    full, other = og_tmp / "full", og_tmp / "other"
    (full / "sub").mkdir(parents=True)
    other.mkdir()
    (full / "old.json").write_text("old", "utf-8")
    with monkeypatch.context() as m:
        state = FI.disk_full(m, full)
        assert (full / "old.json").read_text("utf-8") == "old", "reads go on"
        for write in (lambda: open(full / "a.txt", "w"),                                    # noqa: SIM115
                      lambda: open(full / "sub" / "a.txt", "ab"),                           # noqa: SIM115
                      lambda: (full / "b.txt").write_text("x", "utf-8"),
                      lambda: (full / "old.json").open("r+"),
                      lambda: os.open(full / "c.txt", os.O_WRONLY | os.O_CREAT)):
            with pytest.raises(OSError) as ei:
                write()
            assert ei.value.errno == errno.ENOSPC and D.is_full(ei.value)
        assert len(state.refused) == 5
        (other / "a.txt").write_text("fine", "utf-8")
        # durable: the write fails, the old file is intact, the reason reads 「磁盘已满」
        with pytest.raises(OSError) as ei:
            D.atomic_write_text(full / "old.json", "new")
        assert D.describe(ei.value) == "磁盘已满" and (full / "old.json").read_text("utf-8") == "old"
        assert _names(full) == ["old.json", "sub"]
    (full / "a.txt").write_text("back", "utf-8")
    assert (full / "a.txt").read_text("utf-8") == "back" and (other / "a.txt").read_text("utf-8") == "fine"
