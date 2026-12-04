"""Actual SQLite/temporary sources: receipt boundaries and durable correction intent."""
import json
import threading

import pytest

from cozone.core.bulk_queue import BulkQueue
from cozone.core.receipt_import import submit_corrections
from cozone.core.receipt_store import ReceiptStore

GOOD = 'https://x.com/alice/status/123'
BAD = 'https://x.com/alice/likes'


def test_mixed_record_receipt_is_paused_locatable_and_reopenable(og_tmp):
    source = og_tmp / 'links.csv'
    source.write_text(f'"mixed","{GOOD} {BAD}"\r\ncomment\r\n', 'utf-16', newline='')
    bulk = BulkQueue(og_tmp / 'queue.db')
    batch = bulk.import_file(source, receipt=True, intent_id='file-1')
    assert batch['status'] == 'paused' and batch['accepted'] == 1
    assert bulk.claim(20) == []
    store = ReceiptStore(bulk)
    receipt = store.summary(batch['id'])
    assert (receipt['accepted'], receipt['rejected'], receipt['invalid_records']) == (1, 1, 1)
    rows = store.page_problems(batch['id'])['rows']
    rejected = next(r for r in rows if r['disposition'] == 'rejected')
    assert (rejected['record_seq'], rejected['physical_start'], rejected['physical_end'], rejected['byte_start']) == (1, 1, 1, 0)
    assert {r['disposition'] for r in rejected['siblings']} == {'accepted', 'rejected'}
    reopened = ReceiptStore(BulkQueue(bulk.path))
    fragment = reopened.read_problem(rejected['id'])
    assert fragment['source_state'] == 'verified' and GOOD in fragment['fragment'] and BAD in fragment['fragment']
    assert bulk.import_file(source, receipt=True, intent_id='file-1')['id'] == batch['id']


def test_only_edited_problem_is_admitted_once_and_parent_good_is_not_repeated(og_tmp):
    bulk = BulkQueue(og_tmp / 'queue.db')
    parent = bulk.import_text(GOOD + ' ' + BAD, receipt=True)
    store = ReceiptStore(bulk)
    problem = next(r for r in store.page_problems(parent['id'])['rows'] if r['disposition'] == 'rejected')
    edited = GOOD + ' https://x.com/bob/status/456'
    first = submit_corrections(bulk, parent['id'], [problem['id']], edited, 'correction-1')
    again = submit_corrections(bulk, parent['id'], [problem['id']], edited, 'correction-1')
    assert first['id'] == again['id'] and first['status'] == 'paused'
    assert (first['accepted'], first['duplicates']) == (1, 1)
    outcomes = ReceiptStore(bulk).page_problems(first['id'])['rows'][0]['siblings']
    assert [item['disposition'] for item in outcomes] == ['duplicate', 'accepted']
    assert bulk.get_batch(parent['id'])['accepted'] == 1
    with pytest.raises(ValueError, match='内容已改变'):
        submit_corrections(bulk, parent['id'], [problem['id']], 'https://x.com/charlie/status/9', 'correction-1')


def test_problem_budget_rolls_back_the_entire_uncommitted_chunk(og_tmp, monkeypatch):
    from cozone.core import receipt_store

    monkeypatch.setattr(receipt_store, 'MAX_PROBLEMS', 1)
    bulk = BulkQueue(og_tmp / 'queue.db')
    batch = bulk.import_text(GOOD + '\ncomment\ncomment2', receipt=True)
    assert batch['status'] == 'paused' and batch['accepted'] == batch['cursor'] == 0
    receipt = ReceiptStore(bulk).summary(batch['id'])
    assert receipt['detail_state'] == 'budget_full' and receipt['problem_count'] == 0
    assert bulk.claim(20) == []


