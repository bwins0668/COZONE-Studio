"""Shared local model and actual explicit-input admission, with deterministic late-result controls."""
import threading
import time

import pytest
from PySide6.QtTest import QTest

from cozone.core import router, sites
from cozone.core.input_analysis import (AdmissionReceipt, InputSnapshot, QueueEntry, SourceRef,
                                         analyse_input, candidates_from_text)
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.task_state import DONE
from cozone.gui.input_controller import InputController, PreparationJob
from test_v019_input_old_review import app, win  # noqa: F401

SHORT = 'https://t.cn/input_fixture'
TARGET = 'https://www.instagram.com/target_fixture/'
OTHER = 'https://x.com/other_fixture/status/123456789'


@pytest.fixture
def bt_open(monkeypatch):
    """v0.44: the magnet/BT-input contracts of this file predate the retirement and admit BT again;
    the offline suite's default override closes the gate, so these tests opt back in (in-process only)."""
    from cozone.core import bt_policy
    from tests.native_deps import simulate_libtorrent_available

    simulate_libtorrent_available(monkeypatch)
    bt_policy.override_bt_enabled(True)
    yield
    bt_policy.override_bt_enabled(None)


def pump(qapp, predicate, seconds=3):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(.005)
    return bool(predicate())


def test_shared_model_keeps_source_page_identity_refusal_duplicates_and_queue_separate():
    text = ('分享 https://x.com/alice/likes\nhttps://x.com/alice\nhttps://x.com/alice\n'
            'https://www.youtube.com/@alice/videos\nhttps://www.youtube.com/@alice/shorts')
    candidates = candidates_from_text(text, 7)
    rows = analyse_input(candidates, revision=7).rows
    assert [r.decision for r in rows] == ['refused', 'ready', 'duplicate_input', 'ready', 'queued_other_page']
    assert rows[0].candidate.runtime_key == rows[1].candidate.runtime_key
    assert rows[0].candidate.editor_key != rows[1].candidate.editor_key
    assert rows[0].candidate.source.physical_lines == (1, 1)
    a, b = rows[0].candidate.source.text_range
    assert text[a:b] == rows[0].candidate.raw_url
    assert SourceRef.from_dict(rows[0].candidate.source.to_dict()) == rows[0].candidate.source
    queued = QueueEntry(rows[3].candidate.runtime_key, rows[3].candidate.editor_key, 'existing', TARGET, 'queued')
    fresh = analyse_input(candidates, [queued])
    assert fresh.rows[3].decision == 'queued_same' and fresh.rows[4].decision == 'queued_other_page'


def test_model_unknown_site_is_pending_until_an_explicit_usable_verdict():
    url = 'https://fixture.example/post/1'
    candidates = candidates_from_text(url, 1)
    assert analyse_input(candidates).rows[0].decision == 'needs_judgement'
    assert analyse_input(candidates, site_verdicts={url: sites.SiteMatch(url, 'undecided')}).rows[0].decision == 'needs_judgement'
    row = analyse_input(candidates, site_verdicts={url: sites.SiteMatch(url, 'ok')}).rows[0]
    assert row.decision == 'ready' and row.candidate.platform == 'sites'


def test_passive_short_preview_never_resolves_or_reads_cookies_even_after_timer_delay(win, monkeypatch):  # noqa: F811
    def forbidden(*args, **kwargs):
        pytest.fail('passive preview must not request/resolve or read Cookie specs')
    monkeypatch.setattr(router, 'resolve_short', forbidden)
    monkeypatch.setattr(win.s, 'cookie_spec', forbidden)
    win.input.setPlainText(SHORT)
    win._preview_links()
    QTest.qWait(800)
    assert '目标尚未解析' in win._preview_full
    assert not win.sched.tasks and not win._input_controller_obj().busy


