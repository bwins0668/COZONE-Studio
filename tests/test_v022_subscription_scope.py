"""Real members/workers/Windows file locks at subscription update and completion boundaries."""
import threading
import time

import pytest
from PySide6.QtWidgets import QLabel

from cozone.core import scheduler as S, sites
from cozone.core.subscriptions import SubscriptionStore
from tests.test_subscriptions import _finish
from tests.test_v020_queue_ui import app, pump, window as _window  # noqa: F401
from tests.tools.fault_inject import hold_open

window = _window


@pytest.fixture
def cold(window, monkeypatch):
    url = 'https://example.test/ScopeUser?Token=Case'
    match = sites.SiteMatch(url, 'ok', 'example.test', kind='profile', extractor='gdl:example:user')
    monkeypatch.setitem(sites._CACHE, url, match)
    sub, added = window.subs.add(url)
    assert added
    sub.name = '原订阅'
    assert window.subs.save()
    monkeypatch.delitem(sites._CACHE, url)
    entered, proceed, returned = threading.Event(), threading.Event(), threading.Event()

    def judge(link):
        assert link == url
        entered.set()
        assert proceed.wait(5), 'owned fake matcher was not released'
        sites._CACHE[link] = match
        returned.set()
        return match

    monkeypatch.setattr(sites, 'match', judge)
    window.cb_img.setChecked(True)
    window.cb_vid.setChecked(False)
    try:
        yield window, sub, match, entered, proceed, returned
    finally:
        proceed.set()
        assert pump(lambda: not getattr(window, '_site_sub_pending', ())), 'owned matcher callback not drained'
        sites._CACHE.pop(url, None)


def start_cold(cold):
    window, sub, _match, entered, _proceed, _returned = cold
    window.update_subscriptions([sub])
    assert pump(entered.is_set)
    assert not window.sched.tasks


def finish_cold(cold):
    window, _sub, _match, _entered, proceed, returned = cold
    proceed.set()
    assert pump(lambda: returned.is_set() and not getattr(window, '_site_sub_pending', ()))


def test_live_original_cold_member_still_queues_once_on_the_real_worker_callback(cold):
    start_cold(cold)
    finish_cold(cold)
    window, sub, *_rest = cold
    assert len(window.sched.tasks) == 1
    task = next(iter(window.sched.tasks.values()))
    assert task.spec.url == sub.url and task.spec.platform == 'sites'


@pytest.mark.parametrize('readd', [False, True])
def test_removed_or_same_url_readded_member_is_not_adopted_by_an_old_cold_callback(cold, readd):
    start_cold(cold)
    window, sub, match, *_rest = cold
    assert window.subs.remove([sub.key]) == 1
    if readd:
        # A fresh user check has cached the URL; the original owned matcher remains blocked.
        sites._CACHE[sub.url] = match
        replacement, added = window.subs.add(sub.url)
        assert added and replacement is not sub
        replacement.images, replacement.videos = False, True
        assert window.subs.save()
    finish_cold(cold)
    assert not window.sched.tasks, 'old update intent created a task after its original member was removed'


def test_submitted_download_content_survives_unrelated_main_checkbox_changes_while_route_warms(cold):
    start_cold(cold)
    window, *_rest = cold
    window.cb_img.setChecked(False)
    window.cb_vid.setChecked(True)
    finish_cold(cold)
    assert len(window.sched.tasks) == 1
    options = next(iter(window.sched.tasks.values())).spec.options
    assert (options.images, options.videos) == (True, False), 'late callback reread a different download intention'


@pytest.mark.parametrize('entry', ['dialog', 'manual', 'tray', 'timer'])
def test_actual_locked_readonly_store_cannot_create_updates_or_advance_check_times(window, monkeypatch, entry):
    sub, added = window.subs.add('https://x.com/ReadonlyScope')
    assert added
    assert window.subs._write_backup()
    path = window.subs.path
    before = path.read_bytes()
    expiry_calls, cookie_calls, tray = [], [], []
    monkeypatch.setattr(window, '_login_expiry_items', lambda rows: (expiry_calls.append(tuple(rows)) or [], False))
    monkeypatch.setattr(window.s, 'cookie_spec', lambda platform: cookie_calls.append(platform))
    monkeypatch.setattr(window, '_tray_message', lambda *args, **kwargs: tray.append(args))
    window.s.sub_auto_hours, window.s.sub_last_auto_run = 1, 0.0
    with hold_open(path, share_read=False, share_write=False):
        readonly = SubscriptionStore.load(path)
        assert readonly.read_only and len(readonly.items) == 1
        window.subs = readonly
        member = readonly.items[0]
        previous = member.last_check, window.s.sub_last_auto_run
        if entry == 'dialog':
            window._open_subscriptions()._update([member])
        elif entry == 'manual':
            window.update_subscriptions([member])
        elif entry == 'tray':
            window._update_all_from_tray()
        else:
            window._auto_update_tick(now=time.time())
        tasks = tuple(window.sched.tasks)
        after_times = member.last_check, window.s.sub_last_auto_run
    assert not tasks, f'{entry} admitted updates from a truly read-only subscription list'
    assert after_times == previous, f'{entry} advanced check time without a writable subscription list'
    assert not expiry_calls and not cookie_calls
    assert path.read_bytes() == before


def test_actual_result_write_failure_is_visible_and_retry_does_not_record_the_run_twice(window):
    url = 'https://x.com/WriteFailureScope'
    sub, added = window.subs.add(url)
    assert added
    sub.name = '固定名称'
    assert window.subs.save()
    dialog = window._open_subscriptions()
    assert window.update_subscriptions([sub]) == (1, 0)
    task = next(iter(window.sched.tasks.values()))
    before = window.subs.path.read_bytes()
    with hold_open(window.subs.path):
        _finish(window, task, S.FAILED, kind='transient', message='owned write-failure fixture')
        assert sub.fail_streak == 1 and window.subs.save_failed
        assert window.subs.path.read_bytes() == before
        loaded = SubscriptionStore.load(window.subs.path).find(url)
        assert loaded.last_run == 0 and loaded.fail_streak == 0
        text = '\n'.join(label.text() for label in dialog.findChildren(QLabel) if label.isVisible())
        assert '未保存' in text, 'UI showed the in-memory result without disclosing the failed write'
        ended = sub.last_run
        _finish(window, task, S.FAILED, kind='transient', message='owned write-failure fixture')
        assert sub.fail_streak == 1 and sub.last_run == ended
    assert dialog.btn_retry_save.isEnabled()
    dialog.btn_retry_save.click()
    assert pump(lambda: not window.subs.save_failed)
    restored = SubscriptionStore.load(window.subs.path).find(url)
    assert (restored.fail_streak, restored.last_run) == (1, ended)
    assert len(window.sched.tasks) == 1
