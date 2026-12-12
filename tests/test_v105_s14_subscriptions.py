"""v1.0.5 S14 tests: Subscriptions atomic import/export, idempotent dedupe, refresh state machine, keyword watch regex & durable persistence, 4-theme WCAG contrast."""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import threading
import time

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication, QLabel, QPushButton

from cozone.core import durable, settings as _settings
from cozone.core.keyword_watch import (
    KeywordWatch,
    KeywordWatchStore,
    check_keyword_watch,
    check_keyword_watches,
    validate_regex,
)
from cozone.core.netdisk_search_models import NetdiskHit, NetdiskSource
from cozone.core.subscriptions import SubscriptionStore
from cozone.gui.qthreads import FnWorker, wait_orphans
from cozone.gui.studio.page_subscriptions import (
    IMPORT_MAX_BYTES,
    SubscriptionsPage,
    atomic_write_export_text,
    commit_subscription_import,
    ensure_wcag_contrast,
    export_subscriptions_json,
    normalize_subscription_url,
    preflight_subscription_import,
    wcag_contrast_ratio,
)
from cozone.gui.studio.theme import STUDIO_THEMES, TOKENS, studio_theme
from tests import qt_helpers


@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


def _flush(app_inst: QApplication, ticks: int = 5) -> None:
    for _ in range(ticks):
        app_inst.processEvents()


class _FakeSettings:
    def proxy_for(self, _scope: str) -> str:
        return ""


class _FakeScheduler:
    def __init__(self) -> None:
        self.active_urls: set[str] = set()

    def find_active(self, url: str):
        return object() if url in self.active_urls else None


class _FakeHost(QObject):
    subscriptions_changed = Signal()
    library_changed = Signal()
    toast_requested = Signal(str)

    def __init__(self, store: SubscriptionStore, parent: QObject | None = None):
        super().__init__(parent)
        self.subs = store
        self.library = None
        self.s = _FakeSettings()
        self.sched = _FakeScheduler()
        self.toasts: list[str] = []
        self.update_calls: list[tuple[list[str] | None, bool]] = []
        self.toast_requested.connect(self.toasts.append)

    def run_subscriptions_update(self, keys: list[str] | None = None, *, auto: bool = False) -> int:
        self.update_calls.append((list(keys) if keys is not None else None, bool(auto)))
        targets = [s for s in list(self.subs) if (not keys or s.key in keys) and not s.paused]
        for s in targets:
            self.sched.active_urls.add(s.url)
        return len(targets)

    def admit_text(self, _line: str):
        return (1, 0, [])


def _make_page(tmp_path: Path, monkeypatch) -> tuple[_FakeHost, SubscriptionsPage]:
    monkeypatch.setattr(_settings, "app_dir", lambda: tmp_path)
    store = SubscriptionStore.load(tmp_path / "subscriptions.json")
    host = _FakeHost(store)
    page = SubscriptionsPage(host)
    return host, page


# ---------------------------------------------------------------------------
# 1. Atomic Export (owned temp-file + flush + os.fsync + os.replace)
# ---------------------------------------------------------------------------

def test_atomic_export_txt_and_json_use_owned_temp_fsync_and_replace(app, tmp_path: Path, monkeypatch):
    host, page = _make_page(tmp_path, monkeypatch)
    try:
        host.subs.add("https://space.bilibili.com/10001", name="创作者甲")
        host.subs.add("https://www.youtube.com/@DemoChan", name="DemoChan")

        fsync_calls: list[int] = []
        replace_calls: list[tuple[str, str]] = []
        real_fsync = os.fsync
        real_replace = os.replace

        def spy_fsync(fd: int):
            fsync_calls.append(fd)
            return real_fsync(fd)

        def spy_replace(src, dst):
            replace_calls.append((str(src), str(dst)))
            return real_replace(src, dst)

        monkeypatch.setattr(os, "fsync", spy_fsync)
        monkeypatch.setattr(os, "replace", spy_replace)

        txt_out = tmp_path / "exports" / "subs.txt"
        n_txt = page.export_to_file(txt_out)
        assert n_txt == 2
        assert txt_out.is_file()
        assert "https://space.bilibili.com/10001  # 创作者甲" in txt_out.read_text(encoding="utf-8")
        assert len(fsync_calls) >= 1
        assert len(replace_calls) == 1
        assert replace_calls[0][0] != replace_calls[0][1]
        assert list(txt_out.parent.glob("*.tmp")) == []

        json_out = tmp_path / "exports" / "subs.json"
        n_json = page.export_to_file(json_out, fmt="json")
        assert n_json == 2
        payload = json.loads(json_out.read_text(encoding="utf-8"))
        assert payload["schema"] == 1
        assert len(payload["subscriptions"]) == 2
        assert len(fsync_calls) >= 2
        assert len(replace_calls) == 2
        assert list(json_out.parent.glob("*.tmp")) == []
    finally:
        page.shutdown()
        page.deleteLater()
        _flush(app)


