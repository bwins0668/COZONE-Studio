"""A held verification file never opens an account-safety gap or receives precautionary state."""
import importlib.util
import json
from pathlib import Path

import pytest

from cozone.core import durable
from cozone.core import login_guard as LG

spec = importlib.util.spec_from_file_location("guard_lock_faults", Path(__file__).parent / "tools" / "fault_inject.py")
faults = importlib.util.module_from_spec(spec)
spec.loader.exec_module(faults)


@pytest.fixture(autouse=True)
def isolate(fresh_appdata, monkeypatch):
    LG._state = LG._sig = None
    monkeypatch.setattr(durable, "_sleep", lambda seconds: None)
    yield
    LG._state = LG._sig = None


def _write(path, keys):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({key: {"since": 1, "reason": "真实验证保持", "url": ""} for key in keys}), "utf-8")


def test_first_locked_read_preserves_backup_then_reads_the_original_after_unlock(monkeypatch):
    path = LG.guard_file()
    _write(path, ("instagram", "douyin"))
    _write(durable.bak_path(path), ("instagram",))
    original = path.read_bytes()
    with faults.hold_open(path, share_read=False, share_write=False):
        assert LG.blocks("instagram", {"file": "synthetic.txt"})
        assert not LG.blocks("instagram", {})
        assert LG.is_locked() and not LG.release("instagram")
    assert path.read_bytes() == original
    assert LG.blocks("instagram", {"browser": "synthetic"})
    monkeypatch.setattr(LG, "LOCKED_RETRY_S", 0)
    assert set(LG.all_held()) == {"instagram", "douyin"}
    assert path.read_bytes() == original and not list(path.parent.glob("login_guard.json.bad*"))


def test_precautionary_hold_is_never_written_or_merged_as_a_real_hold(monkeypatch):
    path = LG.guard_file()
    _write(path, ("douyin",))
    with faults.hold_open(path, share_read=False, share_write=False):
        assert LG.blocks("instagram", {"file": "synthetic.txt"})
        assert LG.held("instagram")["reason"] == LG.LOCKED_REASON
        assert LG.hold("tiktok", "新的真实验证")
        assert "instagram" not in LG._pending
    monkeypatch.setattr(LG, "LOCKED_RETRY_S", 0)
    assert set(LG.all_held()) == {"douyin", "tiktok"}
    assert set(json.loads(path.read_text("utf-8"))) == {"douyin", "tiktok"}


def test_unreadable_but_replaceable_original_is_never_overwritten(monkeypatch):
    path = LG.guard_file()
    _write(path, ("douyin",))
    original = path.read_bytes()
    real_read = durable.read_json

    def unreadable(target, **kwargs):
        if Path(target) == path:
            return durable.ReadResult(None, "locked", None, None, "denied")
        return real_read(target, **kwargs)

    monkeypatch.setattr(durable, "read_json", unreadable)
    assert LG.blocks("instagram", {"file": "synthetic.txt"})
    LG.hold("tiktok", "需要验证")
    assert path.read_bytes() == original
