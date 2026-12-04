"""Same offline JSON driver on an archived v0.17 tree and the candidate. No product code is an oracle.

Arguments and isolation match v016_pin_probe. Its unchanged event/roundtrip probes are reused as
drivers, never as expected results; each side executes the selected tree's implementation.
"""
from __future__ import annotations

import builtins
import json
import os
from pathlib import Path
import runpy
import sys

HERE = Path(__file__).resolve().parent
BASE = runpy.run_path(str(HERE / 'v016_pin_probe.py'), run_name='_v018_base')
TREE, PIN, SRC, DST, SCRATCH = sys.argv[1:6]

from archive_package import scoped_import_for  # noqa: E402

__builtins__ = {**vars(builtins), '__import__': scoped_import_for(TREE)}
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
os.environ['QT_QPA_FONTDIR'] = str(Path(os.environ.get('WINDIR', 'C:/Windows')) / 'Fonts')
plain = BASE['plain']
T0 = BASE['T0']


def registry(data):
    from dataclasses import asdict
    from cozone.core import platforms as P
    from cozone.gui import theme
    return {'registry': [asdict(p) for p in P.REGISTRY], 'semantic': theme.SEMANTIC_COLORS,
            'tokens': {m: {k: v for k, v in t.items() if k.startswith('platform:')}
                       for m, t in theme.TOKENS.items()}}


def routes(data):
    from cozone.core import subscriptions
    result = BASE['pin_routes'](data)
    for url, row in result['links'].items():
        try:
            row['sub_key'] = subscriptions.sub_key(url)
        except Exception as exc:
            row['sub_key'] = {'error': type(exc).__name__}
    return result


def folders(data):
    from cozone.core import relocate, userdata
    from cozone.core.library import derive_meta
    root = Path(SCRATCH) / 'dl'
    for rel in data['paths']:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
    return {rel: {'meta': derive_meta(root / rel, root),
                  'platform': relocate.platform_of(str((root / rel).parent), root=str(root)),
                  'top': rel.split('/')[0] in userdata.PLATFORM_DIRS} for rel in data['paths']}


def short_hops(data):
    import requests
    from cozone.core import router
    records = {}
    for case in data['cases']:
        calls = []
        edges = dict(case['edges'])

        class Response:
            status_code = 302
            text = ''
            def __init__(self, url, edges=edges):
                self.url = url
                self.headers = {'Location': edges[url]} if url in edges else {}
            def close(self):
                pass
            def iter_content(self, chunk_size=4096):
                yield b''

        def get(url, calls=calls, edges=edges, response_type=Response, **kw):
            # Emulate the real requests redirect contract for the older auto-following resolver.
            seen = set()
            while True:
                calls.append(url)
                response = response_type(url)
                if not kw.get('allow_redirects', True) or url not in edges or url in seen:
                    return response
                seen.add(url)
                url = edges[url]

        requests.get = get
        try:
            value = router.resolve_short(case['url'])
            records[case['name']] = {'value': value, 'calls': calls}
        except Exception as exc:
            records[case['name']] = {'error': type(exc).__name__, 'calls': calls}
    return records


def wait_parser(data):
    import inspect
    from cozone.core.task_state import parse_rate_limit_wait
    has_platform = 'platform' in inspect.signature(parse_rate_limit_wait).parameters
    return {p: [parse_rate_limit_wait(line, **({'platform': p} if has_platform else {}))
                for line in data['lines']] for p in data['platforms']}


def state(data):
    import inspect
    S = BASE['_no_loop']()
    out = {}
    for source in ('missing', 'locked', 'none'):
        s = S.Scheduler(lambda: (0, {}), lambda st: None)
        s.clock = lambda: T0
        kw = {'source': source} if 'source' in inspect.signature(s.import_waits).parameters else {}
        s.import_waits({}, **kw)
        out[source] = dict(s.cooldown_until)
        s.shutdown()
    s = S.Scheduler(lambda: (0, {}), lambda st: None)
    s.clock = lambda: T0
    s.cooldown_until['instagram'] = T0 + 600
    if hasattr(s, 'site_cooldown'):
        s.site_cooldown['a.example'] = T0 + 120
    out['export'] = s.export_waits()
    s.shutdown()
    return out