@pytest.mark.parametrize('purpose', ['resolve_only', 'start'])
def test_explicit_resolution_uses_correct_target_platform_without_source_cookie(win, app, monkeypatch, purpose):  # noqa: F811
    calls, cookies, saved = [], [], []
    def resolve(url, proxy=None, **kwargs):
        calls.append((url, kwargs['stop'](), kwargs['deadline']))
        return TARGET
    monkeypatch.setattr(router, 'resolve_short', resolve)
    monkeypatch.setattr(win.s, 'cookie_spec', lambda platform: cookies.append(platform) or None)
    monkeypatch.setattr(win, '_save_input_choices', lambda: saved.append(True))
    win.input.setPlainText(SHORT)
    win._preview_links()
    controller = win._input_controller_obj()
    assert not calls and not cookies
    if purpose == 'resolve_only':
        win._resolve_input_rows((controller.analysis.rows[0].candidate.id,))
    else:
        win._add_tasks()
    assert pump(app, lambda: len(calls) == 1 and not controller.busy)
    assert calls[0][0] == SHORT and not calls[0][1]
    if purpose == 'resolve_only':
        assert not cookies and not saved and not win.sched.tasks and win.input.toPlainText() == SHORT
        assert win._preview_full == '识别到：微博短链接 → Instagram·主页'
    else:
        assert cookies == ['instagram'] and saved == [True]
        task = next(iter(win.sched.tasks.values()))
        assert task.spec.platform == 'instagram' and task.spec.url == TARGET
        assert task._input_intent_id == controller.receipt.intent_id
        assert controller.receipt.items[0].status == 'added' and not win.input.toPlainText()


@pytest.mark.parametrize('change', ['edit', 'aba', 'options', 'options_aba', 'settings', 'cancel', 'close'])
def test_late_resolution_never_admits_or_clears_changed_input_or_saves_choices(win, app, monkeypatch, change):  # noqa: F811
    started, release, saved, cookies = threading.Event(), threading.Event(), [], []
    def resolve(*args, **kwargs):
        started.set()
        release.wait(3)
        return TARGET
    monkeypatch.setattr(router, 'resolve_short', resolve)
    monkeypatch.setattr(win, '_save_input_choices', lambda: saved.append(True))
    monkeypatch.setattr(win.s, 'cookie_spec', lambda p: cookies.append(p))
    win.input.setPlainText(SHORT)
    win._add_tasks()
    controller = win._input_controller_obj()
    try:
        assert pump(app, started.is_set)
        if change in ('edit', 'aba'):
            win.input.setPlainText(OTHER)
            if change == 'aba':
                win.input.setPlainText(SHORT)
        elif change == 'options':
            win.max_items.setValue(9)
        elif change == 'options_aba':
            previous = win.max_items.value()
            win.max_items.setValue(previous + 1)
            win.max_items.setValue(previous)
        elif change == 'settings':
            win.s.proxy_custom['instagram'] = 'http://127.0.0.1:9'
        elif change == 'cancel':
            assert win._cancel_input_pending()
        else:
            controller.close()
        before = win.input.toPlainText()
        release.set()
        assert pump(app, lambda: not controller.busy)
        QTest.qWait(80)
        assert not win.sched.tasks and not saved and not cookies
        assert win.input.toPlainText() == before
    finally:
        release.set()


def test_mixed_input_admission_retains_exact_problem_text_and_receipt_locations(win):  # noqa: F811
    rejected = 'https://x.com/fixture/likes'
    win.input.setPlainText(rejected + '\n' + TARGET + '\n' + TARGET)
    win._add_tasks()
    receipt = win._input_controller_obj().receipt
    assert len(receipt.task_ids) == 1
    assert [item.status for item in receipt.items] == ['refused', 'added', 'duplicate_input']
    assert win.input.toPlainText().strip() == rejected
    assert receipt.items[0].source.physical_lines == (1, 1)
    assert len(win.sched.tasks) == 1