def test_atomic_export_preserves_existing_file_on_fsync_and_replace_errors(tmp_path: Path, monkeypatch):
    target = tmp_path / "subscriptions.txt"
    original = "# original untouched\nhttps://space.bilibili.com/999\n"
    target.write_text(original, encoding="utf-8")

    # Inject ENOSPC on os.fsync
    def fail_fsync(_fd: int):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "fsync", fail_fsync)
    with pytest.raises(OSError):
        atomic_write_export_text(target, "CORRUPT_NEW_DATA")
    assert target.read_text(encoding="utf-8") == original
    assert list(tmp_path.glob("*.tmp")) == []

    # Restore fsync, inject failure on os.replace
    monkeypatch.undo()

    def fail_replace(_src, _dst):
        raise OSError(errno.EIO, "Simulated replace failure")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError):
        atomic_write_export_text(target, "OTHER_NEW_DATA")
    assert target.read_text(encoding="utf-8") == original
    assert list(tmp_path.glob("*.tmp")) == []


def test_atomic_export_rejects_protected_path_overwrite(tmp_path: Path):
    protected = tmp_path / "subscriptions.json"
    protected.write_text('[{"url":"https://space.bilibili.com/1"}]', encoding="utf-8")
    with pytest.raises(OSError):
        atomic_write_export_text(protected, "overwrite attempt", protected_paths=[protected])
    assert protected.read_text(encoding="utf-8") == '[{"url":"https://space.bilibili.com/1"}]'
    assert list(tmp_path.glob("*.tmp")) == []


# ---------------------------------------------------------------------------
# 2. Import: Dry-Run Preflight, Normalized-URL Idempotent Dedupe, Full Rollback
# ---------------------------------------------------------------------------

def test_normalize_url_and_dry_run_preflight_idempotent_dedupe(tmp_path: Path):
    assert normalize_subscription_url("HTTP://SPACE.BILIBILI.COM/12345/?spm_id_from=333.999#top") == "http://space.bilibili.com/12345"

    store = SubscriptionStore.load(tmp_path / "subscriptions.json")
    store.add("https://space.bilibili.com/10001", name="已存在UP")

    txt = "\n".join([
        "# comment line",
        "https://space.bilibili.com/10001/  # already in store",
        "HTTP://SPACE.BILIBILI.COM/20002/?spm_id_from=333.1007  # 新UP甲",
        "https://space.bilibili.com/20002/dynamic  # same creator variant in file",
        "https://twitter.com/DemoArtist/?s=20  # 推特画师",
        "https://x.com/demoartist/  # duplicate cross-domain variant",
        "https://www.bilibili.com/video/BV1xx411c7mD  # single video invalid",
        "plain invalid line with no url",
    ])

    # Dry-run preflight must NOT mutate store
    report = preflight_subscription_import(txt, list(store), fmt="txt")
    assert report.parse_error == ""
    assert report.would_add == 2
    assert report.skipped_dup == 3
    assert report.invalid == 2
    assert len(store) == 1

    dry_res = commit_subscription_import(store, txt, fmt="txt", dry_run=True)
    assert dry_res.ok is True
    assert (dry_res.added, dry_res.skipped_dup, dry_res.invalid) == (2, 3, 2)
    assert len(store) == 1

    # First real commit
    res1 = commit_subscription_import(store, txt, fmt="txt", dry_run=False)
    assert res1.ok is True
    assert res1.rolled_back is False
    assert (res1.added, res1.skipped_dup, res1.invalid) == (2, 3, 2)
    assert len(store) == 3

    # Second commit of exact same input -> 100% idempotent
    res2 = commit_subscription_import(store, txt, fmt="txt", dry_run=False)
    assert res2.ok is True
    assert (res2.added, res2.skipped_dup, res2.invalid) == (0, 5, 2)
    assert len(store) == 3


