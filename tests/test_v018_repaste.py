"""Target identity, completed-row reuse, pacing hints and actual typing debounce."""
import time

import pytest
from PySide6.QtTest import QTest

from cozone.core import router
from cozone.core.models import TaskSpec
from cozone.core.task_state import DONE, PRIORITY_AUTO, QUEUED
from tests.test_v017_input import app as app, win as win, boxes as boxes, qt_helpers_wait


@pytest.fixture(autouse=True)
def no_short_network(monkeypatch):
    monkeypatch.setattr(router, "resolve_short", lambda *a, **k: "")


def test_resolved_short_uses_the_targets_platform_cookie_and_proxy(win, monkeypatch):
    source, target = "https://t.cn/a", "https://www.instagram.com/p/AbCdEfGhI/"
    win._short_cache_dict()[source] = target
    monkeypatch.setattr(win.s, "cookie_spec", lambda p: {"synthetic_platform": p})
    monkeypatch.setattr(win.s, "proxy_for", lambda p: f"http://{p}.invalid:8080")
    win.input.setPlainText(source)
    win._preview_links()
    assert win._preview_full == "识别到：微博短链接 → Instagram·单个"
    win._add_tasks()
    task = next(iter(win.sched.tasks.values()))
    assert (task.spec.url, task.spec.platform, task.spec.kind) == (target, "instagram", "single")
    assert task.spec.cookies == {"synthetic_platform": "instagram"}
    assert task.spec.proxy == "http://instagram.invalid:8080"


def test_unknown_short_target_is_kept_with_its_reason(win, boxes, monkeypatch):
    source = "https://t.cn/unknown"
    win._short_cache_dict()[source] = "https://unknown-g1.example/a"
    from cozone.core import sites
    monkeypatch.setattr(sites, 'match', lambda url: sites.SiteMatch(url, 'unsupported', reason='目标网站无法识别'))
    win.input.setPlainText(source)
    win._add_tasks()
    assert qt_helpers_wait(lambda: not win._input_controller_obj().busy)
    assert not win.sched.tasks and win.input.toPlainText() == source
    receipt = win._input_controller_obj().receipt
    assert not boxes and len(receipt.items) == 1
    assert receipt.items[0].url == source and receipt.items[0].status == 'refused'
    assert receipt.items[0].reason == '目标网站无法识别'


def test_repasted_completed_row_gets_this_runs_options_and_manual_priority(win):
    url = "https://x.com/alice"
    task = win.sched.add(TaskSpec(url, "x", "profile", win.s.out_dir), priority=PRIORITY_AUTO)
    task.status, task.ended = DONE, time.time()
    win.input.setPlainText(url)
    win.max_items.setValue(7)
    win._preview_links()
    assert "以前下过" in win._preview_full
    win._add_tasks()
    assert len(win.sched.tasks) == 1 and win.sched.tasks[task.id] is task
    assert (task.status, task.priority, task.spec.options.max_items) == (QUEUED, 0, 7)


def test_typing_preview_is_delayed_and_coalesced(win, monkeypatch):
    calls = []
    monkeypatch.setattr(win, "_preview_links", lambda: calls.append(win.input.toPlainText()))
    win.input.setPlainText("https://x.com/a")
    win.input.setPlainText("https://x.com/b")
    assert calls == []
    QTest.qWait(220)
    assert calls == ["https://x.com/b"]


@pytest.mark.parametrize("mode,shown", [("on", True), ("off", False), ("after_block", False)])
def test_pacing_preview_follows_the_actual_mode(win, mode, shown):
    win.s.ig_pacing["mode"] = mode
    win.input.setPlainText("\n".join(f"https://www.instagram.com/a{i}/" for i in range(30)))
    win._preview_links()
    assert ("至少多用约 15–44 分钟" in win._preview_full) is shown