def test_same_done_row_requeue_replaces_intent_stamp_and_receipt_update_cannot_expand_scope(win):  # noqa: F811
    task = win.sched.add(TaskSpec(TARGET, 'instagram', 'profile', win.s.out_dir))
    task.status, task.ended = DONE, time.time()
    task._input_intent_id = 'older-intent'
    win.input.setPlainText(TARGET)
    win._add_tasks()
    controller = win._input_controller_obj()
    receipt = controller.receipt
    assert receipt.items[0].status == 'requeued' and receipt.task_ids == (task.id,)
    assert task._input_intent_id == receipt.intent_id != 'older-intent'
    assert not controller.replace_receipt(AdmissionReceipt('older-intent', task_ids=(task.id,)))
    assert not controller.replace_receipt(AdmissionReceipt(receipt.intent_id, task_ids=(task.id, 'other')))
    assert controller.replace_receipt(AdmissionReceipt(receipt.intent_id))


def test_cancel_restart_has_bounded_actual_resolver_calls_and_old_results_do_not_end_new_busy(app):  # noqa: F811
    gate, entered = threading.Event(), []
    snapshot = [InputSnapshot(1, 'one', SHORT, 'opts', 'settings')]
    admitted = []
    def analyse(snap, targets, errors, verdicts):
        return analyse_input(candidates_from_text(snap.text, snap.revision, resolved_targets=targets),
                             revision=snap.revision, source_token=snap.source_token)
    def jobs(*args):
        return (PreparationJob('one', SHORT, 'short'),)
    def resolve(*args, **kwargs):
        entered.append(True)
        gate.wait(3)
        return TARGET
    controller = InputController(lambda: snapshot[0], analyse, jobs,
                                 lambda intent, model: admitted.append(intent.id), resolver=resolve,
                                 judge=lambda u: None)
    try:
        controller.begin_start()
        assert pump(app, lambda: len(entered) == 1)
        controller.cancel_pending()
        controller.begin_start()
        assert pump(app, lambda: len(entered) == 2)
        controller.cancel_pending()
        last = controller.begin_start()
        QTest.qWait(80)
        assert len(entered) == 2 and controller.busy and not admitted
        gate.set()
        assert pump(app, lambda: admitted == [last])
        assert len(entered) == 3 and not controller.busy
    finally:
        gate.set()
        controller.close()


def test_explicit_short_to_site_is_judged_before_the_single_admission(win, app, monkeypatch):  # noqa: F811
    target, calls = 'https://fixture.example/post/19', []
    monkeypatch.setattr(router, 'resolve_short', lambda *a, **kw: target)
    monkeypatch.setattr(sites, 'match', lambda url: calls.append(url) or sites.SiteMatch(url, 'ok'))
    win.input.setPlainText(SHORT)
    win._add_tasks()
    controller = win._input_controller_obj()
    assert pump(app, lambda: not controller.busy)
    assert calls == [target]
    assert len(win.sched.tasks) == 1
    task = next(iter(win.sched.tasks.values()))
    assert task.spec.url == target and task.spec.platform == 'sites'
    assert controller.receipt.items[0].status == 'added'


def test_failed_offline_site_judgement_retries_as_site_without_short_transport(win, app, monkeypatch):  # noqa: F811
    url, calls = 'https://judge_fixture.example/post/19', []
    def judge(target):
        calls.append(target)
        raise RuntimeError('synthetic offline matcher failure')
    monkeypatch.setattr(sites, 'match', judge)
    monkeypatch.setattr(router, 'resolve_short', lambda *a, **kw: pytest.fail('site retry used short transport'))
    win.input.setPlainText(url)
    win._add_tasks()
    controller = win._input_controller_obj()
    assert pump(app, lambda: not controller.busy)
    assert controller.analysis.rows[0].decision == 'needs_judgement'
    assert not win.sched.tasks and win.input.toPlainText() == url
    monkeypatch.setattr(sites, 'match', lambda target: sites.SiteMatch(target, 'ok'))
    win._add_tasks()
    assert pump(app, lambda: len(win.sched.tasks) == 1)