def test_import_json_roundtrip_and_malformed_json_rejected(tmp_path: Path):
    src_store = SubscriptionStore.load(tmp_path / "src.json")
    s1, _ = src_store.add("https://space.bilibili.com/55555", name="测试UP")
    s1.interval_hours = 6
    s1.paused = True
    s1.images = True
    s1.videos = False
    src_store.add("https://www.youtube.com/@ChannelTwo", name="频道二")
    exported = export_subscriptions_json(list(src_store))

    dst_store = SubscriptionStore.load(tmp_path / "dst.json")
    res = commit_subscription_import(dst_store, exported, fmt="json")
    assert res.ok is True
    assert (res.added, res.skipped_dup, res.invalid) == (2, 0, 0)
    restored = dst_store.find("https://space.bilibili.com/55555")
    assert restored is not None
    assert restored.name == "测试UP"
    assert restored.interval_hours == 6
    assert restored.paused is True
    assert restored.images is True and restored.videos is False

    # Re-import JSON -> idempotent
    res_again = commit_subscription_import(dst_store, exported, fmt="json")
    assert res_again.ok is True
    assert (res_again.added, res_again.skipped_dup, res_again.invalid) == (0, 2, 0)

    # Malformed JSON -> clean error, zero mutation
    bad = commit_subscription_import(dst_store, "{not valid json", fmt="json")
    assert bad.ok is False
    assert bad.added == 0
    assert len(dst_store) == 2


def test_import_full_memory_rollback_on_readonly_and_save_failure(app, tmp_path: Path, monkeypatch):
    host, page = _make_page(tmp_path, monkeypatch)
    try:
        host.subs.add("https://space.bilibili.com/11111", name="保留项")
        initial_keys = [s.key for s in host.subs]
        txt_file = tmp_path / "batch.txt"
        txt_file.write_text(
            "https://space.bilibili.com/22222  # 新增A\nhttps://space.bilibili.com/33333  # 新增B\n",
            encoding="utf-8",
        )

        # Case 1: store is read_only locked
        host.subs.read_only = True
        r_ro = page.import_from_file(txt_file)
        assert r_ro.ok is False
        assert r_ro.rolled_back is True
        assert r_ro.added == 0
        assert [s.key for s in host.subs] == initial_keys
        host.subs.read_only = False

        # Case 2: store.save() returns False (e.g. disk full / write lock)
        def fail_save():
            host.subs.save_failed = "PermissionError: locked"
            return False

        monkeypatch.setattr(host.subs, "save", fail_save)
        r_fail = page.import_from_file(txt_file)
        assert r_fail.ok is False
        assert r_fail.rolled_back is True
        assert r_fail.added == 0
        assert [s.key for s in host.subs] == initial_keys
        assert any("回滚" in msg or "失败" in msg for msg in host.toasts)

        # Case 3: store.save() raises OSError
        def raise_save():
            raise OSError(errno.EACCES, "Read-only file system")

        monkeypatch.setattr(host.subs, "save", raise_save)
        r_exc = page.import_from_file(txt_file)
        assert r_exc.ok is False
        assert r_exc.rolled_back is True
        assert r_exc.added == 0
        assert [s.key for s in host.subs] == initial_keys
    finally:
        page.shutdown()
        page.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 3. Refresh State Machine: preserve last_success_at, list & drawer error, retry failed, worker teardown
# ---------------------------------------------------------------------------

