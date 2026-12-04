"""Real old/new Qt input probe; no account, transport, engine or worker is permitted."""
# The source tree and three isolated profiles must be selected before importing Qt/product code.
# ruff: noqa: E402
from __future__ import annotations

from importlib import import_module
import json
import os
from pathlib import Path
import socket
import sys
import threading
import time
import traceback

TREE, DEST, WORK = map(Path, sys.argv[1:4])
HOST = Path(__file__).resolve().parents[2]
for name in ('APPDATA', 'LOCALAPPDATA', 'USERPROFILE'):
    folder = WORK / name.lower()
    folder.mkdir(parents=True, exist_ok=True)
    os.environ[name] = str(folder)
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
os.environ['PIP_NO_INDEX'] = '1'
os.environ['QT_QPA_FONTDIR'] = str(Path(os.environ.get('SystemRoot', 'C:/Windows')) / 'Fonts')
sys.path[:0] = [str(TREE), str(HOST)]

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from tests.qt_helpers import end_process
from tests.tools.archive_package import package_at

PACKAGE = package_at(TREE)
router = import_module(f'{PACKAGE}.core.router')
Settings = import_module(f'{PACKAGE}.core.settings').Settings
MainWindow = import_module(f'{PACKAGE}.gui.main_window').MainWindow
bt_notice = import_module(f'{PACKAGE}.gui.bt_notice')
mw_input = import_module(f'{PACKAGE}.gui.mw_input')

SHORT = 'https://t.cn/v019_pin'
TARGET = 'https://www.instagram.com/v019_pin/'
REJECTED = 'https://x.com/v019_pin/likes'
OTHER = 'https://x.com/v019_other/status/199999999'
MAGNET = 'magnet:?xt=urn:btih:' + 'c' * 40


def blocked(*args, **kwargs):
    raise AssertionError('input pin attempted actual network access')


socket.socket.connect = blocked
socket.create_connection = blocked
socket.getaddrinfo = blocked
QMessageBox.warning = lambda *a, **k: QMessageBox.Ok
APP = QApplication.instance() or QApplication([])
WINDOWS = []


def pump(predicate, seconds=3):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        APP.processEvents()
        if predicate():
            return True
        time.sleep(.005)
    return bool(predicate())


def window(tag):
    settings = Settings(out_dir=str(WORK / tag), restore_tasks=False, check_updates=False,
                        auto_update_kernel=False, health_probe=False, health_probe_scope='off', max_tasks=0)
    win = MainWindow(settings)
    WINDOWS.append(win)
    win.sched.set_paused(True)
    log = {'resolve': [], 'cookies': [], 'saved': 0}
    def cookie(platform):
        log['cookies'].append(platform)
        return None
    def save():
        log['saved'] += 1
    win.s.cookie_spec = cookie
    win._save_input_choices = save
    win.notify = lambda *a, **k: None
    win._tray_message = lambda *a, **k: None
    return win, log


def state(win, log):
    return dict(resolve=list(log['resolve']), cookies=list(log['cookies']), saved=log['saved'],
                input=win.input.toPlainText(),
                tasks=[dict(url=t.spec.url, platform=t.spec.platform, kind=t.spec.kind,
                            cookies=t.spec.cookies, max_items=t.spec.options.max_items)
                       for t in win.sched.tasks.values()])


def resolver_for(log):
    def resolve(url, proxy=None, **kwargs):
        log['resolve'].append(url)
        return TARGET
    router.resolve_short = resolve


def receipt(win):
    controller = getattr(win, '_input_control', None)
    if controller is None or controller.receipt is None:
        return None
    value = controller.receipt
    actual = set(win.sched.tasks)
    return dict(statuses=[i.status for i in value.items],
                urls=[i.url for i in value.items],
                lines=[list(i.source.physical_lines) if i.source.physical_lines else None for i in value.items],
                task_count=len(value.task_ids),
                actual_ids_match=set(value.task_ids) == actual,
                item_ids_match={i.task_id for i in value.items if i.task_id} == actual,
                counts=value.counts)


def run():
    result = {}
    win, log = window('preview')
    resolver_for(log)
    win.input.setPlainText(SHORT)
    win._preview_links()
    QTest.qWait(1500)  # covers the released 150ms debounce + 600ms short timer and its worker delivery
    result['preview'] = dict(state(win, log), unresolved='目标尚未解析' in win._preview_full,
                             routes=[(r.url, r.platform.value, r.kind.value, r.key())
                                     for r in map(router.safe_classify, router.extract_urls(SHORT))])

    win, log = window('explicit')
    resolver_for(log)
    win.input.setPlainText(SHORT)
    win._preview_links()
    before = state(win, log)
    win._resolve_preview_shorts()  # explicitly invoked action in both releases
    assert pump(lambda: SHORT in win._short_cache_dict())
    resolved = state(win, log)
    win._add_tasks()
    assert pump(lambda: len(win.sched.tasks) == 1)
    result['explicit'] = dict(before=before, resolved=resolved, started=state(win, log))

    win, log = window('mixed')
    resolver_for(log)
    win.input.setPlainText(REJECTED + '\n' + TARGET + '\n' + TARGET)
    win._preview_links()
    win._add_tasks()
    result['receipt'] = dict(common=state(win, log), receipt=receipt(win))

    # Start and edit while a resolver is blocked. The old release directly admitted a source-short
    # spec; v019 must let the old preparation finish without owning the new editor or preferences.
    win, log = window('late')
    gate, entered = threading.Event(), threading.Event()
    def blocked_resolve(url, proxy=None, **kwargs):
        log['resolve'].append(url)
        entered.set()
        gate.wait(3)
        return TARGET
    router.resolve_short = blocked_resolve
    win.input.setPlainText(SHORT)
    win._add_tasks()
    if getattr(win, '_input_control', None) is not None:
        assert pump(entered.is_set)
    win.input.setPlainText(OTHER)
    gate.set()
    QTest.qWait(120)
    result['late'] = state(win, log)

    win, log = window('bt')
    root_probes, questions, notices = [], [], []
    mw_input.root_available = lambda path: root_probes.append('bt-root') or False
    QMessageBox.question = lambda parent, title, *a, **k: questions.append(title) or QMessageBox.No
    bt_notice.ask_notice = lambda *a: notices.append('notice') or bt_notice.GO
    win.input.setPlainText(MAGNET)
    win._add_tasks()
    result['bt_local_wait'] = dict(state(win, log), root_probes=root_probes, questions=questions, notices=notices,
                                   roots_match=all(t.spec.out_dir == win.s.bt_root() for t in win.sched.tasks.values()))
    return result


if __name__ == '__main__':
    code = 1
    try:
        data = run()
        DEST.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
        code = 0
    except BaseException:
        traceback.print_exc()
    finally:
        for win in WINDOWS:
            win._shutdown()
            win.hide()
            win.deleteLater()
        sys.stdout.flush()
        sys.stderr.flush()
        end_process(code)