def test_deadline_preserves_input_and_releases_gui_without_admitting_late_result(win, app, monkeypatch):  # noqa: F811
    from cozone.gui import input_controller as IC
    started, gate = threading.Event(), threading.Event()
    def resolve(*args, **kwargs):
        started.set()
        gate.wait(3)
        return TARGET
    monkeypatch.setattr(IC, 'PREPARATION_SECONDS', .08)
    monkeypatch.setattr(router, 'resolve_short', resolve)
    win.input.setPlainText(SHORT)
    win._add_tasks()
    controller = win._input_controller_obj()
    try:
        assert pump(app, started.is_set)
        assert pump(app, lambda: not controller.busy)
        assert win.input.toPlainText() == SHORT and not win.sched.tasks
        assert '超时' in controller.analysis.rows[0].reason
        gate.set()
        QTest.qWait(80)
        assert not win.sched.tasks and win.input.toPlainText() == SHORT
    finally:
        gate.set()


def test_worker_start_failure_returns_slot_and_keeps_input(win, app, monkeypatch):  # noqa: F811
    from cozone.gui import input_controller as IC
    original = IC.FnWorker.start
    def fail_start(worker):
        raise RuntimeError('synthetic thread startup failure')
    monkeypatch.setattr(IC.FnWorker, 'start', fail_start)
    win.input.setPlainText(SHORT)
    win._add_tasks()
    controller = win._input_controller_obj()
    assert not controller.busy and not win.sched.tasks and win.input.toPlainText() == SHORT
    assert '后台准备暂不可用' in controller.analysis.rows[0].reason
    monkeypatch.setattr(IC.FnWorker, 'start', original)
    monkeypatch.setattr(router, 'resolve_short', lambda *a, **kw: TARGET)
    win._add_tasks()
    assert pump(app, lambda: len(win.sched.tasks) == 1)


def test_help_preference_does_not_cancel_an_explicit_start(win, app, monkeypatch):  # noqa: F811
    gate, entered = threading.Event(), threading.Event()
    def resolve(*args, **kwargs):
        entered.set()
        gate.wait(3)
        return TARGET
    monkeypatch.setattr(router, 'resolve_short', resolve)
    win.input.setPlainText(SHORT)
    win._add_tasks()
    try:
        assert pump(app, entered.is_set)
        win.s.onboarding_state = 'done'
        gate.set()
        assert pump(app, lambda: len(win.sched.tasks) == 1)
    finally:
        gate.set()


def test_problem_actions_use_exact_unicode_source_range_and_reject_old_row_ids(win):  # noqa: F811
    url = 'https://x.com/fixture/likes'
    win.input.setPlainText('😀分享 ' + url + '\n' + TARGET)
    controller = win._input_controller_obj()
    row = controller.refresh().rows[0]
    assert win._focus_input_row(row.candidate.id)
    assert win.input.textCursor().selectedText() == url
    assert win._remove_input_row(row.candidate.id)
    assert win.input.toPlainText() == '😀分享 \n' + TARGET
    assert not win._remove_input_row(row.candidate.id)


def test_old_bulk_receipt_cannot_replace_new_input_scope_and_file_receipt_keeps_all_sources(win):  # noqa: F811
    controller = win._input_controller_obj()
    current = AdmissionReceipt('current', task_ids=('current-task',))
    controller.receipt = current
    win._input_bulk_receipt(dict(intent_id='old', receipt_id='old-batch', state='complete', accepted=200))
    assert controller.receipt is current
    win._input_bulk_receipt(dict(intent_id='file-operation', batch_ids=['one', 'two'], receipt_id='one', state='partial', accepted=5,
                                 warnings=2, invalid_records=1,
                                 file_results=[dict(source_name='一.txt', state='complete'),
                                               dict(source_name='二.csv', state='source_changed_or_failed', reason='文件不可读')]))
    receipt = controller.receipt
    assert receipt.batch_ids == ('one', 'two') and receipt.counts['warnings'] == 2
    assert receipt.source_id == 'files' and receipt.state == 'partial'
    assert receipt.details == ('一.txt；已整理完成', '二.csv；来源改变或读取失败；文件不可读')


