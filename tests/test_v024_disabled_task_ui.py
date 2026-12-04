"""The task menu returns a disabled task to real input without changing the task."""
import copy

import pytest
from PySide6.QtWidgets import QMenu

from cozone.core import platforms, scheduler
from cozone.core.task_results import ResultOwnerRef
from cozone.gui import mw_tasks
from tests import qt_helpers
from tests.test_v020_queue_ui import pump, seed, window as _window

window = _window
ACTION = "将链接放回输入框重新识别"


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def disabled_state(window, monkeypatch):
    state = seed(window, "disabled-platform-task", scheduler.FAILED)
    state.spec.platform = "twitch"
    state.spec.url = "https://www.twitch.tv/videos/123456789"
    state.spec.kind = "single"
    state.message = "当前版本未启用 Twitch"
    monkeypatch.setattr(platforms, "disabled_platform_label", lambda key: "Twitch" if key == "twitch" else "")
    return state


@pytest.mark.parametrize("window", [False], indirect=True)
def test_real_context_action_returns_url_for_local_preview_and_keeps_original_task(window, monkeypatch):
    state = disabled_state(window, monkeypatch)
    original = copy.deepcopy(state.spec.to_dict())
    calls = []
    monkeypatch.setattr(window, "_selected", lambda: [state])
    monkeypatch.setattr(window.sched, "add", lambda *args, **kwargs: pytest.fail("recheck created a download"))
    monkeypatch.setattr(window._input_controller_obj(), "begin_start",
                        lambda *args: pytest.fail("recheck started input"))

    def choose(menu, *_args):
        found = [action for action in menu.actions() if action.text() == ACTION]
        assert len(found) == 1 and found[0].isEnabled()
        calls.append(found[0].text())
        found[0].trigger()

    class ChoosingMenu(QMenu):
        def exec(self, *args):
            return choose(self, *args)

    monkeypatch.setattr(mw_tasks, "QMenu", ChoosingMenu)
    window._context_menu(window.table.rect().center())
    assert calls == [ACTION]
    assert window.input.toPlainText().strip() == state.spec.url
    assert state.spec.to_dict() == original and state.status == scheduler.FAILED
    assert window.sched.tasks[state.id] is state
    assert pump()
    # Repeated explicit recheck does not duplicate the input or schedule a task.
    window._context_menu(window.table.rect().center())
    assert window.input.toPlainText().count(state.spec.url) == 1


@pytest.mark.parametrize("change", ["replaced", "url-changed", "re-enabled"])
@pytest.mark.parametrize("window", [False], indirect=True)
def test_old_menu_owner_cannot_return_a_replaced_or_changed_task(window, monkeypatch, change):
    state = disabled_state(window, monkeypatch)
    owner = ResultOwnerRef.capture(state)
    window.input.setPlainText("existing draft")
    if change == "replaced":
        window.sched.tasks[state.id] = copy.deepcopy(state)
    elif change == "url-changed":
        state.spec.url = "https://www.twitch.tv/videos/987654321"
    else:
        monkeypatch.setattr(platforms, "disabled_platform_label", lambda key: "")
    window._recheck_disabled_task(owner)
    assert window.input.toPlainText() == "existing draft"