def test_refresh_state_machine_preserves_last_success_at_and_shows_failure_in_list_and_drawer(
    app, tmp_path: Path, monkeypatch
):
    host, page = _make_page(tmp_path, monkeypatch)
    drawer_capture: list[tuple[str, object]] = []
    page.inspect_requested.connect(lambda title, w: drawer_capture.append((title, w)))
    try:
        sub, _ = host.subs.add("https://space.bilibili.com/77777", name="测试博主")
        t_ok = 1700000100.0
        t_fail = 1700003700.0

        # Step 1: Successful refresh records last_success_at
        host.subs.record_run(sub.url, new_files=3, when=t_ok, ok=True)
        page.refresh()
        assert page.last_success_at_for(sub) == pytest.approx(t_ok)
        assert page.refresh_state_for(sub) == "ok"

        # Step 2: Failed refresh updates last_run to t_fail, MUST preserve last_success_at == t_ok
        host.subs.record_run(
            sub.url,
            new_files=0,
            when=t_fail,
            ok=False,
            error_kind="rate_limited",
            error="HTTP 429 请求过于频繁",
        )
        page.refresh()
        assert sub.last_run == pytest.approx(t_fail)
        assert page.last_success_at_for(sub) == pytest.approx(t_ok)
        assert page.refresh_state_for(sub) == "failed"

        # Card (list) must display failure reason AND preserved last_success_at
        assert len(page._sub_cards) == 1
        card_texts = " ".join(lbl.text() for lbl in page._sub_cards[0].findChildren(QLabel))
        assert "HTTP 429 请求过于频繁" in card_texts
        assert "上次成功" in card_texts

        # Detail drawer must ALSO display failure reason AND preserved last_success_at
        page._open_sub_drawer(sub)
        assert len(drawer_capture) == 1
        _dtitle, dwidget = drawer_capture[-1]
        drawer_texts = " ".join(lbl.text() for lbl in dwidget.findChildren(QLabel))
        assert "HTTP 429 请求过于频繁" in drawer_texts
        assert "限流" in drawer_texts
        assert "上次成功" in drawer_texts
        dwidget.deleteLater()

        # Reloading a fresh page instance from disk MUST still preserve last_success_at == t_ok!
        page2 = SubscriptionsPage(host)
        try:
            assert page2.last_success_at_for(sub) == pytest.approx(t_ok)
        finally:
            page2.shutdown()
            page2.deleteLater()
    finally:
        page.shutdown()
        page.deleteLater()
        _flush(app)


def test_retry_failed_subscriptions_action_and_copy_compliance(app, tmp_path: Path, monkeypatch):
    host, page = _make_page(tmp_path, monkeypatch)
    try:
        s_ok, _ = host.subs.add("https://space.bilibili.com/101", name="正常博主")
        s_fail, _ = host.subs.add("https://space.bilibili.com/102", name="失败博主")
        s_paused_fail, _ = host.subs.add("https://space.bilibili.com/103", name="暂停失败博主")

        host.subs.record_run(s_ok.url, 1, when=1700000100.0, ok=True)
        host.subs.record_run(s_fail.url, 0, when=1700000200.0, ok=False, error_kind="transient", error="连接超时")
        host.subs.record_run(s_paused_fail.url, 0, when=1700000200.0, ok=False, error_kind="transient", error="超时")
        host.subs.set_paused([s_paused_fail.key], True)
        page.refresh()

        assert hasattr(page, "retry_failed_btn")
        assert page.retry_failed_btn.text() == "重试失败订阅"
        assert page.retry_failed_btn.isEnabled()

        n = page.retry_failed_subscriptions()
        assert n == 1
        assert host.update_calls[-1] == ([s_fail.key], False)
        assert page.refresh_state_for(s_fail) == "refreshing"
        assert page.refresh_state_for(s_ok) == "ok"

        # Once active task settles with success, poll reconciles cleanly
        host.sched.active_urls.clear()
        host.subs.record_run(s_fail.url, 2, when=1700000500.0, ok=True)
        page._poll_refresh_progress()
        assert page.refresh_state_for(s_fail) == "ok"
        assert page.last_success_at_for(s_fail) == pytest.approx(1700000500.0)
        assert not page.retry_failed_btn.isEnabled()
    finally:
        page.shutdown()
        page.deleteLater()
        _flush(app)


