"""Upgrade invariants for the legacy data directory and its replacement."""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from cozone.core import data_migration as migration
from cozone.core import settings
from cozone.core.legacy_names import LEGACY_APP_NAME


def snapshot(root: Path):
    return {path.relative_to(root).as_posix(): sha256(path.read_bytes()).hexdigest()
            for path in root.rglob("*") if path.is_file()}


@pytest.fixture
def profile(tmp_path, monkeypatch):
    for key, directory in (("APPDATA", "Roaming"), ("LOCALAPPDATA", "Local"), ("USERPROFILE", "Home")):
        path = tmp_path / directory
        path.mkdir()
        monkeypatch.setenv(key, str(path))
        if key == "USERPROFILE":
            monkeypatch.setenv("HOME", str(path))
    old = tmp_path / "Roaming" / LEGACY_APP_NAME
    new = tmp_path / "Roaming" / "COZONE"
    return old, new


def test_copy_settings_files_and_paths_preserves_original(profile):
    old, new = profile
    old.mkdir()
    path = str(old / "data.json")
    (old / "settings.json").write_text('{"out_dir": "", "bt_dir": "", "max_tasks": 9}', encoding="utf-8")
    (old / "data.json").write_text(json.dumps({"paths": [path, str(old) + "2/a"]}), encoding="utf-8")
    (old / "cookie.txt").write_bytes(b"synthetic")
    for name in migration.EXCLUDED_DIRECTORIES:
        (old / name).mkdir()
        (old / name / "regenerable").write_bytes(b"discard")
    proxy_old, proxy_new = migration._proxy_paths()
    proxy_old.parent.mkdir(parents=True)
    proxy_old.write_bytes(b"synthetic encrypted envelope")
    proxy_before = snapshot(proxy_old.parent)
    with closing(sqlite3.connect(old / "library.db")) as db, db:
        db.execute("CREATE TABLE item (id INTEGER PRIMARY KEY, path TEXT NOT NULL)")
        db.execute("INSERT INTO item VALUES (?, ?)", (1, path))
    before = snapshot(old)

    result = migration.migrate_profile()
    assert result.ready and result.copied == 5
    assert settings.app_dir() == new
    assert snapshot(old) == before
    assert snapshot(proxy_old.parent) == proxy_before
    assert proxy_new.read_bytes() == proxy_old.read_bytes()
    assert (new / "cookie.txt").read_bytes() == b"synthetic"
    assert not any((new / name).exists() for name in migration.EXCLUDED_DIRECTORIES)
    assert json.loads((new / "data.json").read_text(encoding="utf-8")) == {
        "paths": [str(new / "data.json"), str(old) + "2/a"],
    }
    with closing(sqlite3.connect(new / "library.db")) as db:
        assert db.execute("SELECT path FROM item").fetchone() == (str(new / "data.json"),)
    loaded = json.loads((new / "settings.json").read_text(encoding="utf-8"))
    assert loaded["max_tasks"] == 9
    assert Path(loaded["out_dir"]) == Path.home() / "Downloads" / LEGACY_APP_NAME
    assert Path(loaded["bt_dir"]) == Path(loaded["out_dir"]) / "bt"
    marker = json.loads((new / migration.MARKER).read_text(encoding="utf-8"))
    assert marker["source"] == str(old)
    assert set(marker["rewritten"]) == {"data.json", "library.db", "settings.json"}
    assert marker["unresolved"] == []