def test_export_preserves_source_and_existing_output_when_cancelled(og_tmp):
    bulk = BulkQueue(og_tmp / 'queue.db')
    batch = bulk.import_text('comment\n' + BAD, {'cookies': 'SECRET', 'proxy': 'SECRET'}, receipt=True)
    store = ReceiptStore(bulk)
    target = og_tmp / 'problems.jsonl'
    target.write_bytes(b'previous export')
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(InterruptedError):
        store.export_problems(batch['id'], target, cancel=cancel)
    assert target.read_bytes() == b'previous export'
    result = store.export_problems(batch['id'], target)
    assert result['exported'] == 2 and 'SECRET' not in target.read_text('utf-8')
    assert all('template' not in json.loads(line) for line in target.read_text('utf-8').splitlines())
    source = __import__('pathlib').Path(batch['source_path'])
    before = source.read_bytes()
    with pytest.raises(ValueError, match='不能覆盖'):
        store.export_problems(batch['id'], source)
    assert source.read_bytes() == before


def test_changed_source_keeps_saved_problem_sample(og_tmp):
    source = og_tmp / 'input.txt'
    source.write_text(BAD, 'utf-8')
    bulk = BulkQueue(og_tmp / 'queue.db')
    batch = bulk.import_file(source, receipt=True)
    store = ReceiptStore(bulk)
    issue = store.page_problems(batch['id'])['rows'][0]
    source.write_text('x' * len(BAD), 'utf-8')
    record = store.read_problem(issue['id'])
    assert record['source_state'] == 'unavailable_or_changed' and BAD in record['sample']


def test_budget_after_checkpoint_keeps_only_committed_rows_and_problem_cursor(og_tmp, monkeypatch):
    from cozone.core import bulk_queue, receipt_store

    monkeypatch.setattr(bulk_queue, 'CHUNK_SIZE', 2)
    monkeypatch.setattr(receipt_store, 'MAX_PROBLEMS', 1)
    bulk = BulkQueue(og_tmp / 'queue.db')
    batch = bulk.import_text(GOOD + '\ncomment\nhttps://x.com/bob/status/456\ncomment2', receipt=True)
    receipt = ReceiptStore(bulk).summary(batch['id'])
    assert (batch['accepted'], batch['pending'], batch['cursor'], batch['invalid']) == (1, 1, 2, 1)
    assert (receipt['accepted'], receipt['committed_record_seq'], receipt['problem_count']) == (1, 2, 1)
    assert receipt['detail_state'] == 'budget_full' and bulk.claim(20) == []


def test_halt_restart_and_csv_resume_preserve_original_logical_and_byte_ranges(og_tmp, monkeypatch):
    from cozone.core import bulk_queue

    monkeypatch.setattr(bulk_queue, 'CHUNK_SIZE', 2)
    source = og_tmp / 'resume.csv'
    source.write_text(f'"multiline\nfield","{GOOD}"\r\ncomment\r\n{BAD}\r\n', 'utf-16', newline='')
    original = source.read_bytes()
    halt = threading.Event()
    bulk = BulkQueue(og_tmp / 'queue.db')
    batch = bulk.import_file(source, receipt=True, intent_id='resume', halt=halt,
                             progress=lambda row: halt.set() if row['cursor'] == 2 else None)
    assert batch['cursor'] == 2 and batch['status'] == 'importing'
    restarted = BulkQueue(bulk.path)
    restarted.recover_claims()
    batch = restarted.resume_import(batch['id'])
    store = ReceiptStore(restarted)
    assert batch['status'] == 'paused' and batch['accepted'] == 1 and batch['cursor'] == 3
    assert store.summary(batch['id'])['detail_state'] == 'complete'
    rows = store.page_problems(batch['id'])['rows']
    assert [(r['record_seq'], r['physical_start'], r['physical_end']) for r in rows] == [(2, 3, 3), (3, 4, 4)]
    assert source.read_bytes() == original and restarted.claim(20) == []
    assert BAD in store.read_problem(rows[1]['id'])['fragment']