def test_saved_bt_root_is_not_probed_on_gui_but_default_scheduler_hook_still_checks_it(bt_open, win, monkeypatch):  # noqa: F811
    from cozone.core import torrent_meta as TM
    from cozone.gui import bt_notice
    ident, pinned = 'c' * 40, r'Z:\unavailable-pinned-root'
    TM.save_state(ident, root=pinned, files=[1])
    probes, errors = [], []
    gui_thread = threading.get_ident()
    def keeps_root(*args):
        probes.append(threading.get_ident())
        assert threading.get_ident() != gui_thread, 'input synchronously inspected a saved target root'
        return False
    monkeypatch.setattr(TM, 'keeps_root', keeps_root)
    monkeypatch.setattr(bt_notice, 'ask_notice', lambda *a: bt_notice.GO)
    win.input.setPlainText('magnet:?xt=urn:btih:' + ident)
    win._add_tasks()
    task = next(iter(win.sched.tasks.values()))
    assert task.spec.out_dir == pinned and task.spec.options.bt['files'] == [1] and not probes
    def scheduler_refresh():
        try:
            win._refresh_spec(task.spec)
        except BaseException as exc:
            errors.append(exc)
    thread = threading.Thread(target=scheduler_refresh)
    thread.start()
    thread.join(2)
    assert not thread.is_alive() and not errors and len(probes) == 1
    assert task.spec.out_dir == win.s.bt_root() and task.spec.options.bt['files'] == [1]


def test_bt_file_picker_declares_unknown_space_without_probing_destination(bt_open, win, monkeypatch):  # noqa: F811
    from cozone.gui import bt_files_dialog as BF
    observed = []
    def pick(parent, info, root, **kwargs):
        observed.append(kwargs['free_space_fn'](root))
        return None
    monkeypatch.setattr(BF, 'pick_files', pick)
    # v0.44: the revival admits magnets directly; the legacy window file-selection hook stays the retirement
    # stub (bt_pick_files was not revived): it returns None without opening the picker or probing the destination.
    assert win._pick_bt_files(object(), r'Z:\unavailable-root') is None
    assert observed == []


@pytest.mark.parametrize('limit', ['cancelled', 'expired'])
def test_short_preparation_stops_before_the_first_request(monkeypatch, limit):
    import requests
    monkeypatch.setattr(requests, 'get', lambda *a, **kw: pytest.fail('cancelled/expired intent sent a request'))
    kwargs = dict(stop=lambda: True) if limit == 'cancelled' else dict(deadline=time.monotonic() - 1)
    assert router.resolve_short(SHORT, **kwargs) == ''


def test_short_preparation_caps_remaining_timeout_closes_response_and_checks_stop_before_next_hop(monkeypatch):
    import requests
    stopped, calls = [False], []
    class Response:
        status_code = 302
        headers = {'Location': 'https://t.cn/second_input_fixture'}
        def close(self):
            stopped[0] = True
    def get(url, **kwargs):
        calls.append((url, kwargs))
        return Response()
    monkeypatch.setattr(time, 'monotonic', lambda: 100)
    monkeypatch.setattr(requests, 'get', get)
    assert router.resolve_short(SHORT, stop=lambda: stopped[0], deadline=100.25) == ''
    assert len(calls) == 1 and calls[0][0] == SHORT and stopped[0]
    assert calls[0][1]['timeout'] == .25
    assert calls[0][1]['stream'] is True and calls[0][1]['allow_redirects'] is False


def test_all_consumed_magnet_share_clears_editor_and_keeps_receipt_source(bt_open, win, monkeypatch):  # noqa: F811
    from cozone.gui import bt_notice
    magnet = 'magnet:?xt=urn:btih:' + 'c' * 40 + '&dn=show&tr=http://127.0.0.1:9/announce'
    original, notices, saved = '【资源】' + magnet + ' 自取', [], []
    monkeypatch.setattr(bt_notice, 'ask_notice', lambda *a: notices.append(True) or bt_notice.GO)
    monkeypatch.setattr(win, '_save_input_choices', lambda: saved.append(True))
    win.input.setPlainText(original)
    win._add_tasks()
    controller = win._input_controller_obj()
    receipt = controller.receipt
    # v0.44: input admission no longer opens the BT notice - it moved to the resource-search download entry
    # (mw_resource_search._resource_search_download); the magnet is admitted directly while the gate is open.
    assert len(win.sched.tasks) == 1 and notices == []
    task = next(iter(win.sched.tasks.values()))
    assert task.spec.platform == 'bt' and task.status == 'queued' and task.proc is None
    assert receipt.task_ids == (task.id,) and receipt.items[0].status == 'added'
    start, end = receipt.items[0].source.text_range
    assert original[start:end] == magnet
    assert win.input.toPlainText() == '' and saved == [True]