def test_shutdown_and_close_cancel_polling_workers_cleanly(app, tmp_path: Path, monkeypatch):
    host, page = _make_page(tmp_path, monkeypatch)
    started = threading.Event()
    release_gate = threading.Event()
    callback_after_close: list[str] = []

    def slow_check(_watch, _sources, **_kw):
        started.set()
        release_gate.wait(timeout=3.0)
        return (_watch, 0)

    monkeypatch.setattr("cozone.gui.studio.page_subscriptions.check_keyword_watch", slow_check)

    try:
        sub, _ = host.subs.add("https://space.bilibili.com/888", name="轮询测试")
        w_item, _ = page._kw_store.add_keyword("慢速关键词")
        page._update_one(sub.key)
        assert page._poll_timer.isActive()

        page._check_one_keyword(w_item)
        assert started.wait(timeout=2.0)
        assert len(page._kw_workers) == 1

        # Also track a custom poll worker
        poll_started = threading.Event()

        def slow_poll(stop):
            poll_started.set()
            while not stop():
                time.sleep(0.01)
            return "stopped"

        pw = FnWorker(slow_poll, abandon=True)
        pw.done.connect(lambda *_a: callback_after_close.append("poll"))
        page._poll_workers.append(pw)
        pw.start()
        assert poll_started.wait(timeout=2.0)

        # Closing widget triggers idempotent shutdown -> cancels workers & stops timer
        page.close()
        assert page._shut is True
        assert not page._poll_timer.isActive()
        assert page._kw_workers == []
        assert page._poll_workers == []

        # Second shutdown call is safe no-op
        page.shutdown()
        release_gate.set()
        assert wait_orphans(timeout_ms=3000) is True
        _flush(app, 6)
        assert callback_after_close == []
    finally:
        release_gate.set()
        page.deleteLater()
        _flush(app)


# ---------------------------------------------------------------------------
# 4. KeywordWatch: Malformed-Regex Isolation & Durable Atomic Persistence
# ---------------------------------------------------------------------------

def test_keyword_watch_malformed_regex_validation_and_safe_literal_fallback():
    bad = validate_regex("[abc")
    assert bad.valid is False
    assert bad.compiled is None
    assert bad.fallback_literal == "[abc"
    assert bad.error

    good = validate_regex(r"1080p|4K")
    assert good.valid is True
    assert good.compiled is not None
    assert good.error == ""

    src = NetdiskSource(id="ps", name="PS", kind="pansou_api", endpoint="http://127.0.0.1:8888/api/search", enabled=True)
    payload = {
        "code": 0,
        "data": {
            "merged_by_type": {
                "baidu": [
                    {"url": "https://pan.baidu.com/s/1literal", "password": "1111", "note": "合集 [abc 完整版"},
                    {"url": "https://pan.baidu.com/s/1other", "password": "2222", "note": "完全无关资源"},
                ],
            }
        },
    }
    fetcher = lambda u, **kw: (200, json.dumps(payload), u)

    # Malformed keyword regex via use_regex=True falls back safely to literal match
    w_bad_kw = KeywordWatch(id="kw_bad1", keyword="[abc", use_regex=True)
    u1, n1 = check_keyword_watch(w_bad_kw, [src], fetcher=fetcher, now=1700001000.0)
    assert n1 == 1
    assert u1.new_hits[0]["url"] == "https://pan.baidu.com/s/1literal"
    assert "正则" in u1.last_error

    # Malformed inline re:[abc syntax never raises re.error
    w_bad_inline = KeywordWatch(id="kw_bad2", keyword="re:[abc")
    u2, n2 = check_keyword_watch(w_bad_inline, [src], fetcher=fetcher, now=1700001000.0)
    assert n2 == 1
    assert "正则" in u2.last_error

    # Malformed title_regex & exclude_regex never raise and isolate cleanly
    w_bad_filters = KeywordWatch(id="kw_bad3", keyword="合集", title_regex="[abc", exclude_regex="(unclosed")
    u3, n3 = check_keyword_watch(w_bad_filters, [src], fetcher=fetcher, now=1700001000.0)
    assert n3 == 1
    assert "正则" in u3.last_error


