"""Brief-named old input issues: genuine input/Qt/settings paths, separate from new v0.19 behavior."""
import pytest
from PySide6.QtCore import QMimeData, QUrl

from cozone.core import torrent_meta as TM
from cozone.core.settings import Settings
from cozone.gui import mw_input as MI
from cozone.gui.bulk_input import goes_to_bulk
from cozone.gui.main_window import MainWindow
from tests import qt_helpers
from test_v017_input import _drop

IG = "https://www.instagram.com/fixture_input/"


@pytest.fixture
def bt_open():
    """v0.44: the torrent-drop contract predates the retirement; opt this test back into the open gate."""
    from cozone.core import bt_policy

    bt_policy.override_bt_enabled(True)
    yield
    bt_policy.override_bt_enabled(None)


@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture
def win(app, fresh_appdata, og_tmp, monkeypatch):
    settings = Settings(out_dir=str(og_tmp / "downloads"), restore_tasks=False, check_updates=False,
                        auto_update_kernel=False, health_probe=False, health_probe_scope="off", max_tasks=0)
    settings.save()
    window = MainWindow(settings)
    window.sched.set_paused(True)
    messages = []
    monkeypatch.setattr(window, "notify", lambda text, **kwargs: messages.append(text))
    window.test_messages = messages
    yield window
    window._shutdown()
    window.hide()
    window.deleteLater()


@pytest.mark.parametrize("mime_kind", ["text-and-urls", "urls-only", "existing"])
def test_input3_real_window_drop_feedback_matches_actual_insertion(win, mime_kind):
    mime = QMimeData()
    mime.setUrls([QUrl(IG)])
    if mime_kind == "text-and-urls":
        mime.setText(IG)
    if mime_kind == "existing":
        win.input.setPlainText(IG)
    _drop(win, mime)
    assert win.input.toPlainText().splitlines() == [IG]
    if mime_kind == "existing":
        # (v0.26.2 wording: the per-link duplicate notice carries 已经; the final drop summary counts only
        # newly inserted web links, so the duplicate fact is asserted over the whole feedback sequence.)
        assert any(word in text for text in win.test_messages for word in ("重复", "已经", "已有")), win.test_messages
    else:
        assert "已添加 1 个网页链接" in win.test_messages[-1]
        assert not any("重复" in text for text in win.test_messages)


@pytest.mark.parametrize("text", [IG + " " * (65536 - len(IG)), IG + " " * (65537 - len(IG)),
                                 IG + "\n" * 250 + "😀" * 33000])
def test_input4_preview_and_explicit_start_share_the_same_bulk_boundary(win, monkeypatch, text):
    win.input.setPlainText(text)
    win._preview_links()
    preview_bulk = "批量" in win._preview_full
    invoked = []
    monkeypatch.setattr(win, "_bulk_add_text", lambda *args, **kwargs: invoked.append(args[0]) or True)
    win._add_tasks()
    assert preview_bulk == bool(invoked) == goes_to_bulk(text)


@pytest.mark.parametrize("clear_by", ["clear", "start"])
def test_input8_user_copying_same_link_after_input_consumed_is_accepted(win, monkeypatch, clear_by):
    class Clipboard:
        def text(self):
            return IG

        def ownsClipboard(self):  # noqa: N802
            return False

    monkeypatch.setattr(MI.QGuiApplication, "clipboard", lambda: Clipboard())
    win.s.watch_clipboard = True
    win._on_clipboard()
    assert win.input.toPlainText().splitlines() == [IG]
    if clear_by == "clear":
        win.input.clear()
    else:
        win._add_tasks()
    assert not win.input.toPlainText()
    win._on_clipboard()
    assert win.input.toPlainText().splitlines() == [IG]
    win._on_clipboard()
    assert win.input.toPlainText().splitlines() == [IG]


def test_input10_successful_explicit_bulk_acceptance_saves_actual_input_choices(win, monkeypatch):
    win.cb_img.setChecked(True)
    win.cb_vid.setChecked(False)
    win.cb_captions.setChecked(not win.s.captions)
    win.max_items.setValue(7)
    expected_captions = win.cb_captions.isChecked()
    def accepted(*args, **kwargs):
        win._input_bulk_receipt(dict(intent_id=kwargs.get('intent_id'), receipt_id='fixture',
                                    state='complete', accepted=200))
        win.input.clear()
        return True
    monkeypatch.setattr(win, "_bulk_add_text", accepted)
    win.input.setPlainText("\n".join(f"https://www.instagram.com/bulk_pref_{i}/" for i in range(200)))
    win._add_tasks()
    saved = Settings.load()
    assert (saved.images, saved.videos, saved.captions, saved.default_max_items) == (True, False, expected_captions, 7)


@pytest.mark.parametrize("with_url", [False, True])
def test_input11_one_multi_torrent_drop_is_one_editor_undo(bt_open, win, og_tmp, with_url):
    paths = []
    for n in range(2):
        path = og_tmp / f"synthetic-{n}.torrent"
        path.write_bytes(TM.bencode({b"info": {b"name": f"fixture-{n}".encode(), b"piece length": 16384,
                                             b"length": 1000 + n, b"pieces": b"\0" * 20}}))
        paths.append(QUrl.fromLocalFile(str(path)))
    mime = QMimeData()
    mime.setUrls(paths + ([QUrl(IG)] if with_url else []))
    before = win.input.toPlainText()
    _drop(win, mime)
    assert win.input.toPlainText().count("magnet:?") == 2
    if with_url:
        assert IG in win.input.toPlainText()
    win.input.undo()
    assert win.input.toPlainText() == before
