"""Large-input handoff retains sites links on rejection and only replaces the box after ownership transfers."""
import pytest

from cozone.core import bulk_queue
from tests.test_v017_input import app as app, win as win, qt_helpers_wait


def links():
    return [f"https://x.com/user{i}" for i in range(248)] + ["https://other-g1.example/a", "https://other-g1.example/b"]


@pytest.mark.parametrize("accepts", [False, True])
def test_sites_links_are_kept_only_when_bulk_does_not_accept_them(win, monkeypatch, accepts):
    monkeypatch.setattr(bulk_queue, "SITES_IMPORT", accepts)
    w, calls = win, []
    text = "\n".join(links())
    w.input.setPlainText(text)

    original = w._bulk_add_text
    def take(text, *, force=False, start_when_ready=False, intent_id=None, source_text=None, remaining_text=''):
        calls.append((text, force, start_when_ready, intent_id, source_text, remaining_text))
        return original(text, force=force, start_when_ready=start_when_ready, intent_id=intent_id,
                        source_text=source_text, remaining_text=remaining_text)

    monkeypatch.setattr(w, "_bulk_add_text", take)
    monkeypatch.setattr(w, '_bulk_approve', lambda batch: False)  # admission proof, no real worker/website
    w._add_tasks()
    assert calls[0][1] is True
    assert calls[0][0].splitlines() == (links() if accepts else links()[:-2])
    assert calls[0][2] is True and calls[0][3] == w._input_controller_obj().receipt.intent_id
    assert w.input.toPlainText() == text, 'asynchronous ownership is not completion'
    assert qt_helpers_wait(lambda: w._bulk_dialog._import_worker is None
                           and w._input_controller_obj().receipt.state == 'complete')
    expected = '' if accepts else '\n' * 248 + '\n'.join(links()[-2:])
    assert w.input.toPlainText() == expected
    if not accepts:
        assert calls[0][4:] == (text, expected)
    (batch,) = w._bulk_store.list_batches()
    assert batch['accepted'] == (250 if accepts else 248) and batch['status'] == 'paused'
    urls = [row['url'] for row in w._bulk_store.page_items(batch['id'], limit=300)]
    assert urls == (links() if accepts else links()[:-2])
    assert not w.sched.tasks


def test_a_busy_bulk_import_keeps_every_link(win, monkeypatch):
    monkeypatch.setattr(bulk_queue, "SITES_IMPORT", False)
    text = "\n".join(links())
    win.input.setPlainText(text)
    # This API's True means the bulk path handled the click, even if a busy import did not take ownership.
    monkeypatch.setattr(win, "_bulk_add_text", lambda *a, **k: True)
    win._add_tasks()
    assert win.input.toPlainText() == text


def test_disabled_sites_bulk_with_no_builtin_links_keeps_all_source_without_import_or_preference_write(win, monkeypatch):
    monkeypatch.setattr(bulk_queue, 'SITES_IMPORT', False)
    text = '原始说明\n' + '\n'.join(f'https://unaccepted-g1.example/post/{i}' for i in range(210))
    monkeypatch.setattr(win, '_bulk_add_text', lambda *a, **kw: pytest.fail('no built-in URL can be handed off'))
    monkeypatch.setattr(win, '_save_input_choices', lambda: pytest.fail('nothing admitted must not save choices'))
    win.input.setPlainText(text)
    win._add_tasks()
    receipt = win._input_controller_obj().receipt
    assert win.input.toPlainText() == text and not win.sched.tasks
    assert receipt.state == 'not_received' and receipt.counts == {'accepted': 0, 'rejected': 210}


def test_the_big_text_path_is_not_parsed_on_the_gui_thread(win, monkeypatch):
    from cozone.gui import mw_input

    text = "x" * 65_537
    win.input.setPlainText(text)
    calls = []
    monkeypatch.setattr(win, "_bulk_add_text", lambda t, **k: calls.append(t))
    monkeypatch.setattr(mw_input, "extract_urls", lambda *a: pytest.fail("big text parsed on GUI"))
    win._add_tasks()
    assert calls == [text]
