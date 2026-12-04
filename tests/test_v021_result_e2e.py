"""Actual gallery-dl worker, loopback bytes, result UI and persisted task restoration."""
import copy
import json
import os
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from cozone import __version__
from cozone.core import scheduler as S
from cozone.core.trash import record_deleted
from tests import qt_helpers
from test_pinterest_engine import PIN, response
from test_v018_e2e import describe, pump, world as _world
from tests.test_v021_result_reveal_ui import FakeRevealController, no_real_reveal as _no_real_reveal

world = _world
no_real_reveal = _no_real_reveal


@pytest.fixture(scope='module', autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def legacy_shared_profile(monkeypatch):
    r"""Old releases in this flow write %APPDATA%\OmniGrab; the in-process current code must
    agree on that one sandbox profile so the cross-version data roundtrips stay meaningful.
    (The product's profile split and its one-shot first-start migration are covered by
    test_legacy_data_migration.py; here the current code reads the legacy profile exactly
    like the released versions it is compared with.)"""
    from cozone.core import legacy_names

    monkeypatch.setattr(legacy_names, "profile_directory", legacy_names.legacy_profile_directory)
    monkeypatch.setenv("OG_E2E_LEGACY_PROFILE", "1")


def two_boards(server):
    board = {**PIN['board'], 'id': '11', 'name': '新画板', 'url': '/alice/newboard/'}
    pin = {**copy.deepcopy(PIN), 'id': '124', 'board': board}
    server.add_json('www.pinterest.com', '/resource/BoardsResource/get/', response([PIN['board'], board]))

    def metadata(hit):
        selected = board if json.loads(hit.query['data'])['options']['slug'] == 'newboard' else PIN['board']
        return 200, {'Content-Type': 'application/json'}, json.dumps(response(selected))

    def feed(hit):
        selected = pin if json.loads(hit.query['data'])['options']['board_id'] == '11' else PIN
        return 200, {'Content-Type': 'application/json'}, json.dumps(response([selected]))

    server.add('www.pinterest.com', '/resource/BoardResource/get/', metadata)
    server.add('www.pinterest.com', '/resource/BoardFeedResource/get/', feed)
    image = b'\xff\xd8' + b'result-chain' * 37
    server.add('cdn.example.test', '/pin.jpg', image)
    return image


def check(dialog, path, expected):
    row = next(i for i, record in enumerate(dialog._rows) if Path(record.path) == path)
    dialog.table.setCurrentCell(row, 0)
    dialog.check_button.click()
    assert pump(lambda: dialog._response is not None and dialog._response.state == expected)
    assert dialog._response.path == str(path)
    return dialog._response


def test_real_two_board_download_restores_exact_results_after_settings_change_and_missing_file(world, monkeypatch):
    image = two_boards(world.server)
    window = world.start()
    window.show()
    QApplication.processEvents()
    original_root = Path(window.s.out_dir)
    world.paste(window, 'https://www.pinterest.com/alice/')
    tasks = world.add(window)
    assert len(tasks) == 1
    task = tasks[0]
    assert pump(lambda: not task.unfinished and task.proc is None, 30), describe(tasks)
    assert task.status == S.DONE and task.ok == 2, describe(tasks)
    expected = {original_root / 'pinterest/alice/画板/20260103_123_1.jpg',
                original_root / 'pinterest/alice/新画板/20260103_124_1.jpg'}
    records = [record for record in task.result_history.records if record.kind == 'file']
    assert {Path(record.path) for record in records} == expected
    assert all(record.status == 'ok' and record.attempt == task._control_run_record['token'] for record in records)
    assert all(path.read_bytes() == image for path in expected)
    opened = []
    monkeypatch.setattr(FakeRevealController, '_dispatch', lambda self, target, kind: opened.append(Path(target)) or 'requested')
    monkeypatch.setattr(window, '_open_folder', lambda *_a: pytest.fail('result view used legacy root fallback'))
    dialog = window._open_task_results(task)
    assert dialog is not None and window._result_probe_controller.statistics()['started'] == 0
    changed_root = world.tmp / 'uncreated-new-default'
    window.s.out_dir = str(changed_root)
    for path in sorted(expected):
        assert check(dialog, path, 'present').size == len(image)
        assert dialog.table.item(dialog.table.currentRow(), 2).text() == '本轮记录'
        dialog.open_button.click()
    assert opened == sorted(expected) and not changed_root.exists()
    original_history = task.result_history
    task_id = task.id
    window._save_tasks(force=True)
    window._shutdown()
    window.hide()
    requests_before = len(world.server.hits)
    restored_window = world.start(restore_tasks=True, out_dir=str(changed_root))
    restored_window.show()
    assert task_id in restored_window.sched.tasks
    restored = restored_window.sched.tasks[task_id]
    assert restored.status == S.DONE and restored.result_history == original_history
    assert restored.spec.out_dir == str(original_root)
    restored_dialog = restored_window._open_task_results(restored)
    assert restored_dialog is not None and restored_window._result_probe_controller.statistics()['started'] == 0
    assert all(restored_dialog.table.item(row, 2).text() == '历史记录' for row in range(len(records)))
    present, missing = sorted(expected)
    missing.unlink()  # Only the fixture's own downloaded temporary file.
    assert check(restored_dialog, present, 'present').size == len(image)
    assert check(restored_dialog, missing, 'missing').exists is False
    assert not restored_dialog.open_button.isEnabled()
    restored_dialog.copy_button.click()
    assert QApplication.clipboard().text() == str(missing)
    assert not changed_root.exists() and len(world.server.hits) == requests_before


def test_real_download_library_rename_preserves_tags_and_updates_only_confirmed_result(world, monkeypatch):
    image = two_boards(world.server)
    window = world.start()
    window.show()
    world.paste(window, 'https://www.pinterest.com/alice/')
    task = world.add(window)[0]
    assert pump(lambda: not task.unfinished and task.proc is None, 30), describe([task])
    assert task.status == S.DONE and task.ok == 2
    root = Path(window.s.out_dir)
    old = root / 'pinterest/alice/画板'
    original_path = old / '20260103_123_1.jpg'
    target = old.with_name('画板改名') / original_path.name
    window.library.scan(root)
    row = next(row for row in window.library.search(limit=20) if Path(row['folder']) == old)
    window.library.set_favorite([row['id']], True)
    window.library.add_tags([row['id']], '结果定位')
    original = next(record for record in task.result_history.records if Path(record.path) == original_path)
    dialog = window._open_task_results(task)
    library_dialog = window._open_library()
    assert library_dialog is not None
    assert library_dialog.rename_folder_of(row, name='画板改名')
    assert target.read_bytes() == image and not original_path.exists()
    moved = next(record for record in task.result_history.records if record.original_path == original.path)
    assert Path(moved.path) == target and moved.at == original.at and moved.attempt == original.attempt
    saved_row = next(result for result in window.library.search(limit=20) if result['id'] == row['id'])
    assert saved_row['favorite'] and window.library.tags_of(row['id']) == ['结果定位']
    assert Path(saved_row['folder']) == target.parent
    assert original in dialog._rows  # An existing view remains a truthful frozen snapshot until explicit refresh.
    dialog.refresh_button.click()
    assert '下载时原路径' in dialog.details.toPlainText() or any(r.original_path for r in dialog._rows)
    assert check(dialog, target, 'present').size == len(image)
    assert str(original_path) in dialog.details.toPlainText() and '成功改名' in dialog.details.toPlainText()
    opened = []
    monkeypatch.setattr(FakeRevealController, '_dispatch', lambda self, path, kind: opened.append(Path(path)) or 'requested')
    dialog.open_button.click()
    assert opened == [target]


def test_actual_gallery_skips_distinguish_present_file_from_honoured_deletion_record(world):
    two_boards(world.server)
    window = world.start()
    root = Path(window.s.out_dir)
    present = root / 'pinterest/alice/画板/20260103_123_1.jpg'
    missing = root / 'pinterest/alice/新画板/20260103_124_1.jpg'
    present.parent.mkdir(parents=True)
    present.write_bytes(b'existing-user-owned-fixture')
    missing.parent.mkdir(parents=True)
    assert record_deleted([str(missing)]) == 1
    marker = (missing.parent / '.og_deleted.txt').read_bytes()
    window.show()
    world.paste(window, 'https://www.pinterest.com/alice/')
    task = world.add(window)[0]
    assert pump(lambda: not task.unfinished and task.proc is None, 30), describe([task])
    assert task.status == S.DONE and task.ok == 0 and task.skip == 2, describe([task])
    records = {Path(record.path): record for record in task.result_history.records}
    assert records[present].status == records[missing].status == 'skip'
    assert records[present].message == '已存在'
    assert '删除记录' in records[missing].message, 'deletion-memory skip was falsely described as an existing file'
    assert not missing.exists() and present.read_bytes() == b'existing-user-owned-fixture'
    assert (missing.parent / '.og_deleted.txt').read_bytes() == marker
    assert not world.server.count('cdn.example.test', '/pin.jpg')
    dialog = window._open_task_results(task)
    assert check(dialog, present, 'present').size == len(b'existing-user-owned-fixture')
    check(dialog, missing, 'missing')
    assert '删除记录' in dialog.details.toPlainText() and not dialog.open_button.isEnabled()


def test_actual_same_title_same_day_pins_keep_distinct_id_paths_and_original_bytes(world):
    second = {**copy.deepcopy(PIN), 'id': '124'}
    second['images']['orig']['url'] = '@@cdn.example.test@@/other.jpg'
    server = world.server
    server.add_json('www.pinterest.com', '/resource/BoardResource/get/', response(PIN['board']))
    server.add_json('www.pinterest.com', '/resource/BoardFeedResource/get/', response([PIN, second]))
    first_bytes, second_bytes = b'\xff\xd8first-pin', b'\xff\xd8second-pin'
    server.add('cdn.example.test', '/pin.jpg', first_bytes)
    server.add('cdn.example.test', '/other.jpg', second_bytes)
    window = world.start()
    world.paste(window, 'https://www.pinterest.com/alice/board/')
    task = world.add(window)[0]
    assert pump(lambda: not task.unfinished and task.proc is None, 30), describe([task])
    assert task.status == S.DONE and task.ok == 2
    folder = Path(window.s.out_dir) / 'pinterest/alice/画板'
    assert (folder / '20260103_123_1.jpg').read_bytes() == first_bytes
    assert (folder / '20260103_124_1.jpg').read_bytes() == second_bytes
    assert {Path(record.path) for record in task.result_history.records} == {
        folder / '20260103_123_1.jpg', folder / '20260103_124_1.jpg'}


def test_real_gallery_download_beyond_260_character_path_is_checkable_without_truncation(world):
    second = 236 - len(str(world.tmp)) - 92          # the folder fits 248, the file passes 260
    root = world.tmp / ('长' * 90) / ('路' * second)
    root.mkdir(parents=True)
    image = b'\xff\xd8long-path-byte-proof'
    world.server.add_json('www.pinterest.com', '/resource/PinResource/get/', response(PIN))
    world.server.add('cdn.example.test', '/pin.jpg', image)
    window = world.start(out_dir=str(root))
    world.paste(window, 'https://www.pinterest.com/pin/123/')
    task = world.add(window)[0]
    assert pump(lambda: not task.unfinished and task.proc is None, 30), describe([task])
    assert task.status == S.DONE and task.ok == 1, describe([task])
    path = root / 'pinterest/alice/20260103_123_1.jpg'
    assert len(str(path)) > 260
    assert len(task.result_history.records) == 1 and task.result_history.records[0].path == str(path)
    # Windows without the long-path manifest requires the documented extended spelling for the test's own read.
    disk_path = Path('\\\\?\\' + str(path)) if os.name == 'nt' else path
    assert disk_path.read_bytes() == image
    dialog = window._open_task_results(task)
    assert check(dialog, path, 'present').size == len(image)
    dialog.copy_button.click()
    assert QApplication.clipboard().text() == str(path)


def test_real_emoji_path_below_260_codepoints_but_above_260_utf16_units_is_checkable(world):
    tail = len('/pinterest/alice/20260103_123_1.jpg')
    emoji = (268 - tail - 2 - len(str(world.tmp))) // 2 + 1
    root = world.tmp / ('📁' * (emoji // 2)) / ('🌈' * (emoji - emoji // 2))
    root.mkdir(parents=True)
    image = b'\xff\xd8utf16-path-byte-proof'
    world.server.add_json('www.pinterest.com', '/resource/PinResource/get/', response(PIN))
    world.server.add('cdn.example.test', '/pin.jpg', image)
    window = world.start(out_dir=str(root))
    world.paste(window, 'https://www.pinterest.com/pin/123/')
    task = world.add(window)[0]
    assert pump(lambda: not task.unfinished and task.proc is None, 30), describe([task])
    assert task.status == S.DONE and task.ok == 1, describe([task])
    path = root / 'pinterest/alice/20260103_123_1.jpg'
    assert len(str(path)) < 260 and len(str(path).encode('utf-16-le')) // 2 >= 260
    native_path = Path('\\\\?\\' + str(path)) if os.name == 'nt' else path
    assert native_path.read_bytes() == image
    assert task.result_history.records[0].path == str(path)
    dialog = window._open_task_results(task)
    assert check(dialog, path, 'present').size == len(image)


@pytest.mark.parametrize('cause', ['existing-and-deleted', 'size-cap'])
def test_actual_whole_task_dry_run_skip_events_do_not_become_download_history(world, cause):
    two_boards(world.server)
    window = world.start()
    window.sched.set_paused(True)
    window.sched.refresh_spec = None  # The scheduler API accepts an explicit probe TaskSpec, independent of GUI defaults.
    root = Path(window.s.out_dir)
    existing = root / 'pinterest/alice/画板/20260103_123_1.jpg'
    missing = root / 'pinterest/alice/新画板/20260103_124_1.jpg'
    if cause == 'existing-and-deleted':
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b'existing-dry-run-fixture')
        missing.parent.mkdir(parents=True)
        assert record_deleted([str(missing)]) == 1
        marker = (missing.parent / '.og_deleted.txt').read_bytes()
    else:
        world.server.add('cdn.example.test', '/pin.jpg', b'\xff\xd8' + b'L' * (2 * 1024 * 1024))
    world.paste(window, 'https://www.pinterest.com/alice/')
    task = world.add(window)[0]
    task.spec.options.dry_run = True
    task.spec.options.max_file_mb = 1 if cause == 'size-cap' else 0
    window.sched.set_paused(False)
    assert pump(lambda: not task.unfinished and task.proc is None, 30), describe([task])
    assert task.status == S.DONE and task.ok == 0 and task.skip == 2, describe([task])
    assert any('dry-run' in str(log) for log in task.logs)
    assert not task.result_history.records and not task.result_history.omitted
    assert not missing.exists()
    if cause == 'existing-and-deleted':
        assert existing.read_bytes() == b'existing-dry-run-fixture'
        assert (missing.parent / '.og_deleted.txt').read_bytes() == marker
    else:
        assert not list(root.rglob('*.jpg'))


def test_real_v021_results_become_unknown_after_old_v013_rewrites_tasks_but_files_and_core_fields_survive(world):
    """Current real download -> true old GUI load/save -> current GUI, without a legacy projection."""
    import hashlib

    import test_v012_e2e_sites as old_sites
    import test_v014_e2e_upgrade_v013 as old_driver
    from cozone.core.settings import tasks_file

    old_source = old_driver.v013_source(world.tmp / 'actual-v013-reader')
    assert old_source is not None, 'existing source-suite old Git fixture must remain available'
    image = two_boards(world.server)
    window = world.start()
    world.paste(window, 'https://www.pinterest.com/alice/')
    tasks = world.add(window)
    assert len(tasks) == 1
    task = tasks[0]
    assert pump(lambda: not task.unfinished and task.proc is None, 30), describe(tasks)
    assert task.status == S.DONE and task.ok == 2
    expected = {Path(r.path): image for r in task.result_history.records if r.kind == 'file'}
    assert len(expected) == 2 and all(path.read_bytes() == content for path, content in expected.items())
    file_before = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in expected}
    root, task_id = window.s.out_dir, task.id
    window._save_tasks(force=True)
    window._shutdown()
    window.hide()
    path = Path(tasks_file())
    before_raw = path.read_bytes()
    before = next(row for row in json.loads(before_raw) if row['spec']['id'] == task_id)
    assert before['result_history']['records']
    site = old_sites.Site(world.tmp / 'v013-no-download-sites.json')
    netlog = world.tmp / 'v013-refused-network.txt'
    result = old_driver.run_v013(old_source, dict(os.environ), site, netlog,
        {'settings': {'out_dir': root, 'restore_tasks': True, 'check_updates': False,
                      'auto_retry': 0, 'sub_auto_hours': 0, 'tray_notify': False},
         'steps': [{'op': 'state'}]}, world.tmp / 'actual-v013-run', timeout=60)
    assert not result['error'] and result['version'] == '0.13.0' and result['registry'] == []
    assert old_sites.refused(netlog) == []
    after_raw = path.read_bytes()
    after = next(row for row in json.loads(after_raw) if row['spec']['id'] == task_id)
    assert 'result_history' not in after
    assert after == {key: value for key, value in before.items() if key != 'result_history'}
    assert json.dumps(after, sort_keys=True, ensure_ascii=False) == json.dumps(
        {key: value for key, value in before.items() if key != 'result_history'},
        sort_keys=True, ensure_ascii=False)  # Also distinguish bool/int and int/float in the real saved JSON.
    assert all(path.read_bytes() == content for path, content in expected.items())
    hits = len(world.server.hits)
    restored_window = world.start(restore_tasks=True)
    restored = restored_window.sched.tasks[task_id]
    assert (restored.status, restored.ok, restored.spec.out_dir) == (task.status, task.ok, root)
    assert restored.result_history.records == ()
    dialog = restored_window._open_task_results(restored)
    assert dialog.empty.isVisible() and '任务仍可能有下载文件' in dialog.empty.text()
    assert not dialog.copy_button.isEnabled() and not dialog.open_button.isEnabled()
    assert restored_window._result_probe_controller.statistics()['started'] == 0
    assert len(world.server.hits) == hits
    destination = Path(os.environ.get('OG_V020_E2E_EVIDENCE_DIR', str(world.tmp))) / 'v021-actual-v013-rollback'
    destination.mkdir(parents=True, exist_ok=False)
    (destination / 'current-before.json').write_bytes(before_raw)
    (destination / 'old-after.json').write_bytes(after_raw)
    (destination / 'old-gui-result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), 'utf-8')
    file_after = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in expected}
    assert file_before == file_after
    (destination / 'file-checks.json').write_text(json.dumps({
        'before': file_before, 'after': file_after, 'current_version': __version__,
        'actual_old_source_git': old_driver.V013_COMMIT,
        'new_version_restored': True, 'result_history_available_after_old_save': False,
        'old_core_fields_equal': True, 'actual_explorer_requested': False,
    }, ensure_ascii=False, indent=2), 'utf-8')
