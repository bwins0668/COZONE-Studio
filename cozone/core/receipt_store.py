"""v0.19 auxiliary receipt data; never export a task template or mutate a source file."""
from __future__ import annotations

import json
import os
import time
from dataclasses import asdict
from pathlib import Path

from .source_records import read_verified_fragment, source_hash, text_sample

MAX_PROBLEMS = 100_000
MAX_METADATA_BYTES = 64 * 1024 * 1024
MAX_SAMPLE_BYTES = 8 * 1024 * 1024

DDL = """
CREATE TABLE IF NOT EXISTS bulk_receipts (
 batch_id TEXT PRIMARY KEY REFERENCES bulk_batches(id) ON DELETE CASCADE,
 source_generation TEXT NOT NULL, source_sha256 TEXT NOT NULL,
 parser_version INTEGER NOT NULL DEFAULT 1,
 detail_state TEXT NOT NULL DEFAULT 'importing',
 committed_record_seq INTEGER NOT NULL DEFAULT 0,
 accepted_urls INTEGER NOT NULL DEFAULT 0, duplicate_urls INTEGER NOT NULL DEFAULT 0,
 rejected_urls INTEGER NOT NULL DEFAULT 0, invalid_records INTEGER NOT NULL DEFAULT 0,
 warning_records INTEGER NOT NULL DEFAULT 0, problem_count INTEGER NOT NULL DEFAULT 0,
 sample_bytes INTEGER NOT NULL DEFAULT 0, metadata_bytes INTEGER NOT NULL DEFAULT 0,
 intent_id TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS bulk_receipt_problems (
 id INTEGER PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES bulk_receipts(batch_id) ON DELETE CASCADE,
 record_seq INTEGER NOT NULL, physical_start INTEGER NOT NULL, physical_end INTEGER NOT NULL,
 byte_start INTEGER NOT NULL, byte_end INTEGER NOT NULL, raw_sha256 TEXT NOT NULL,
 token_ordinal INTEGER NOT NULL, disposition TEXT NOT NULL, reason_code TEXT NOT NULL,
 reason TEXT NOT NULL, token TEXT NOT NULL DEFAULT '', sample TEXT NOT NULL DEFAULT '',
 truncated INTEGER NOT NULL DEFAULT 0, siblings TEXT NOT NULL DEFAULT '[]',
 UNIQUE(batch_id,record_seq,token_ordinal,reason_code)
);
CREATE INDEX IF NOT EXISTS bulk_receipt_problem_page ON bulk_receipt_problems(batch_id,id);
CREATE TABLE IF NOT EXISTS bulk_receipt_submissions (
 operation_id TEXT PRIMARY KEY,
 parent_batch_id TEXT REFERENCES bulk_receipts(batch_id) ON DELETE CASCADE,
 payload_hash TEXT NOT NULL,
 new_batch_id TEXT UNIQUE REFERENCES bulk_batches(id) ON DELETE SET NULL,
 state TEXT NOT NULL, created_at REAL NOT NULL
);
"""