def test_copy_includes_committed_data_in_live_wal_without_touching_legacy(profile):
    old, new = profile
    old.mkdir()
    with closing(sqlite3.connect(old / "live.sqlite3")) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE entries (value TEXT)")
        writer.execute("INSERT INTO entries VALUES ('committed')")
        writer.commit()
        writer.execute("INSERT INTO entries VALUES ('uncommitted')")
        assert (old / "live.sqlite3-wal").stat().st_size > 0
        def live_snapshot():
            # Windows byte-locks the shared-memory index while a writer is
            # active. Compare readable source bytes and the index metadata.
            shm = old / "live.sqlite3-shm"
            info = shm.stat()
            return ({path.name: sha256(path.read_bytes()).hexdigest()
                     for path in old.iterdir() if path != shm}, (info.st_size, info.st_mtime_ns))

        before = live_snapshot()

        assert migration.migrate_profile().ready
        assert live_snapshot() == before
        with closing(sqlite3.connect(new / "live.sqlite3")) as copy:
            assert copy.execute("SELECT value FROM entries").fetchall() == [("committed",)]
            assert copy.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_failure_retains_owned_partial_and_retry_drops_only_that_partial(profile, monkeypatch):
    old, new = profile
    old.mkdir()
    (old / "01").write_text("one", encoding="utf-8")
    (old / "02").write_text("two", encoding="utf-8")
    unowned = new.parent / "COZONE.partial-1"
    unowned.mkdir()
    (unowned / "keep").write_text("unowned", encoding="utf-8")
    before = snapshot(old)
    copy = migration._copy_file

    def fail_second(source, target):
        if source.name == "02":
            raise OSError("simulated failure")
        copy(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(migration, "_copy_file", fail_second)
        assert migration.migrate_profile() == migration.MigrationResult(False, reason="copy")
    partial = new.with_name(f"COZONE.partial-{os.getpid()}")
    assert (partial / migration.PARTIAL_MARKER).is_file()
    assert (partial / "01").read_text(encoding="utf-8") == "one"
    assert not new.exists()
    assert snapshot(old) == before
    assert migration.migrate_profile().ready
    assert snapshot(old) == before
    assert not partial.exists()
    assert (unowned / "keep").read_text(encoding="utf-8") == "unowned"


def test_publish_failure_never_activates_partial(profile, monkeypatch):
    old, new = profile
    old.mkdir()
    (old / "keep").write_bytes(b"unchanged")
    before = snapshot(old)
    real_replace = os.replace

    def fail_publish(source, target):
        if target == new:
            raise PermissionError("simulated publish failure")
        return real_replace(source, target)

    monkeypatch.setattr(migration.os, "replace", fail_publish)
    assert not migration.migrate_profile().ready
    assert not new.exists()
    assert snapshot(old) == before
    assert (new.with_name(f"COZONE.partial-{os.getpid()}") / migration.MARKER).is_file()


def test_insufficient_disk_space_keeps_old_data_and_creates_no_target(profile, monkeypatch):
    old, new = profile
    old.mkdir()
    (old / "keep").write_bytes(b"unchanged")
    before = snapshot(old)
    usage = migration.shutil.disk_usage(new.parent)
    monkeypatch.setattr(migration.shutil, "disk_usage", lambda _: usage._replace(free=1))
    assert migration.migrate_profile() == migration.MigrationResult(False, reason="space")
    assert not new.exists()
    assert snapshot(old) == before


def test_clean_start_and_repeated_start_keep_new_profile(profile):
    old, new = profile
    assert migration.migrate_profile().ready
    assert (new / migration.MARKER).is_file()
    (new / "keep").write_bytes(b"new")
    old.mkdir()
    (old / "keep").write_bytes(b"old")
    before = snapshot(new)
    assert migration.migrate_profile().ready
    assert snapshot(new) == before
    assert (old / "keep").read_bytes() == b"old"


def test_unmarked_destination_is_not_overwritten(profile):
    old, new = profile
    old.mkdir()
    new.mkdir()
    (old / "keep").write_bytes(b"old")
    (new / "keep").write_bytes(b"new")
    assert migration.migrate_profile() == migration.MigrationResult(False, reason="occupied")
    assert (new / "keep").read_bytes() == b"new"
    assert (old / "keep").read_bytes() == b"old"


@pytest.mark.parametrize("command", ["--version", "--selfcheck", "--quit", "--native-probe"])
def test_child_commands_do_not_migrate_real_profile(profile, command):
    old, new = profile
    old.mkdir()
    (old / "keep").write_bytes(b"old")
    before = snapshot(old)
    process = subprocess.run([sys.executable, "-m", "cozone", command], env=os.environ.copy(),
                             capture_output=True, timeout=25)
    assert process.returncode in (0, 1)
    assert not (new / migration.MARKER).exists()
    assert snapshot(old) == before