def test_pure_queued_magnet_duplicate_keeps_old_skip_notice_and_has_no_new_side_effects(bt_open, win, monkeypatch):  # noqa: F811
    import base64
    from cozone.gui import bt_notice
    ident = 'c' * 40
    original = 'magnet:?xt=urn:btih:' + ident
    task = win.sched.add(TaskSpec(original, 'bt', 'single', win.s.bt_root()))
    task._input_intent_id = 'previous-input'
    def forbidden(*args, **kwargs):
        pytest.fail('a queued duplicate must not ask BT notice, read Cookie or save input choices')
    monkeypatch.setattr(bt_notice, 'ask_notice', forbidden)
    monkeypatch.setattr(win.s, 'cookie_spec', forbidden)
    monkeypatch.setattr(win, '_save_input_choices', forbidden)
    repeated = 'magnet:?xt=urn:btih:' + base64.b32encode(bytes.fromhex(ident)).decode() + '&dn=again'
    win.input.setPlainText(repeated)
    win._add_tasks()
    receipt = win._input_controller_obj().receipt
    assert list(win.sched.tasks) == [task.id] and win.sched.tasks[task.id] is task
    assert task.status == 'queued' and task.proc is None and task._input_intent_id == 'previous-input'
    assert receipt.task_ids == (task.id,) and [item.status for item in receipt.items] == ['already_queued']
    assert win.input.toPlainText() == '' and win.s.bt_notice_ack == 0
    assert win.test_messages == ['跳过 1 个已在队列中的链接（同一链接同时只下载一次）']


@pytest.mark.parametrize('problem', ['refused', 'unresolved', 'needs_options', 'busy_other_page', 'component_missing'])
def test_mixed_share_keeps_exact_problem_prose_and_source_when_only_other_link_is_consumed(
        bt_open, win, app, monkeypatch, problem):  # noqa: F811
    from cozone.gui import bt_notice
    magnet = 'magnet:?xt=urn:btih:' + 'd' * 40
    bad, good = 'https://x.com/mixed_fixture/likes', OTHER
    monkeypatch.setattr(bt_notice, 'ask_notice', lambda *a: bt_notice.GO)
    if problem == 'unresolved':
        bad = SHORT
        monkeypatch.setattr(router, 'resolve_short', lambda *a, **kw: '')
    elif problem == 'needs_options':
        bad, good = OTHER, magnet
        win.cb_img.setChecked(False)
        win.cb_vid.setChecked(False)
        # (v0.27/v0.28 added the audio/document content types: 至少选择一种 now spans all four checkboxes.)
        win.cb_audio.setChecked(False)
        win.cb_documents.setChecked(False)
    elif problem == 'busy_other_page':
        win.sched.add(TaskSpec('https://www.youtube.com/@mixed_fixture/videos', 'youtube', 'profile', win.s.out_dir))
        bad = 'https://www.youtube.com/@mixed_fixture/shorts'
    elif problem == 'component_missing':
        # v0.44: admission refreshes the BT spec directly (the retired file-selection hook is no longer
        # consulted); a missing libtorrent refuses this row only with the install hint, never the whole admission.
        bad = magnet
        from cozone.core import settings as SET
        from cozone.core.bt_policy import BT_MISSING_COMPONENT_MESSAGE
        from cozone.core.errors import UnsupportedError
        def _missing(spec, s, **kwargs):
            raise UnsupportedError(BT_MISSING_COMPONENT_MESSAGE)
        monkeypatch.setattr(SET, 'refresh_bt_spec', _missing)
    original = '开头 ' + bad + '\n中段 ' + good + ' 结尾'
    win.input.setPlainText(original)
    win._add_tasks()
    controller = win._input_controller_obj()
    assert pump(app, lambda: not controller.busy)
    receipt = controller.receipt
    expected = 'refused' if problem == 'component_missing' else problem
    assert [item.status for item in receipt.items] == [expected, 'added']
    if problem == 'component_missing':
        from cozone.core.bt_policy import BT_MISSING_COMPONENT_MESSAGE
        assert receipt.items[0].reason == BT_MISSING_COMPONENT_MESSAGE
    assert win.input.toPlainText() == original.replace(good, '')
    assert receipt.items[0].url == bad and receipt.items[0].source.physical_lines == (1, 1)
    start, end = receipt.items[0].source.text_range
    assert original[start:end] == bad
    assert win._focus_input_row(controller.refresh().rows[0].candidate.id)
    assert win.input.textCursor().selectedText() == bad


