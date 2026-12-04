"""The main input retains failed source text; breaker notices do not claim a stale in-flight count."""
from test_bulk_input_integration import app, window, wait_until  # noqa: F401


def test_a_failed_large_paste_returns_the_original_text(app, window, monkeypatch):  # noqa: F811
    def source_changed(batch):
        raise ValueError("源文件已改变")

    monkeypatch.setattr(window._bulk_store, "_check_source", source_changed)
    text = "x" * 100 + " https://x.com/a/status/1"
    window.input.setPlainText(text)
    assert window._bulk_add_text(text, force=True)
    assert window.input.toPlainText() == text  # .19 does not clear before the receipt commits
    assert wait_until(app, lambda: window._bulk_dialog._import_worker is None)
    assert window.input.toPlainText() == text  # no duplicate restoration or lost prefix
    batch = window._bulk_store.list_batches()[0]
    assert batch["status"] == "failed" and batch['error'] == '源文件已改变'
    from pathlib import Path
    assert Path(batch['source_path']).read_text('utf-8') == text


def test_a_delayed_breaker_notice_does_not_repeat_its_obsolete_count(window):  # noqa: F811
    window._bulk_breaker_notice({"batch_id": "old", "name": "late", "platform": "instagram",
                                 "reason": "need_login", "pending": 99})
    assert "的后续链接已暂停" in window.notices.sticky and "99" not in window.notices.sticky
