"""Receipt-aware admission: existing bulk rows and issues share each checkpoint transaction."""
from __future__ import annotations

import hashlib
import time
import uuid
import threading
from itertools import islice
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from . import sites
from .models import LinkKind, Platform
from .router import Route, extract_urls, safe_classify, unwrap_share_url
from .receipt_store import ReceiptBudgetFull, ReceiptStore, packed, problem
from .source_records import SourceReader, source_hash


def fresh_chunk():
    return {'problems': [], 'candidates': [], 'rejected': 0, 'invalid_records': 0,
            'warning_records': 0, 'pre_duplicates': 0}


def candidate(batch_id, url):
    """Same frozen admission policy as BulkQueue._import, with a human reason added."""
    from .bulk_queue import accepts_sites

    url = unwrap_share_url(url)
    route, site = safe_classify(url), None
    from .bt_policy import bt_disabled_reason

    retired = bt_disabled_reason(route)
    if retired:
        return None, retired
    if route.platform == Platform.UNKNOWN and accepts_sites():
        try:
            parsed = urlsplit(url)
            site = sites.registrable_domain(parsed.hostname or '') if parsed.scheme in ('http', 'https') else ''
        except ValueError:
            site = ''
        if site:
            route = Route(route.url, Platform.SITES, LinkKind.SINGLE, '')
    if route is None or route.platform == Platform.UNKNOWN or route.kind == LinkKind.UNKNOWN or route.tab:
        return None, ('暂不支持这个页面：' + route.tab if route is not None and route.tab else '没有识别为可接收的内容链接')
    try:
        key = sites.url_key(url) if site else (route.key() if route.ident else url.strip().rstrip('/').lower())
    except (ValueError, TypeError, AttributeError):
        return None, '链接格式无法读取，请检查并修正'
    return (batch_id, uuid.uuid4().hex, route.url, route.platform.value,
            'unknown' if site else route.kind.value, key, site), ''


@contextmanager
def admission_lock(bulk, batch_id):
    # Only one reader may advance one receipt. Other batches and GUI page queries
    # keep working; completed entries are removed rather than growing per batch.
    with bulk._db_lock:
        if not hasattr(bulk, '_receipt_locks'):
            bulk._receipt_locks = {}
        entry = bulk._receipt_locks.setdefault(batch_id, [threading.Lock(), 0])
        entry[1] += 1
    try:
        with entry[0]:
            yield
    finally:
        with bulk._db_lock:
            entry[1] -= 1
            if not entry[1]:
                bulk._receipt_locks.pop(batch_id, None)


def run_import(bulk, batch_id, cancel, progress, halt):
    with admission_lock(bulk, batch_id):
        if bulk.get_batch(batch_id)['status'] != 'importing':
            return bulk._notify(batch_id, progress)
        return _run_import(bulk, batch_id, cancel, progress, halt)