def test_keyword_watch_batch_pass_bad_regex_never_aborts_healthy_watches():
    src = NetdiskSource(id="ps", name="PS", kind="pansou_api", endpoint="http://127.0.0.1:8888/api/search", enabled=True)
    payload = {
        "code": 0,
        "data": {
            "merged_by_type": {
                "ctfile": [
                    {"url": "https://url84.ctfile.com/f/1-2-3", "password": "free", "note": "纪录片 4K 修复版"},
                    {"url": "https://url84.ctfile.com/f/4-5-6", "password": "free", "note": "普通标清版"},
                ],
            }
        },
    }
    fetcher = lambda u, **kw: (200, json.dumps(payload), u)

    w_bad = KeywordWatch(id="bad", keyword="[unclosed", use_regex=True)
    w_good_re = KeywordWatch(id="good_re", keyword="纪录片", title_regex=r"4K|2160p")
    w_good_lit = KeywordWatch(id="good_lit", keyword="普通")

    results = check_keyword_watches([w_bad, w_good_re, w_good_lit], [src], fetcher=fetcher, now=1700002000.0)
    assert len(results) == 3
    by_id = {w.id: (w, cnt) for w, cnt in results}
    assert "正则" in by_id["bad"][0].last_error
    assert by_id["good_re"][1] == 1
    assert by_id["good_re"][0].last_error == ""
    assert by_id["good_lit"][1] == 2
    assert by_id["good_lit"][0].last_error == ""


def test_keyword_watch_store_durable_atomic_write_and_backup_recovery(tmp_path: Path, monkeypatch):
    store = KeywordWatchStore(tmp_path)
    atomic_calls: list[Path] = []
    real_atomic = durable.atomic_write_text

    def spy_atomic(path, text, **kw):
        atomic_calls.append(Path(path))
        return real_atomic(path, text, **kw)

    monkeypatch.setattr(durable, "atomic_write_text", spy_atomic)

    w1, created1 = store.add_keyword("第一词", title_regex=r"4K")
    assert created1 is True
    assert atomic_calls and atomic_calls[-1] == store.path

    # Second write creates .bak of the first good state
    w2, created2 = store.add_keyword("第二词")
    assert created2 is True
    assert durable.bak_path(store.path).is_file()

    # Simulate write error -> existing file stays intact
    def fail_atomic(path, text, **kw):
        raise OSError(errno.ENOSPC, "Disk full")

    monkeypatch.setattr(durable, "atomic_write_text", fail_atomic)
    assert store.save([w1]) is False
    assert len(store.load()) == 2
    assert store.last_save_error

    # Corrupt primary JSON -> durable.read_json recovers from .bak automatically!
    monkeypatch.setattr(durable, "atomic_write_text", real_atomic)
    store.path.write_text("{corrupt truncated json", encoding="utf-8")
    recovered = store.load()
    assert len(recovered) >= 1
    assert any(w.keyword == "第一词" for w in recovered)


# ---------------------------------------------------------------------------
# 5. 4-Theme Binding, WCAG Contrast >= 4.5:1 & 940x620 Responsive Layout
# ---------------------------------------------------------------------------

def test_subscriptions_page_4_theme_wcag_contrast_and_940x620_layout(app, tmp_path: Path, monkeypatch):
    host, page = _make_page(tmp_path, monkeypatch)
    drawer_widgets = []
    page.inspect_requested.connect(lambda _title, w: drawer_widgets.append(w))
    try:
        sub, _ = host.subs.add("https://space.bilibili.com/424242", name="主题校验创作者")
        host.subs.record_run(sub.url, 1, when=1700000100.0, ok=True)
        page.refresh()
        host.subs.record_run(sub.url, 0, when=1700000900.0, ok=False, error_kind="need_login", error="登录状态已过期")
        page.refresh()

        assert hasattr(page, "apply_theme") and callable(page.apply_theme)

        page.resize(940, 620)
        page.show()
        _flush(app)

        # Open drawer before switching themes so apply_theme updates it live too
        page._open_sub_drawer(sub)
        assert drawer_widgets
        dw = drawer_widgets[-1]
        dw.resize(380, 560)
        dw.show()
        _flush(app)
        drawer_err = dw.findChild(QLabel, "subDrawerErrorLabel")
        assert drawer_err is not None

        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=app)
            _flush(app)
            t = TOKENS[theme_name]
            assert wcag_contrast_ratio(t["text"], t["bg"]) >= 4.5
            assert wcag_contrast_ratio(t["text"], t["card"]) >= 4.5
            assert wcag_contrast_ratio(t["muted"], t["card"]) >= 4.5
            err_fg = ensure_wcag_contrast(t["err"], t["err_bg"], 4.5)
            assert wcag_contrast_ratio(err_fg, t["err_bg"]) >= 4.5, f"{theme_name} err contrast failed"
            assert err_fg in drawer_err.styleSheet()
            assert page.width() == 940 and page.height() == 620
            assert page.add_edit.width() >= 180
            assert page.retry_failed_btn.isVisible()

        # Keywords view also fits 940x620 cleanly
        page.mode_seg.set_current("keywords", emit=True)
        _flush(app)
        assert page.mode_stack.currentIndex() == 1
        assert page.kw_add_edit.width() >= 180

        dw.close()
        dw.deleteLater()
    finally:
        studio_theme.apply("obsidian", app=app)
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush(app)


