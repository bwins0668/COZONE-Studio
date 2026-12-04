"""Login-manager checks cannot bypass account holds, pauses or Instagram's no-probe policy."""
from types import SimpleNamespace

import pytest

from cozone.core import cookies as C, login_guard as G
from cozone.core.settings import Settings
from tests import qt_helpers


@pytest.fixture
def qapp(request):
    return qt_helpers.qapp(request)


def test_instagram_optional_profile_never_starts_online_listing(fresh_appdata, monkeypatch):
    calls = []
    monkeypatch.setattr(C, "_probe_list", lambda *args: calls.append(args))
    result = C.check_login("instagram", Settings(), "https://www.instagram.com/og_fake/", record=False)
    assert calls == [] and result.state == "local" and "不试列" in result.detail


@pytest.mark.parametrize("blocked", ["hold", "paused"])
def test_core_check_never_calls_online_checker_while_platform_blocked(fresh_appdata, monkeypatch, blocked):
    calls = []
    settings = Settings()
    if blocked == "paused":
        settings.paused_platforms = ["bilibili"]
    monkeypatch.setattr(G, "held", lambda platform: {"reason": "challenge"} if blocked == "hold" else None)
    monkeypatch.setitem(C._CHECKERS, "bilibili", lambda *args: calls.append(args))
    monkeypatch.setattr(C, "_probe_list", lambda *args: calls.append(args))
    result = C.check_login("bilibili", settings, "https://space.bilibili.com/1", record=False)
    assert not calls and result.state == "local"


def test_dialog_cooldown_refuses_starting_background_login_check(qapp, fresh_appdata, monkeypatch):
    from PySide6.QtWidgets import QWidget

    from cozone.gui import login_dialog as L

    monkeypatch.setattr(L, "webengine_available", lambda: False)
    monkeypatch.setattr(C, "check_login", lambda *a, **k: pytest.fail("cooling platform checked online"))
    parent = QWidget()
    parent.sched = SimpleNamespace(export_waits=lambda: {"cooldown_until": {"bilibili": 200}}, clock=lambda: 100,
                                   held_platforms=lambda: {})
    settings = Settings()
    settings.my_platforms = ["bilibili"]
    dialog = L.LoginManager(parent, settings)
    try:
        dialog._check("bilibili")
        assert not dialog._workers and "冷却" in dialog.check_status.text()
    finally:
        dialog.close()
        parent.close()