def _run_import(bulk, batch_id, cancel, progress, halt):
    from .bulk_queue import CHUNK_SIZE, MAX_FILE_LINES, MAX_PASTE_LINES, _stopped

    receipts = ReceiptStore(bulk)
    batch, receipt = bulk.get_batch(batch_id), receipts.summary(batch_id)
    cursor, scanned, invalid = batch['cursor'], batch['scanned'], 0
    last_flush, rows, chunk = cursor, [], fresh_chunk()
    limit = MAX_PASTE_LINES if batch['source_kind'] == 'text' else MAX_FILE_LINES
    detail_state = 'complete'
    with bulk._connection() as connection:
        submission = connection.execute('SELECT parent_batch_id FROM bulk_receipt_submissions '
                                        'WHERE new_batch_id=?', (batch_id,)).fetchone()
        parent_id = submission['parent_batch_id'] if submission else None
    try:
        bulk._check_source(batch)
        if source_hash(Path(batch['source_path']), lambda: _stopped(cancel) or _stopped(halt)) != receipt['source_sha256']:
            raise ValueError('来源内容已改变，不能用旧位置继续；已接收部分保持未开始')
        reader = SourceReader(batch['source_path'], batch['encoding'], batch['source_kind'], cancel=lambda: _stopped(cancel) or _stopped(halt))
        bulk._notify(batch_id, progress)
        for record in reader.records():
            cursor = record.seq
            if cursor <= batch['cursor']:
                continue
            if _stopped(halt):
                raise InterruptedError('halt')
            if _stopped(cancel):
                raise InterruptedError('cancel')
            warnings = list(record.warnings)
            if record.parse_state not in ('ok', 'empty'):
                warnings.append(record.parse_state)
            if warnings:
                chunk['warning_records'] += 1
                labels = {'csv_recovered': 'CSV引号或字段格式异常，已按单行恢复；请核对该记录',
                          'overlong': '该物理行超过1MiB，已跳过；请拆分后导入',
                          'encoding_replaced': '部分字节无法按所选编码读取，请核对原文'}
                chunk['problems'].append(problem(record, 'warning', 'source_warning',
                                                 '；'.join(labels[w] for w in warnings)))
            if record.text.strip():
                scanned += 1
                if scanned > limit:
                    raise ReceiptBudgetFull('来源记录数量已到上限，剩余部分尚未接收，请拆分后处理')
                urls = extract_urls(record.text)
                if not urls:
                    invalid += 1
                    chunk['invalid_records'] += 1
                    chunk['problems'].append(problem(record, 'invalid', 'no_content_url', '这条记录没有可识别的内容链接'))
                accepted_siblings = []
                rejects = []
                for ordinal, url in enumerate(urls, 1):
                    row, reason = candidate(batch_id, url)
                    if row is None:
                        invalid += 1
                        chunk['rejected'] += 1
                        rejects.append((ordinal, url, reason))
                    else:
                        parent = None
                        if parent_id:
                            with bulk._connection() as connection:
                                parent = connection.execute('SELECT id FROM bulk_items WHERE batch_id=? AND key=?',
                                                            (parent_id, row[5])).fetchone()
                        if parent is not None:
                            chunk['pre_duplicates'] += 1
                            chunk['problems'].append(problem(record, 'duplicate', 'parent_already_accepted',
                                '原批次已经接收此内容；修正提交不会重新运行它', ordinal=ordinal, token=url))
                            continue
                        rows.append(row)
                        chunk['candidates'].append((row, record, ordinal))
                        if len(accepted_siblings) < 16:
                            accepted_siblings.append({'url': row[2][:2048], 'disposition': 'candidate'})
                for ordinal, url, reason in rejects:
                    chunk['problems'].append(problem(record, 'rejected', 'unsupported_page', reason,
                                                     ordinal=ordinal, token=url, siblings=accepted_siblings))
            if len(rows) >= CHUNK_SIZE or cursor - last_flush >= CHUNK_SIZE:
                bulk._flush(batch_id, rows, cursor, scanned, invalid, receipt_chunk=chunk)
                last_flush, rows, invalid, chunk = cursor, [], 0, fresh_chunk()
                bulk._notify(batch_id, progress)
        if reader.digest != receipt['source_sha256'] or source_hash(Path(batch['source_path']), cancel) != receipt['source_sha256']:
            raise ValueError('来源在读取期间改变；本批没有开始，不能把新旧内容混合作为完成结果')
        if _stopped(cancel) or _stopped(halt):
            raise InterruptedError('halt' if _stopped(halt) else 'cancel')
        bulk._flush(batch_id, rows, cursor, scanned, invalid, receipt_chunk=chunk)
        with bulk._connection() as connection:
            connection.execute('BEGIN IMMEDIATE')
            bulk._batch_change(connection, "UPDATE bulk_batches SET status=CASE WHEN accepted>0 THEN 'paused' ELSE 'complete' END,"
                               "error='',updated_at=? WHERE id=? AND status='importing'", (time.time(), batch_id))
    except ReceiptBudgetFull as exc:
        detail_state = 'budget_full'
        with bulk._connection() as connection:
            bulk._batch_change(connection, "UPDATE bulk_batches SET status='paused',error=?,updated_at=? WHERE id=?",
                               (str(exc), time.time(), batch_id))
    except InterruptedError:
        if _stopped(halt):
            detail_state = 'interrupted'
        else:
            detail_state = 'canceled_partial'
            bulk.cancel_batch(batch_id)
    except Exception as exc:
        detail_state = 'source_changed_or_failed'
        bulk._fail_import(batch_id, str(exc))
    receipts.finish(batch_id, detail_state)
    return bulk._notify(batch_id, progress)


