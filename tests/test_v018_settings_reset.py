"""Reset defaults cannot silently become trusted settings after automatic save/restart."""
import json

import pytest

from cozone.core import durable
from cozone.core.settings import Settings, app_dir


def broken_settings():
    path = app_dir() / "settings.json"
    path.write_bytes(b"\0" * 40)
    return path


def test_reset_requires_confirmation_across_restarts_and_automatic_saves(fresh_appdata):
    path = broken_settings()
    first = Settings.load()
    assert first.defaults_only()
    first.save()
    assert json.loads(path.read_text("utf-8"))["settings_reset_pending"] is True
    second = Settings.load()
    assert second.defaults_only() and second.load_recovered["source"] == "none"
    second.save()
    assert Settings.load().defaults_only()
    second.confirm_reset()
    assert not second.defaults_only() and not Settings.load().defaults_only()
    assert "settings_reset_pending" not in json.loads(path.read_text("utf-8"))
    assert list(path.parent.glob("settings.json.bad*")), "the damaged original remains preserved"


def test_failed_user_save_does_not_acknowledge_reset(fresh_appdata, monkeypatch):
    path = broken_settings()
    settings = Settings.load()
    settings.save()
    original = path.read_bytes()

    def full(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(durable, "atomic_write_text", full)
    with pytest.raises(OSError, match="disk full"):
        settings.confirm_reset()
    assert settings.defaults_only() and path.read_bytes() == original


def test_backup_writeback_preserves_unconfirmed_reset(fresh_appdata):
    path = broken_settings()
    settings = Settings.load()
    settings.save()
    settings.save()
    path.write_bytes(b"\0" * 16)
    restored = Settings.load()
    assert restored.defaults_only()
    assert json.loads(path.read_text("utf-8"))["settings_reset_pending"] is True


def test_normal_settings_format_has_no_reset_marker(fresh_appdata):
    settings = Settings()
    settings.save()
    data = json.loads((app_dir() / "settings.json").read_text("utf-8"))
    assert "settings_reset_pending" not in data and not Settings.load().defaults_only()