def subscriptions(data):
    from cozone.core.subscriptions import SubscriptionStore
    path = Path(SCRATCH) / 'subscriptions.json'
    store = SubscriptionStore.load(path)
    store.add('https://x.com/alice')
    store.add('https://x.com/bob')
    doc = json.loads(path.read_text('utf-8'))
    for row in doc:
        row['added'] = bool(row.get('added'))
    before = path.read_bytes()
    # Read-only seam is absent in v0.17: the driver observes that difference explicitly.
    store.read_only = True
    store.add('https://x.com/charlie')
    saved = store.save()
    return {'rows': doc, 'backup': path.with_suffix('.json.bak').exists(),
            'read_only_unchanged': path.read_bytes() == before, 'save_result': saved,
            'count': len(store.items)}


def bulk_schema(data):
    from cozone.core.bulk_queue import BulkQueue
    import sqlite3
    path = Path(SCRATCH) / 'bulk.sqlite3'
    q = BulkQueue(path)
    q.import_text('https://x.com/alice/status/1\nhttps://x.com/alice/status/2')
    result = BASE['_bulk_view'](q)
    q.close()
    with sqlite3.connect(path) as c:
        tables = c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'bulk_%'").fetchall()
        result['schema'] = {r[0]: [col[1] for col in c.execute(f'PRAGMA table_info({r[0]})')] for r in tables}
    result['files'] = sorted(p.name for p in path.parent.iterdir() if p.name.startswith('bulk'))
    return result


def no_kernel_update(data):
    import inspect
    S = BASE['_no_loop']()
    s = S.Scheduler(lambda: (0, {}), lambda st: None)
    s.clock = lambda: T0
    s.check_updates = lambda: True
    s.last_update_time = lambda: 0
    has_platform = 'platform' in inspect.signature(s._may_auto_update).parameters
    result = {p: s._may_auto_update(T0, p) if has_platform else s._may_auto_update(T0)
              for p in data['platforms']}
    s.shutdown()
    return result


def worker_guard(data):
    import io
    import cozone.engines as engines
    from cozone.core import router, worker
    from cozone.core.events import Emitter
    from cozone.core.models import TaskSpec
    seen = []

    class Engine:
        def run(self, spec, em):
            seen.append([spec.platform, spec.url])

    engines.get_engine = lambda p: Engine()
    worker._find_ffmpeg = lambda spec: None
    router.resolve_short = worker.resolve_short = lambda *a, **kw: data['target']
    buf = io.StringIO()
    worker.run_worker(TaskSpec(data['source'], 'douyin', 'short', str(Path(SCRATCH) / 'dl')), Emitter(buf))
    events = BASE['_events'](buf)
    return {'engine': seen, 'error': next((e['msg'] for e in events if e.get('t') == 'error'), '')}


def unknown_pages(data):
    from cozone.core import router
    return {url: router.page_refusal(url) if hasattr(router, 'page_refusal') else '' for url in data['links']}


def x_unknown_engine(data):
    from cozone.engines import x_engine
    from cozone.core.events import Emitter
    from cozone.core.models import TaskSpec
    out = {}
    for url in data['links']:
        calls = []
        x_engine.run_gallery_dl = lambda *a, calls=calls, **kw: calls.append(1) or 0
        error = ''
        try:
            x_engine.XEngine().run(TaskSpec(url, 'x', 'unknown', str(Path(SCRATCH) / 'dl'),
                                           cookies={'synthetic': True}), Emitter())
        except Exception as exc:
            error = str(exc)
        out[url] = {'calls': len(calls), 'error': error}
    return out


def settings_write(data):
    result = BASE['pin_settings_write'](data)
    result['file'] = json.dumps(plain(json.loads(result['file'])), ensure_ascii=False)
    return result