def test_ui_import_export_dialogs_oversize_guard_and_keyword_regex_ui(app, tmp_path: Path, monkeypatch):
    from PySide6.QtWidgets import QFileDialog

    host, page = _make_page(tmp_path, monkeypatch)
    try:
        host.subs.add("https://space.bilibili.com/90001", name="甲")
        exp_txt = tmp_path / "out.txt"
        exp_json = tmp_path / "out.json"

        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a, **_kw: (str(exp_txt), ""))
        page._export_txt()
        assert exp_txt.is_file() and "90001" in exp_txt.read_text(encoding="utf-8")

        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a, **_kw: (str(exp_json), ""))
        page._export_json()
        assert exp_json.is_file() and json.loads(exp_json.read_text(encoding="utf-8"))["schema"] == 1

        # Import via dialog shows exact (added, skipped_dup, invalid) toast feedback
        imp = tmp_path / "in.txt"
        imp.write_text(
            "https://space.bilibili.com/90001/\n"
            "https://space.bilibili.com/90002  # 乙\n"
            "bad-line\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_a, **_kw: (str(imp), ""))
        page._import_txt()
        assert any("新增 1 条" in t and "跳过重复 1 条" in t and "无效 1 条" in t for t in host.toasts)

        # Oversize import file rejected cleanly
        huge = tmp_path / "huge.txt"
        with open(huge, "wb") as fh:
            fh.truncate(IMPORT_MAX_BYTES + 1)
        r_big = page.import_from_file(huge)
        assert r_big.ok is False and "过大" in r_big.error

        # Invalid regex entered in keyword UI is rejected with toast, never crashes
        page.kw_regex_cb.setChecked(True)
        page.kw_add_edit.setText("[unclosed")
        page._add_keyword_watch()
        assert page._kw_store.load() == ()
        assert any("无效正则表达式" in t for t in host.toasts)

        # Valid regex adds cleanly
        page.kw_add_edit.setText(r"纪录片.*4K")
        page._add_keyword_watch()
        loaded = page._kw_store.load()
        assert len(loaded) == 1 and loaded[0].use_regex is True
    finally:
        page.shutdown()
        page.deleteLater()
        _flush(app)


def test_record_refresh_result_lifecycle_preserves_last_success_across_partial_and_failed(
    app, tmp_path: Path, monkeypatch
):
    host, page = _make_page(tmp_path, monkeypatch)
    try:
        sub, _ = host.subs.add("https://space.bilibili.com/30303", name="生命周期测试")
        page.record_refresh_result(sub.key, ok=True, when=1700001000.0, new_files=2)
        assert page.last_success_at_for(sub) == pytest.approx(1700001000.0)
        assert page.refresh_state_for(sub) == "ok"

        page.record_refresh_result(
            sub.key,
            ok=True,
            partial=True,
            when=1700002000.0,
            error_kind="partial",
            error="1 个文件下载失败",
            new_files=1,
        )
        assert page.last_success_at_for(sub) == pytest.approx(1700001000.0)
        assert page.refresh_state_for(sub) == "partial"

        page.record_refresh_result(
            sub.key,
            ok=False,
            when=1700003000.0,
            error_kind="transient",
            error="网关 502",
        )
        assert page.last_success_at_for(sub) == pytest.approx(1700001000.0)
        assert page.refresh_state_for(sub) == "failed"
        assert "网关 502" in page.failure_reason_for(sub)

        page.record_refresh_result(sub.key, ok=True, when=1700004000.0, new_files=0)
        assert page.last_success_at_for(sub) == pytest.approx(1700004000.0)
        assert page.refresh_state_for(sub) == "ok"
        assert page.failure_reason_for(sub) == ""
    finally:
        page.shutdown()
        page.deleteLater()
        _flush(app)
