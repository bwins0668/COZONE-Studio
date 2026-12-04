"""Independent restart/short-write counterexamples for account and default-directory protection."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from cozone.core import durable, login_guard as LG, settings as SET


@pytest.fixture(autouse=True)
def isolated(fresh_appdata, monkeypatch):
    LG._state = LG._sig = None
    monkeypatch.setattr(durable, "_sleep", lambda seconds: None)
    yield
    LG._state = LG._sig = None


def write_guard(path, keys):
    path.write_text(json.dumps({k: {"since": 1, "reason": "真实验证保持", "url": ""} for k in keys}), "utf-8")


def test_reset_stays_unconfirmed_if_the_process_exits_before_its_first_save():
    path = SET.app_dir() / "settings.json"
    path.write_bytes(b"{ damaged original")
    assert SET.Settings.load().defaults_only()
    assert not path.exists() and list(path.parent.glob("settings.json.bad*"))
    assert SET.Settings.load().defaults_only(), "a crash before automatic save must not trust the default directory"
    child = subprocess.run([sys.executable, "-X", "utf8", "-c",
                            "from cozone.core.settings import Settings; print(Settings.load().defaults_only())"],
                           env=dict(os.environ), capture_output=True, encoding="utf-8", timeout=15)
    assert child.returncode == 0 and child.stdout.strip() == "True", child.stderr


@pytest.mark.parametrize("component", ["settings", "guard"])
def test_a_damaged_original_that_cannot_be_preserved_is_never_replaced(component, monkeypatch):
    path = SET.app_dir() / ("settings.json" if component == "settings" else LG.FILE_NAME)
    original = b'{"douyin": {"reason": "salvage me"}, broken'
    path.write_bytes(original)
    if component == "settings":
        durable.bak_path(path).write_text('{"max_tasks": 2}', "utf-8")
    else:
        write_guard(durable.bak_path(path), ("tiktok",))
    monkeypatch.setattr(durable, "set_aside", lambda path: None)
    if component == "settings":
        loaded = SET.Settings.load()
        with pytest.raises(OSError):
            loaded.save()
    else:
        assert LG.held("tiktok")
        LG.hold("instagram", "新的真实验证")
    assert path.read_bytes() == original


def test_guard_stat_denied_is_not_mistaken_for_a_missing_file(monkeypatch):
    path = LG.guard_file()
    write_guard(path, ("douyin",))
    original = path.read_bytes()
    monkeypatch.setattr(LG, "_stat_sig", lambda p: (str(p), None, None))
    monkeypatch.setattr(durable, "read_json", lambda *args, **kwargs: durable.ReadResult(None, "locked"))
    assert LG.blocks("instagram", {"file": "synthetic.txt"})
    LG.hold("tiktok", "新的真实验证")
    assert path.read_bytes() == original


def test_guard_damage_followed_by_a_short_write_still_holds_after_restart(monkeypatch):
    path = LG.guard_file()
    path.write_text('{"douyin": {"reason": "real"}, broken', "utf-8")

    def failed(*args, **kwargs):
        raise OSError("disk full")

    with monkeypatch.context() as m:
        m.setattr(durable, "atomic_write_text", failed)
        assert set(LG.all_held()) == {"douyin", "instagram"}
    assert not path.exists()
    LG._state = LG._sig = None
    assert set(LG.all_held()) == {"douyin", "instagram"}


def test_an_unfinished_guard_recovery_survives_a_new_process(monkeypatch):
    path = LG.guard_file()
    path.write_text('{"douyin": {"reason": "real"}, broken', "utf-8")
    with monkeypatch.context() as m:
        m.setattr(durable, "atomic_write_text", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("full")))
        assert LG.held("douyin")
    script = "import json; from cozone.core import login_guard; print(json.dumps(login_guard.all_held()))"
    child = subprocess.run([sys.executable, "-X", "utf8", "-c", script],
                           env=dict(os.environ), capture_output=True, encoding="utf-8", timeout=15)
    assert child.returncode == 0 and set(json.loads(child.stdout)) == {"douyin", "instagram"}, child.stderr


def test_temporary_instagram_hold_does_not_leak_after_multiple_locked_updates(monkeypatch):
    path = LG.guard_file()
    write_guard(path, ("douyin",))
    original = path.read_bytes()
    real_read = durable.read_json
    with monkeypatch.context() as m:
        m.setattr(durable, "read_json", lambda *args, **kwargs: durable.ReadResult(None, "locked"))
        assert LG.held("instagram")["reason"] == LG.LOCKED_REASON
        LG.hold("tiktok", "真实验证1")
        LG.hold("threads", "真实验证2")
        assert "instagram" not in LG._pending and path.read_bytes() == original
    monkeypatch.setattr(LG, "LOCKED_RETRY_S", 0)
    assert durable.read_json is real_read
    assert set(LG.all_held()) == {"douyin", "tiktok", "threads"}
    assert "instagram" not in json.loads(path.read_text("utf-8"))


def test_the_release_notice_stays_when_the_original_could_not_be_preserved(monkeypatch):
    from cozone.gui import mw_selfcheck as SC

    path = LG.guard_file()
    path.write_bytes(b"{ broken original")
    monkeypatch.setattr(durable, "set_aside", lambda path: None)
    assert LG.held("instagram")
    dropped, notices = [], []
    window = SimpleNamespace(sched=SimpleNamespace(refresh_verify_gates=lambda: None),
                             notices=SimpleNamespace(drop=dropped.append),
                             notify=lambda text, **kwargs: notices.append((text, kwargs)))
    SC.SelfCheckMixin._selfcheck_release(window, ("instagram",))
    assert not dropped and LG.held("instagram") and "尚未解除" in notices[-1][0]