def _add_other_owner_during_cookie_read(window, monkeypatch, owner_url, platform):
    winners, reads = [], []
    def cookies(requested):
        reads.append(requested)
        assert requested == platform and not winners
        winner = window.sched.add(TaskSpec(owner_url, platform, 'profile', window.s.out_dir,
                                       cookies={'synthetic_owner': 'other-source'}, options=TaskOptions(max_items=123)))
        winner._input_intent_id = 'other-source-intent'
        winners.append(winner)
        return {'synthetic_owner': 'current-input'}
    monkeypatch.setattr(window.s, 'cookie_spec', cookies)
    monkeypatch.setattr(window, '_save_input_choices', lambda: pytest.fail('no task admitted by this input'))
    return winners, reads


def test_same_page_admission_race_reports_actual_other_owner_id_without_taking_ownership(win, monkeypatch):  # noqa: F811
    winners, reads = _add_other_owner_during_cookie_read(win, monkeypatch, TARGET, 'instagram')
    win.input.setPlainText(TARGET)
    win._add_tasks()
    (winner,) = winners
    receipt = win._input_controller_obj().receipt
    assert reads == ['instagram'] and list(win.sched.tasks) == [winner.id]
    assert win.sched.tasks[winner.id] is winner and winner._input_intent_id == 'other-source-intent'
    assert winner.spec.cookies == {'synthetic_owner': 'other-source'} and winner.spec.options.max_items == 123
    assert receipt.items[0].status == 'already_queued' and receipt.items[0].task_id == winner.id
    assert receipt.task_ids == (winner.id,) and receipt.counts == {'already_queued': 1}
    assert win.input.toPlainText() == ''


def test_other_page_admission_race_reports_busy_owner_and_keeps_requested_page_source(win, monkeypatch):  # noqa: F811
    owner = 'https://www.youtube.com/@mixed_fixture/videos'
    requested = 'https://www.youtube.com/@mixed_fixture/shorts'
    winners, reads = _add_other_owner_during_cookie_read(win, monkeypatch, owner, 'youtube')
    original = '需要这页 ' + requested + ' 稍后处理'
    win.input.setPlainText(original)
    win._add_tasks()
    (winner,) = winners
    receipt = win._input_controller_obj().receipt
    assert reads == ['youtube'] and list(win.sched.tasks) == [winner.id]
    assert win.sched.tasks[winner.id] is winner and winner.spec.url == owner
    assert winner._input_intent_id == 'other-source-intent' and winner.spec.options.max_items == 123
    assert receipt.items[0].status == 'busy_other_page' and receipt.items[0].task_id == winner.id
    assert receipt.items[0].url == requested and receipt.counts == {'busy_other_page': 1}
    assert win.input.toPlainText() == original