def test_cancel_after_checkpoint_preserves_original_and_never_dispatches(og_tmp, monkeypatch):
    from cozone.core import bulk_queue

    monkeypatch.setattr(bulk_queue, 'CHUNK_SIZE', 2)
    source = og_tmp / 'cancel.txt'
    source.write_text(GOOD + '\ncomment\n' + BAD, 'utf-8')
    raw = source.read_bytes()
    cancel = threading.Event()
    bulk = BulkQueue(og_tmp / 'queue.db')
    batch = bulk.import_file(source, receipt=True, cancel=cancel,
                             progress=lambda row: cancel.set() if row['cursor'] == 2 else None)
    assert (batch['status'], batch['accepted'], batch['pending'], batch['canceled'], batch['cursor']) == ('canceled', 1, 0, 1, 2)
    assert ReceiptStore(bulk).summary(batch['id'])['detail_state'] == 'canceled_partial'
    assert source.read_bytes() == raw and bulk.claim(20) == []


def test_source_mutation_during_admission_fails_closed_and_keeps_saved_issues(og_tmp, monkeypatch):
    from cozone.core import bulk_queue

    monkeypatch.setattr(bulk_queue, 'CHUNK_SIZE', 2)
    source = og_tmp / 'changed.txt'
    source.write_text(GOOD + '\ncomment\n' + BAD, 'utf-8')
    bulk = BulkQueue(og_tmp / 'queue.db')
    def mutate(row):
        if row['cursor'] == 2:
            source.write_bytes(source.read_bytes().replace(b'comment', b'changed'))
    batch = bulk.import_file(source, receipt=True, progress=mutate)
    assert batch['status'] == 'failed' and batch['pending'] == 0 and bulk.claim(20) == []
    store = ReceiptStore(bulk)
    assert store.summary(batch['id'])['detail_state'] == 'source_changed_or_failed'
    issue = store.page_problems(batch['id'])['rows'][0]
    assert store.read_problem(issue['id'])['source_state'] == 'unavailable_or_changed'


def test_manifest_write_failure_does_not_delete_committed_paste_source(og_tmp, monkeypatch):
    from cozone.core import durable

    bulk = BulkQueue(og_tmp / 'queue.db')
    original = durable.atomic_write_text
    def fail_manifest(path, *args, **kwargs):
        if path.parent == bulk.sources_dir:
            raise OSError('short manifest write')
        return original(path, *args, **kwargs)
    monkeypatch.setattr(durable, 'atomic_write_text', fail_manifest)
    with pytest.raises(OSError, match='short manifest'):
        bulk.import_text(GOOD + '\n' + BAD, receipt=True, intent_id='manifest-failure')
    with bulk._connection() as connection:
        row = dict(connection.execute('SELECT id,source_path FROM bulk_batches').fetchone())
        assert connection.execute('SELECT new_batch_id FROM bulk_receipt_submissions').fetchone()[0] == row['id']
    from pathlib import Path
    assert Path(row['source_path']).read_text('utf-8') == GOOD + '\n' + BAD
    monkeypatch.setattr(durable, 'atomic_write_text', original)
    bulk.recover_claims()
    assert bulk.resume_import(row['id'])['accepted'] == 1


def test_export_short_failure_and_temp_collision_leave_existing_files_unchanged(og_tmp, monkeypatch):
    from cozone.core import receipt_store

    bulk = BulkQueue(og_tmp / 'queue.db')
    batch = bulk.import_text(BAD, receipt=True)
    store = ReceiptStore(bulk)
    target = og_tmp / 'out.jsonl'
    target.write_bytes(b'old output')
    temporary = og_tmp / 'out.jsonl.receipt-tmp'
    temporary.write_bytes(b'other operation')
    with pytest.raises(FileExistsError):
        store.export_problems(batch['id'], target)
    assert temporary.read_bytes() == b'other operation' and target.read_bytes() == b'old output'
    temporary.unlink()
    monkeypatch.setattr(receipt_store.os, 'fsync', lambda fd: (_ for _ in ()).throw(OSError('short disk')))
    with pytest.raises(OSError, match='short disk'):
        store.export_problems(batch['id'], target)
    assert target.read_bytes() == b'old output' and not temporary.exists()
    for suffix in ('-wal', '-shm', '-journal', '.bak'):
        with pytest.raises(ValueError, match='不能覆盖'):
            store.export_problems(batch['id'], str(bulk.path) + suffix)