def packed(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


class ReceiptBudgetFull(ValueError):
    pass


def problem(record, disposition, code, reason, *, ordinal=0, token='', siblings=()):
    sample, clipped = text_sample(record.sample)
    token, token_clipped = text_sample(token)
    data = asdict(record)
    return {'record_seq': data['seq'], 'physical_start': data['physical_start'], 'physical_end': data['physical_end'],
            'byte_start': data['byte_start'], 'byte_end': data['byte_end'], 'raw_sha256': data['raw_sha256'],
            'token_ordinal': ordinal, 'disposition': disposition, 'reason_code': code, 'reason': reason[:1000],
            'token': token, 'sample': sample, 'truncated': int(record.truncated or clipped or token_clipped),
            'siblings': packed(list(siblings)[:16])}


class ReceiptStore:
    def __init__(self, bulk):
        self.bulk = bulk

    def ensure(self):
        with self.bulk._connection() as connection:
            connection.executescript(DDL)

    def exists(self, batch_id):
        with self.bulk._connection() as connection:
            if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='bulk_receipts'").fetchone():
                return False
            return connection.execute('SELECT 1 FROM bulk_receipts WHERE batch_id=?', (batch_id,)).fetchone() is not None

    def create(self, connection, batch_id, source_digest, generation, intent_id=''):
        connection.execute('INSERT INTO bulk_receipts '
                           '(batch_id,source_generation,source_sha256,intent_id,updated_at) VALUES (?,?,?,?,?)',
                           (batch_id, generation, source_digest, intent_id, time.time()))

    def summary(self, batch_id):
        if not self.exists(batch_id):
            return None
        with self.bulk._connection() as connection:
            connection.execute('BEGIN')
            row = connection.execute('SELECT * FROM bulk_receipts WHERE batch_id=?', (batch_id,)).fetchone()
            if row is None:
                return None
            result = dict(row)
            state = connection.execute('SELECT status,undecided,cursor,accepted FROM bulk_batches WHERE id=?', (batch_id,)).fetchone()
        result.update(receipt_id=batch_id, state=state[0], accepted=result['accepted_urls'],
                      duplicates=result['duplicate_urls'], rejected=result['rejected_urls'],
                      warnings=result['warning_records'], undecided=state[1])
        if state['cursor'] != result['committed_record_seq']:
            result.update(detail_state='legacy_modified', accepted=state['accepted'],
                          limitation='部分记录由未提供来源详情的版本整理；仅此前已保存的问题有精确位置，不能推断其余记录无问题')
        return result

    def append(self, connection, batch_id, cursor, data, rows):
        current = connection.execute('SELECT * FROM bulk_receipts WHERE batch_id=?', (batch_id,)).fetchone()
        if current is None:
            raise ValueError('接收回执已失效')
        problems = list(data['problems'])
        added = duplicates = 0
        outcomes = {}
        for row, record, ordinal in data['candidates']:
            actual = connection.execute('SELECT id FROM bulk_items WHERE task_id=?', (row[1],)).fetchone()
            if actual is None:
                duplicates += 1
                problems.append(problem(record, 'duplicate', 'already_present', '链接已经在本批或其他队列中',
                                        ordinal=ordinal, token=row[2]))
            else:
                added += 1
            outcomes.setdefault(record.seq, []).append({'ordinal': ordinal, 'url': row[2][:2048],
                                                        'disposition': 'accepted' if actual else 'duplicate'})
        represented = {seq: {outcome['ordinal'] for outcome in values} for seq, values in outcomes.items()}
        for item in problems:
            seen = represented.setdefault(item['record_seq'], set())
            if item['disposition'] in ('rejected', 'duplicate') and item['token_ordinal'] not in seen:
                outcomes.setdefault(item['record_seq'], []).append({'ordinal': item['token_ordinal'],
                              'url': item['token'], 'disposition': item['disposition']})
                seen.add(item['token_ordinal'])
        for item in problems:
            siblings = sorted(outcomes.get(item['record_seq'], []), key=lambda r: r['ordinal'])
            shown = siblings[:16]
            if len(siblings) > 16:
                shown.append({'remaining_outcomes': len(siblings) - 16})
            item['siblings'] = packed(shown)
        metadata = sum(len(packed(item).encode('utf-8')) for item in problems)
        samples = sum(len(item['sample'].encode('utf-8')) for item in problems)
        if (current['problem_count'] + len(problems) > MAX_PROBLEMS
                or current['metadata_bytes'] + metadata > MAX_METADATA_BYTES
                or current['sample_bytes'] + samples > MAX_SAMPLE_BYTES):
            raise ReceiptBudgetFull('问题详情容量已满；已提交部分保留，剩余记录尚未接收，请导出后拆分来源')
        for item in problems:
            columns = ','.join(item)
            connection.execute(f'INSERT INTO bulk_receipt_problems (batch_id,{columns}) '
                               f'VALUES ({",".join("?" for _ in range(len(item) + 1))})',
                               (batch_id, *item.values()))
        connection.execute('''UPDATE bulk_receipts SET committed_record_seq=?,accepted_urls=accepted_urls+?,
            duplicate_urls=duplicate_urls+?,rejected_urls=rejected_urls+?,invalid_records=invalid_records+?,
            warning_records=warning_records+?,problem_count=problem_count+?,sample_bytes=sample_bytes+?,
            metadata_bytes=metadata_bytes+?,updated_at=? WHERE batch_id=?''',
                           (cursor, added, duplicates + data['pre_duplicates'], data['rejected'], data['invalid_records'],
                            data['warning_records'], len(problems), samples, metadata, time.time(), batch_id))

    def finish(self, batch_id, state):
        with self.bulk._connection() as connection:
            connection.execute('UPDATE bulk_receipts SET detail_state=?,updated_at=? WHERE batch_id=?',
                               (state, time.time(), batch_id))
            connection.execute('UPDATE bulk_receipt_submissions SET state=? WHERE new_batch_id=?', (state, batch_id))

    def page_problems(self, batch_id, *, after_id=0, limit=100):
        if not self.exists(batch_id):
            return {'rows': [], 'next_id': None}
        limit = min(100, max(1, int(limit)))
        with self.bulk._connection() as connection:
            rows = connection.execute('SELECT * FROM bulk_receipt_problems WHERE batch_id=? AND id>? '
                                      'ORDER BY id LIMIT ?', (batch_id, int(after_id), limit + 1)).fetchall()
        items = [dict(row) for row in rows[:limit]]
        for item in items:
            item['siblings'] = json.loads(item['siblings'])
        return {'rows': items, 'next_id': items[-1]['id'] if len(rows) > limit else None}

    def read_problem(self, problem_id, *, batch_id=None, cancel=None):
        with self.bulk._connection() as connection:
            row = connection.execute('''SELECT p.*,b.source_path,b.encoding,r.source_sha256
                FROM bulk_receipt_problems p JOIN bulk_batches b ON p.batch_id=b.id
                JOIN bulk_receipts r ON r.batch_id=b.id WHERE p.id=? AND (? IS NULL OR p.batch_id=?)''',
                                     (problem_id, batch_id, batch_id)).fetchone()
        if row is None:
            raise ValueError('问题记录已移除或队列已恢复，请刷新')
        result = dict(row)
        try:
            if source_hash(Path(result['source_path']), cancel) != result['source_sha256']:
                raise ValueError('来源内容已改变，不能套用旧位置')
            raw = read_verified_fragment(result['source_path'], result['byte_start'], result['byte_end'],
                                         result['raw_sha256'])
            encoding = result['encoding']
            if encoding == 'utf-16' and result['byte_start']:
                with Path(result['source_path']).open('rb') as stream:
                    encoding = 'utf-16-be' if stream.read(2) == b'\xfe\xff' else 'utf-16-le'
            if encoding == 'utf-8-sig' and result['byte_start']:
                encoding = 'utf-8'
            result.update(source_state='verified', fragment=raw.decode(encoding, errors='replace'))
        except (OSError, ValueError) as exc:
            result.update(source_state='unavailable_or_changed', fragment=result['sample'], limitation=str(exc))
        return result

    def export_problems(self, batch_id, target, *, ids=(), cancel=None):
        target = Path(target).resolve()
        with self.bulk._connection() as connection:
            batch = connection.execute('SELECT source_path,name FROM bulk_batches WHERE id=?', (batch_id,)).fetchone()
        if batch is None:
            raise ValueError('批次不存在')
        protected = (Path(batch['source_path']).resolve(), self.bulk.path.resolve(), self.bulk.sources_dir.resolve(),
                     *(Path(str(self.bulk.path) + suffix).resolve() for suffix in ('-wal', '-shm', '-journal', '.bak')))
        if any(target == path or path in target.parents for path in protected):
            raise ValueError('不能覆盖来源、队列或受管来源目录')
        temporary = target.with_name(target.name + '.receipt-tmp')
        chosen = set(int(i) for i in ids)
        count = 0
        owned = False
        try:
            with temporary.open('x', encoding='utf-8', newline='\n') as output:
                owned = True
                after = 0
                while True:
                    page = self.page_problems(batch_id, after_id=after)
                    for item in page['rows']:
                        if cancel is not None and (cancel() if callable(cancel) else cancel.is_set()):
                            raise InterruptedError('已取消导出，原文件保留')
                        if chosen and item['id'] not in chosen:
                            continue
                        # Deliberate whitelist: no template, cookie/proxy config, or automatic source path.
                        value = {k: item[k] for k in ('id', 'record_seq', 'physical_start', 'physical_end',
                                 'byte_start', 'byte_end', 'raw_sha256', 'token_ordinal', 'disposition',
                                 'reason_code', 'reason', 'token', 'sample', 'truncated', 'siblings')}
                        value['source_name'] = batch['name']
                        output.write(packed(value) + '\n')
                        count += 1
                    if page['next_id'] is None:
                        break
                    after = page['next_id']
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, target)
            owned = False  # a later export may now create the same pathname; never remove its temporary file
        finally:
            if owned:
                temporary.unlink(missing_ok=True)
        return {'exported': count, 'path': str(target)}
