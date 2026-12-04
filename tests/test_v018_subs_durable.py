"""Actual files and Windows sharing failures: never overwrite an unreadable subscription list."""
from __future__ import annotations

import importlib.util
import json
from dataclasses import asdict
from pathlib import Path

import pytest

from cozone.core import durable
from cozone.core.subscriptions import SubscriptionStore

_spec = importlib.util.spec_from_file_location("fault_inject", Path(__file__).parent / "tools" / "fault_inject.py")
FI = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(FI)


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(durable, "_sleep", lambda s: None)


def create(root):
    s = SubscriptionStore(root / "subscriptions.json")
    first, _ = s.add("https://x.com/first")
    # A real removal creates the dedicated backup. Undo and later additions must preserve that snapshot.
    assert s.remove([first.key]) == 1 and s.undo_remove() == 1
    s.add("https://x.com/second")
    return s


def test_normal_saves_preserve_the_explicit_pre_removal_backup(og_tmp):
    s = create(og_tmp)
    original = s.backup_path.read_bytes()
    assert len(json.loads(s.backup_path.read_text("utf-8"))) == 1
    s.add("https://x.com/third")
    assert s.backup_path.read_bytes() == original
    assert len(SubscriptionStore.load(s.path)) == 3


@pytest.mark.parametrize("mode", FI.DAMAGE_MODES)
@pytest.mark.parametrize("backup", [False, True])
def test_damage_is_preserved_and_only_a_valid_backup_is_restored(og_tmp, mode, backup):
    s = create(og_tmp)
    if not backup:
        s.backup_path.unlink()
    FI.damage(s.path, mode)
    damaged = s.path.read_bytes()
    r = SubscriptionStore.load(s.path)
    aside = list(og_tmp.glob("subscriptions.json.bad*"))
    assert len(aside) == 1 and aside[0].read_bytes() == damaged
    if backup:
        assert len(r) == 1 and not r.damaged and r.load_recovered["source"] == "bak"
        assert len(json.loads(s.path.read_text("utf-8"))) == 1
    else:
        assert not s.path.exists() and r.damaged == str(aside[0]) and not r.save()
        assert r.start_over()
        r.add("https://x.com/restarted")
        assert len(json.loads(s.path.read_text("utf-8"))) == 1
        assert aside[0].read_bytes() == damaged


@pytest.mark.parametrize("backup", [False, True])
def test_exclusive_lock_never_becomes_damage_or_writes_any_file(og_tmp, backup):
    s = create(og_tmp)
    if not backup:
        s.backup_path.unlink()
    before = s.path.read_bytes()
    with FI.hold_open(s.path, share_read=False, share_write=False):
        r = SubscriptionStore.load(s.path)
        assert r.read_only and not r.damaged
        assert len(r) == (1 if backup else 0)
        assert not r.save() and not r.start_over() and r.restore_backup() == -1
    assert s.path.read_bytes() == before and not list(og_tmp.glob("*.bad*"))


def test_no_restart_if_the_bad_original_could_not_be_preserved(og_tmp, monkeypatch):
    s = create(og_tmp)
    s.backup_path.unlink()
    s.path.write_bytes(b"\0" * 40)
    monkeypatch.setattr(durable, "set_aside", lambda path: None)
    r = SubscriptionStore.load(s.path)
    assert r.damaged == str(s.path) and not r.start_over() and not r.save()
    assert s.path.read_bytes() == b"\0" * 40


def test_a_failed_manual_restore_does_not_claim_success_or_replace_the_current_list(og_tmp, monkeypatch):
    s = create(og_tmp)
    before = s.path.read_bytes()
    current = [sub.url for sub in s]

    def unwritable(*args, **kwargs):
        raise PermissionError("occupied while saving")

    monkeypatch.setattr(s, "_write", unwritable)
    assert s.restore_backup() == -1
    assert [sub.url for sub in s] == current
    assert s.path.read_bytes() == before and s.save_failed


def test_read_only_rejects_backend_edits_without_mutating_memory_or_disk(og_tmp):
    s = create(og_tmp)
    before = s.path.read_bytes()
    snapshots = [asdict(sub) for sub in s]
    first = s.items[0]
    s.read_only = True
    assert s.add("https://x.com/third") == (None, False)
    assert s.remove([first.key]) == 0
    s.rename(first.key, "new name")
    assert s.set_paused([first.key], False) == 0
    assert s.set_interval([first.key], 24) == 0
    assert s.set_override([first.key], False, True, 720) == 0
    assert s.record_run(first.url, 3) is None
    assert s.relink(first, "https://x.com/renamed")[1]
    assert [asdict(sub) for sub in s] == snapshots and s.path.read_bytes() == before