def observations(data):
    from cozone.core import run_summary, task_display
    from cozone.core.models import TaskSpec
    from cozone.core.task_state import DONE, FAILED, RUNNING, TaskState
    out = {'retry': {}, 'summary': {}}
    for reason in ('', 'private', 'deleted', 'other'):
        state = TaskState(TaskSpec('https://public.example/post/1', 'sites', 'single', SCRATCH))
        state.status, state.error_kind, state.error_reason = FAILED, 'permanent', reason
        key = task_display.retry_skip(state, False)
        out['retry'][reason] = {'key': key, 'label': task_display.RETRY_SKIP_LABELS.get(key),
                                'retryable': task_display.retryable(state, False)}
    for finished in (False, True):
        state = TaskState(TaskSpec('https://x.com/alice/status/1', 'x', 'single', SCRATCH))
        state.status, state.started = RUNNING, 1
        tracker = run_summary.RunTracker(since=0, quiet=0)
        tracker.observe(1, [state])
        if finished:
            state.status, state.ok = DONE, 2
            if hasattr(tracker, 'remember'):
                tracker.remember([state])
        summary = tracker.observe(2, [])
        out['summary'][str(finished)] = {'total': summary.total, 'counts': summary.counts,
                                        'needs': summary.needs, 'new_files': summary.new_files}
    return out


def paste(data):
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QGuiApplication, QTextCursor
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from cozone.gui.bulk_input import LinkInput
    app = QApplication.instance() or QApplication([])
    box = LinkInput()
    out = {}
    for text in data['texts']:
        box.setPlainText('before\n')
        cursor = box.textCursor()
        cursor.movePosition(QTextCursor.End)
        box.setTextCursor(cursor)
        QGuiApplication.clipboard().setText(text)
        QTest.keyClick(box, Qt.Key_V, Qt.ControlModifier)
        app.processEvents()
        c = box.textCursor()
        result = {'text': box.toPlainText(), 'cursor': [c.blockNumber(), c.positionInBlock(), c.atEnd()]}
        box.undo()
        result['undo'] = box.toPlainText()
        out[text] = result
    return out


def paste_identity(data):
    from PySide6.QtWidgets import QApplication
    from cozone.core.router import classify
    from cozone.gui.bulk_input import LinkInput
    _app = QApplication.instance() or QApplication([])
    out = []
    for first, second in data['pairs']:
        box = LinkInput()
        one, two = box.paste_at_end(first), box.paste_at_end(second)
        out.append({'text': box.toPlainText(), 'first': [one.links, one.dup], 'second': [two.links, two.dup],
                    'keys': [classify(first).key(), classify(second).key()]})
        box.close()
    return out


def notices(data):
    from PySide6.QtWidgets import QApplication
    from cozone.gui.notice_bar import NoticeBar
    _app = QApplication.instance() or QApplication([])
    path = Path(SCRATCH) / 'notices.json'
    bar = NoticeBar()
    bar.clock = lambda: T0
    bar.attach_store(path)
    for i in range(25):
        bar.push(f'fixture {i}', key=f'fixture:{i}', timeout_ms=1000)
    bar.flush()
    doc = json.loads(path.read_text('utf-8'))
    restored = NoticeBar()
    restored.clock = lambda: T0
    restored.attach_store(path)
    return {'file': doc, 'unread': restored.unread(), 'lines': restored.all_lines()}


PINS = dict(BASE['PINS'], registry18=registry, routes18=routes, folders=folders, short_hops=short_hops,
            wait_parser=wait_parser, state18=state, subscriptions18=subscriptions, bulk_schema=bulk_schema,
            no_kernel_update=no_kernel_update, paste=paste, notices=notices)
PINS.update(worker_guard=worker_guard, unknown_pages=unknown_pages)
PINS['x_unknown_engine'] = x_unknown_engine
PINS['settings_write'] = settings_write
PINS['observations'] = observations
PINS['paste_identity'] = paste_identity

if __name__ == '__main__':
    import logging
    logging.disable(logging.CRITICAL)
    with open(SRC, encoding='utf-8') as f:
        result = PINS[PIN](json.load(f))
    with open(DST, 'w', encoding='utf-8') as f:
        normalized = plain(result)
        if PIN in ('bulk_make', 'bulk_touch'):
            normalized['path'] = result['path']  # the next isolated probe must be able to open this temporary DB
        json.dump(normalized, f, ensure_ascii=False, sort_keys=True)
    print(f'@@PIN {PIN} done', flush=True)
    os._exit(0)