@pytest.mark.parametrize('owner_page', ['same', 'other'])
def test_done_history_readmission_race_keeps_actual_winner_and_does_not_requeue_history(
        win, monkeypatch, owner_page):  # noqa: F811
    from dataclasses import asdict
    requested = 'https://www.youtube.com/@mixed_fixture/shorts'
    owner_url = requested if owner_page == 'same' else 'https://www.youtube.com/@mixed_fixture/videos'
    history = win.sched.add(TaskSpec(requested, 'youtube', 'profile', win.s.out_dir,
                                    cookies={'synthetic_owner': 'history'}, options=TaskOptions(max_items=7)), priority=10)
    history.status, history.ended = DONE, time.time()
    history._input_intent_id = 'history-input-intent'
    history_options = asdict(history.spec.options)
    history_snapshot = history.to_dict()
    winners, reads, saved = [], [], []
    def cookies(platform):
        reads.append(platform)
        if not winners:
            winner = win.sched.add(TaskSpec(owner_url, 'youtube', 'profile', win.s.out_dir,
                                           cookies={'synthetic_owner': 'other-source'},
                                           options=TaskOptions(max_items=123)))
            winner._input_intent_id = 'other-source-intent'
            winners.append(winner)
        return {'synthetic_owner': 'current-input'}
    monkeypatch.setattr(win.s, 'cookie_spec', cookies)
    monkeypatch.setattr(win, '_save_input_choices', lambda: saved.append(True))
    win.max_items.setValue(11)
    original = '需要这页 ' + requested + ' 稍后处理'
    win.input.setPlainText(original)
    win._add_tasks()
    (winner,) = winners
    active = [state for state in win.sched.tasks.values() if state.unfinished]
    assert history.status == DONE and active == [winner], {
        'history_status': history.status, 'active': [(state.id, state.spec.url) for state in active],
        'winner': winner.id, 'cookie_reads': reads, 'saved': saved,
        'history_before': history_snapshot, 'history_after': history.to_dict(),
        'history_intent': history._input_intent_id, 'winner_snapshot': winner.to_dict(),
        'winner_intent': winner._input_intent_id}
    assert history.to_dict() == history_snapshot
    assert history._input_intent_id == 'history-input-intent' and history.priority == 10
    assert asdict(history.spec.options) == history_options and history.spec.cookies == {'synthetic_owner': 'history'}
    assert winner._input_intent_id == 'other-source-intent' and winner.spec.options.max_items == 123
    assert winner.spec.cookies == {'synthetic_owner': 'other-source'} and saved == []
    assert reads and all(platform == 'youtube' for platform in reads)
    receipt = win._input_controller_obj().receipt
    status = 'already_queued' if owner_page == 'same' else 'busy_other_page'
    assert receipt.items[0].status == status and receipt.items[0].task_id == winner.id
    assert receipt.task_ids == (winner.id,) and receipt.counts == {status: 1}
    assert win.input.toPlainText() == ('' if owner_page == 'same' else original)


def test_done_candidate_removed_before_real_readmission_is_not_recreated_or_consumed(win, monkeypatch):  # noqa: F811
    history = win.sched.add(TaskSpec(TARGET, 'instagram', 'profile', win.s.out_dir))
    history.status, history.ended = DONE, time.time()
    history._input_intent_id = 'history-input-intent'
    readmit = win.sched.readmit_done
    observed, saved = [], []
    def remove_before_readmit(expected, **kwargs):
        assert expected is history and kwargs['expected_url'] == TARGET
        assert win.sched.forget(expected.id) is history
        result = readmit(expected, **kwargs)  # real guarded API observes the genuinely removed candidate
        observed.append(result)
        return result
    monkeypatch.setattr(win.sched, 'readmit_done', remove_before_readmit)
    monkeypatch.setattr(win.s, 'cookie_spec', lambda platform: None)
    monkeypatch.setattr(win, '_save_input_choices', lambda: saved.append(True))
    original = '原文 ' + TARGET + ' 稍后再试'
    win.input.setPlainText(original)
    win._add_tasks()
    assert len(observed) == 1 and observed[0].outcome == 'stale'
    assert not win.sched.tasks and saved == [] and win.input.toPlainText() == original
    assert history.status == DONE and history._input_intent_id == 'history-input-intent'
    receipt = win._input_controller_obj().receipt
    assert not receipt.task_ids and receipt.items[0].task_id == ''
    assert receipt.items[0].status == 'cancelled' and receipt.items[0].url == TARGET
    assert receipt.items[0].reason == '历史任务已改变，本次未加入；原链接已保留，请再次开始'