def test_deleting_parent_keeps_independent_received_child_and_file_source(og_tmp):
    bulk = BulkQueue(og_tmp / 'queue.db')
    source = og_tmp / 'parent.txt'
    source.write_text(GOOD + '\n' + BAD, 'utf-8')
    parent = bulk.import_file(source, receipt=True)
    store = ReceiptStore(bulk)
    issue = store.page_problems(parent['id'])['rows'][0]
    child = submit_corrections(bulk, parent['id'], [issue['id']], 'https://x.com/bob/status/456', 'child-life')
    bulk.cancel_batch(parent['id'])
    assert bulk.delete_batch(parent['id'])
    assert store.summary(parent['id']) is None and source.exists()
    assert bulk.get_batch(child['id'])['accepted'] == 1 and store.summary(child['id'])['state'] == 'paused'
    with bulk._connection() as connection:
        assert connection.execute('SELECT COUNT(*) FROM bulk_receipt_submissions').fetchone()[0] == 0


def test_multiple_files_receive_one_intent_preserve_failed_source_and_repeat_is_idempotent(og_tmp):
    from cozone.core.receipt_import import receive_files

    bulk = BulkQueue(og_tmp / 'queue.db')
    first, second = og_tmp / 'first.txt', og_tmp / 'second.csv'
    first.write_text(GOOD + '\ncomment', 'utf-8')
    second.write_text('"name",https://x.com/bob/status/2', 'utf-16')
    missing = og_tmp / 'missing.txt'
    result = receive_files(bulk, [first, missing, second], {}, 'files-once')
    assert result['state'] == 'partial' and result['accepted'] == 2 and len(result['batch_ids']) == 2
    assert [r['source_name'] for r in result['file_results']] == ['first.txt', 'missing.txt', 'second.csv']
    assert result['file_results'][1]['state'] == 'not_received' and bulk.claim(200) == []
    again = receive_files(bulk, [first, missing, second], {}, 'files-once')
    assert result['batch_ids'] == again['batch_ids'] and len(bulk.list_batches()) == 2
    with pytest.raises(ValueError, match='来源或设置已改变'):
        receive_files(bulk, [second, first], {}, 'files-once')
    with pytest.raises(ValueError, match='1–100'):
        receive_files(bulk, [first] * 101, {}, 'too-many')
    assert len(bulk.list_batches()) == 2


def test_multiple_file_cancel_reports_unprocessed_tail_and_does_not_read_it(og_tmp):
    from cozone.core.receipt_import import receive_files

    first, second = og_tmp / 'first.txt', og_tmp / 'second.txt'
    first.write_text(GOOD, 'utf-8')
    second.write_text(BAD, 'utf-8')
    cancel = threading.Event()
    bulk = BulkQueue(og_tmp / 'queue.db')
    def stop_after_complete(row):
        if row['status'] == 'paused':
            cancel.set()
    result = receive_files(bulk, [first, second], {}, 'cancel-files', cancel=cancel, progress=stop_after_complete)
    assert result['state'] == 'partial' and result['accepted'] == 1 and len(result['batch_ids']) == 1
    assert result['file_results'][1]['state'] == 'not_received' and len(bulk.list_batches()) == 1
    assert bulk.claim(20) == [] and second.read_text('utf-8') == BAD


@pytest.mark.parametrize('kind', ['overlong', 'badcsv', 'gb18030', 'mixed_bytes'])
def test_file_record_warnings_never_hide_the_next_accepted_url_or_overwrite_original(og_tmp, kind):
    if kind == 'overlong':
        raw, suffix = b'x' * 1_048_577 + b'\r\n' + GOOD.encode(), '.txt'
    elif kind == 'badcsv':
        raw, suffix = ('"bad quote\n' + GOOD).encode('utf-8'), '.csv'
    elif kind == 'gb18030':
        raw, suffix = (('中文说明' * 30) + '\n' + GOOD).encode('gb18030'), '.txt'
    else:
        raw, suffix = b'\x81comment\n' + GOOD.encode(), '.txt'
    source = og_tmp / ('problem' + suffix)
    source.write_bytes(raw)
    bulk = BulkQueue(og_tmp / 'queue.db')
    batch = bulk.import_file(source, receipt=True)
    summary = ReceiptStore(bulk).summary(batch['id'])
    assert batch['accepted'] == 1 and batch['status'] == 'paused'
    assert summary['invalid_records'] == 1 and summary['committed_record_seq'] == 2
    if kind != 'gb18030':
        assert summary['warnings'] == 1
    assert source.read_bytes() == raw and bulk.claim(10) == []