def submit_corrections(bulk, parent_batch_id, problem_ids, text, operation_id, *, cancel=None, progress=None):
    if not operation_id or len(operation_id) > 128 or len(text.encode('utf-8')) > 1_048_576:
        raise ValueError('修正操作标识无效或内容过长')
    ids = sorted(set(int(i) for i in problem_ids))
    if not ids or len(ids) > 100:
        raise ValueError('每次请选择1–100个问题')
    receipts = ReceiptStore(bulk)
    parent = receipts.summary(parent_batch_id)
    if parent is None:
        raise ValueError('原接收回执已不存在')
    with bulk._connection() as connection:
        found = connection.execute(f'SELECT id FROM bulk_receipt_problems WHERE batch_id=? AND id IN '
                                   f'({",".join("?" for _ in ids)})', (parent_batch_id, *ids)).fetchall()
    if {row[0] for row in found} != set(ids):
        raise ValueError('选择的问题已失效，请刷新')
    batch = bulk.get_batch(parent_batch_id)
    payload = packed({'parent_generation': parent['source_generation'], 'selected_ids': ids,
                      'edited_text': text, 'options': batch['template']})
    context = {'source_sha256': hashlib.sha256(text.encode('utf-8')).hexdigest(),
               'source_generation': uuid.uuid4().hex, 'intent_id': operation_id,
               'parent_batch_id': parent_batch_id, 'payload_hash': hashlib.sha256(payload.encode()).hexdigest()}
    return bulk.import_text(text, batch['template'], name='修正：' + batch['name'], cancel=cancel,
                            progress=progress, receipt=True, intent_id=operation_id, receipt_context=context)


def receive_files(bulk, paths, template, operation_id, *, cancel=None, progress=None, halt=None):
    """One bounded background job, independent durable paused batches, no dropped busy tail."""
    from .bulk_queue import _stopped

    paths = [str(path) for path in islice(iter(paths), 101)]
    if (not paths or len(paths) > 100 or any(len(path) > 32767 for path in paths)
            or not operation_id or len(operation_id) > 128):
        raise ValueError('每次请选择1–100个TXT/CSV文件，超过上限时本次未接收')
    payload_hash = hashlib.sha256(packed({'paths': paths, 'options': template}).encode('utf-8')).hexdigest()
    store = ReceiptStore(bulk)
    store.ensure()
    # Reserve the group id before any source read/admission. A group owns no
    # batch: each stable child operation owns its independent real batch.
    with bulk._connection() as connection:
        connection.execute('BEGIN IMMEDIATE')
        previous = connection.execute('SELECT payload_hash,state FROM bulk_receipt_submissions WHERE operation_id=?',
                                      (operation_id,)).fetchone()
        if previous is not None:
            if previous['payload_hash'] != payload_hash or not previous['state'].startswith('files:'):
                raise ValueError('同一文件接收操作的来源或设置已改变，请作为新操作提交')
        else:
            connection.execute('INSERT INTO bulk_receipt_submissions '
                               '(operation_id,parent_batch_id,payload_hash,new_batch_id,state,created_at) '
                               'VALUES (?,NULL,?,NULL,?,?)', (operation_id, payload_hash, 'files:importing', time.time()))
    results, batches, receipts = [], [], []
    for index, path in enumerate(paths):
        if _stopped(cancel) or _stopped(halt):
            results.extend({'source_name': Path(p).name, 'state': 'not_received', 'reason': '取消或退出后尚未接收'}
                           for p in paths[index:])
            break
        child_id = hashlib.sha256(f'files:{operation_id}:{payload_hash}:{index}'.encode()).hexdigest()
        try:
            batch = bulk.import_file(path, template, receipt=True, intent_id=child_id,
                                     cancel=cancel, progress=progress, halt=halt)
            receipt = store.summary(batch['id'])
            batches.append(batch['id'])
            receipts.append(receipt)
            results.append({'source_name': Path(path).name, 'receipt_id': batch['id'],
                            'state': receipt['detail_state'], 'accepted': receipt['accepted'],
                            'reason': receipt.get('limitation') or batch['error']})
        except Exception as exc:
            results.append({'source_name': Path(path).name, 'state': 'not_received', 'reason': str(exc)[:300]})
    complete = len(receipts) == len(paths) and all(r['detail_state'] == 'complete' for r in receipts)
    state = 'complete' if complete else 'partial' if receipts else 'failed'
    with bulk._connection() as connection:
        connection.execute('UPDATE bulk_receipt_submissions SET state=? WHERE operation_id=?', ('files:' + state, operation_id))
    return dict(intent_id=operation_id, receipt_id=batches[0] if batches else '', batch_ids=tuple(batches),
                state=state, batch_state='paused', detail_state='complete' if complete else 'files_partial',
                start_requested=False, file_results=results,
                **{key: sum(r[key] for r in receipts) for key in
                   ('accepted', 'duplicates', 'rejected', 'invalid_records', 'warnings', 'undecided')})