def test_batch_task_scope_is_an_immutable_published_memory_snapshot():
    from types import SimpleNamespace
    from cozone.core.bulk_dispatch import BulkDispatcher

    dispatcher = BulkDispatcher(None, None)
    dispatcher.resident = {'one': SimpleNamespace(batch_id='file-a', key='a'),
                           'two': SimpleNamespace(batch_id='file-b', key='b')}
    dispatcher._publish_ids()
    first = dispatcher.task_ids_for_batches(('file-a',))
    assert first == frozenset({'one'})
    assert dispatcher.task_ids_for_batches(('file-a', 'file-b', 'missing')) == dispatcher.task_ids
    dispatcher.resident.clear()
    assert dispatcher.task_ids_for_batches(('file-a',)) == first  # readers never traverse live resident
    dispatcher._publish_ids()
    assert dispatcher.task_ids_for_batches(('file-a',)) == frozenset() and first == frozenset({'one'})


def test_legacy_parser_resume_never_turns_missing_source_details_into_zero_problem_claim(og_tmp, monkeypatch):
    from cozone.core import bulk_queue

    monkeypatch.setattr(bulk_queue, 'CHUNK_SIZE', 2)
    bulk = BulkQueue(og_tmp / 'queue.db')
    halt = threading.Event()
    batch = bulk.import_text(GOOD + '\ncomment\nhttps://x.com/bob/status/456\nmore notes', receipt=True, halt=halt,
                             progress=lambda row: halt.set() if row['cursor'] == 2 else None)
    bulk.recover_claims()
    with monkeypatch.context() as old:
        # Execute the unchanged pre-receipt parser; it only reads old bulk fields.
        old.setattr(ReceiptStore, 'exists', lambda self, batch_id: False)
        resumed = bulk.resume_import(batch['id'])
    assert (resumed['cursor'], resumed['accepted'], resumed['invalid']) == (4, 2, 2)
    summary = ReceiptStore(bulk).summary(batch['id'])
    assert summary['detail_state'] == 'legacy_modified' and summary['accepted'] == 2
    assert summary['committed_record_seq'] == 2 and summary['invalid_records'] == 1
    assert '不能推断' in summary['limitation']


def test_same_intent_concurrent_admission_creates_one_batch_without_redo(og_tmp):
    from concurrent.futures import ThreadPoolExecutor

    bulk = BulkQueue(og_tmp / 'queue.db')
    barrier = threading.Barrier(2)
    def receive():
        barrier.wait(2)
        return bulk.import_text(GOOD + '\n' + BAD, receipt=True, intent_id='concurrent')
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(receive) for _ in range(2)]
        results = [future.result(5) for future in futures]
    assert results[0]['id'] == results[1]['id'] and len(bulk.list_batches()) == 1
    summary = ReceiptStore(bulk).summary(results[0]['id'])
    assert (summary['accepted'], summary['rejected'], summary['duplicates']) == (1, 1, 0)
    assert len(list(bulk.sources_dir.glob('*.txt'))) == 1


def test_receipt_creation_failure_rolls_back_batch_and_operation_and_keeps_user_source(og_tmp, monkeypatch):
    bulk = BulkQueue(og_tmp / 'queue.db')
    source = og_tmp / 'original.txt'
    source.write_text(GOOD, 'utf-8')
    def fail(*args, **kwargs):
        raise OSError('disk full during receipt creation')
    monkeypatch.setattr(ReceiptStore, 'create', fail)
    with pytest.raises(OSError, match='disk full'):
        bulk.import_file(source, receipt=True, intent_id='no-half-operation')
    assert source.read_text('utf-8') == GOOD and bulk.list_batches() == []
    with bulk._connection() as connection:
        assert connection.execute('SELECT COUNT(*) FROM bulk_receipt_submissions').fetchone()[0] == 0
