"""E1–E8: real Qt window, scheduler threads, worker processes and loopback HTTP.

No existing test function is called. Fixture builders only provide HTTP bytes and extractor metadata.
"""
from __future__ import annotations

import builtins
import json
import sys
import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication, QPushButton
from PySide6.QtTest import QTest

import site_server as SS
from cozone import __version__
from cozone.core import scheduler as S, sites
from cozone.core.models import TaskSpec
from cozone.core.settings import Settings, scheduler_state_file, subscriptions_file, tasks_file
from cozone.core.subscriptions import SubscriptionStore
from cozone.gui.main_window import MainWindow
from tests import qt_helpers
from tests.tools.fault_inject import hold_open
from test_niconico_engine import video as nico_video
from test_pinterest_engine import PIN, response as pin_response
from test_sites_engine import install_site

ROOT = Path(__file__).resolve().parents[1]


def pump(condition, timeout=15):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        QApplication.processEvents()
        if condition():
            return True
        time.sleep(.015)
    return bool(condition())


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture
def world(fresh_appdata, og_tmp, monkeypatch):
    sites._reset_for_tests()
    monkeypatch.delenv("PYTHONPATH", raising=False)
    with SS.SiteServer() as server:
        hosts = ("www.nicovideo.jp", "nvapi.nicovideo.jp", "www.pinterest.com", "cdn.example.test",
                 "slow.example", "fast.example", "gallery.example", "t.cn", "www.instagram.com")
        origins = {host: server.url(host, "/").rstrip("/") for host in hosts}
        config = og_tmp / "worker-http.json"
        network_attempts = og_tmp / "worker-network-attempts.txt"
        config.write_text(json.dumps({"origins": origins, "network_attempts": str(network_attempts)}), encoding="utf-8")
        monkeypatch.setenv("OG_V018_E2E_CONFIG", str(config))
        monkeypatch.setattr(S, "worker_command", lambda: ([sys.executable, "-I", "-X", "utf8",
                            str(ROOT / "tests/v018_e2e_worker.py")], str(ROOT)))
        monkeypatch.setattr(S, "net_reachable", lambda target: True)
        monkeypatch.setattr(MainWindow, "_tray_available", staticmethod(lambda: True))
        SS.rewrite_transport(monkeypatch, server, hosts)
        for host in ("slow.example", "fast.example", "gallery.example"):
            install_site(monkeypatch, [], prefix=f"https://{host}", category="v018fixture")
        made = []

        class World:
            def start(self, **changes):
                settings = Settings.load()
                settings.out_dir = str(og_tmp / "downloads")
                Path(settings.out_dir).mkdir(exist_ok=True)
                settings.restore_tasks = False
                settings.check_updates = settings.auto_update_kernel = False
                settings.min_free_gb, settings.auto_retry, settings.sub_auto_hours = 0, 0, 0
                settings.health_probe, settings.health_probe_scope = False, "off"
                settings.last_seen_version = __version__
                settings.max_tasks = 2
                for key in settings.limits:
                    settings.limits[key] = 1
                for key in ("niconico", "pinterest", "sites"):
                    settings.sleep[key] = 0
                for key, value in changes.items():
                    setattr(settings, key, value)
                window = MainWindow(settings)
                monkeypatch.setattr(window, "_tray_message", lambda *args, **kwargs: None)
                made.append(window)
                return window

            def paste(self, window, text):
                window.input.setPlainText(text)
                window._preview_links()
                return window.preview.toolTip()

            def add(self, window):
                before = set(window.sched.tasks)
                window._add_tasks()
                return [task for key, task in window.sched.tasks.items() if key not in before]

        harness = World()
        harness.server, harness.tmp = server, og_tmp
        with SS.local_only(server):
            yield harness
            for window in made:
                window._shutdown()
                window.hide()
                window.deleteLater()
            assert not network_attempts.exists(), network_attempts.read_text("utf-8")
        sites._reset_for_tests()


def describe(tasks):
    return [(t.spec.url, t.status, t.message, list(t.logs)[-5:]) for t in tasks]


def test_e1_preview_targets_instagram_safely_but_wrong_identity_worker_is_refused(world, monkeypatch):
    server = world.server
    server.add("t.cn", "/fixture", b"", status=302,
               headers={"Location": "https://www.instagram.com/alice/"})
    window = world.start()
    window.sched.set_paused(True)
    cookie = world.tmp / "synthetic-weibo-cookie.txt"
    cookie.write_text("synthetic source only", encoding="utf-8")
    window.s.cookies["weibo"] = {"mode": "file", "file": str(cookie)}
    cookie_reads = []
    cookie_spec = window.s.cookie_spec
    def observed_cookie_spec(platform):
        cookie_reads.append(platform)
        return cookie_spec(platform)
    monkeypatch.setattr(window.s, 'cookie_spec', observed_cookie_spec)
    world.paste(window, "https://t.cn/fixture")
    # v019-preview-local-only: elapsed debounce/old resolver timers cannot start transport or read Cookie.
    QTest.qWait(800)
    assert not server.hits and not cookie_reads and not window.sched.tasks
    assert '目标尚未解析' in window._preview_full
    window._resolve_preview_shorts()
    assert pump(lambda: "https://t.cn/fixture" in window._short_cache_dict())
    assert window._short_resolved("https://t.cn/fixture") == "https://www.instagram.com/alice/"
    assert not [hit for hit in server.hits if hit.host == "www.instagram.com"], "preview never requests Instagram"
    assert server.count('t.cn', '/fixture') == 1 and not cookie_reads and not window.sched.tasks
    window.sched.cooldown_until["instagram"] = time.time() + 600
    direct = world.add(window)
    assert len(direct) == 1 and direct[0].spec.platform == "instagram"
    assert cookie_reads == ['instagram']
    assert not direct[0].spec.cookies
    assert direct[0].spec.options.sleep == window.s.sleep["instagram"]
    window._set_paused(False)
    QTest.qWait(1200)
    assert direct[0].status == S.QUEUED and direct[0].proc is None
    assert not [hit for hit in server.hits if hit.host == "www.instagram.com"], "Instagram's own cooldown still applies"
    wrong = window.sched.add(TaskSpec(url="https://t.cn/fixture", platform="weibo", kind="short",
                                     out_dir=window.s.out_dir, cookies={"file": str(cookie)}))
    assert pump(lambda: not wrong.unfinished), describe([wrong])
    assert wrong.status == S.FAILED and "粘贴" in wrong.message
    assert not [hit for hit in server.hits if hit.host == "www.instagram.com"]


def test_e2_preview_to_real_niconico_and_pinterest_downloads(world):
    server = world.server
    nico_video(server, encrypted=True)
    server.add_json("www.pinterest.com", "/resource/PinResource/get/", pin_response(PIN))
    server.add("cdn.example.test", "/pin.jpg", b"\xff\xd8" + b"J" * 512)
    window = world.start()
    preview = world.paste(window, "https://www.nicovideo.jp/watch/sm9\nhttps://www.pinterest.com/pin/123/")
    assert "niconico" in preview and "Pinterest" in preview
    tasks = world.add(window)
    assert len(tasks) == 2 and pump(lambda: all(not t.unfinished for t in tasks), 45), describe(tasks)
    assert {t.status for t in tasks} == {S.DONE}, describe(tasks)
    assert (Path(window.s.out_dir) / "niconico/投稿者/20260103_sm9_测试视频.mp4").stat().st_size > 1000
    assert (Path(window.s.out_dir) / "pinterest/alice/20260103_123_1.jpg").is_file()
    assert server.count("www.nicovideo.jp", "/api/watch/v3_guest/sm9") == 1


def test_e3_one_site_waits_yields_its_slot_and_keeps_cooldown_after_restart(world):
    server = world.server
    server.add("slow.example", "/api/1", b"rate limited", status=429, headers={"Retry-After": "600"})
    server.add_json("fast.example", "/api/2", {"image": "https://cdn.example.test/two.jpg"})
    server.add("cdn.example.test", "/two.jpg", b"\xff\xd8" + b"J" * 512)
    window = world.start()
    world.paste(window, "https://slow.example/post/1\nhttps://fast.example/post/2")
    assert pump(lambda: not getattr(window, "_sites_busy", set()), 10)
    tasks = world.add(window)
    assert len(tasks) == 2
    assert pump(lambda: any(t.spec.url.startswith("https://fast") and t.status == S.DONE for t in tasks), 45), describe(tasks)
    slow = next(t for t in tasks if "slow.example" in t.spec.url)
    assert slow.status == S.QUEUED and slow.retries == 0 and slow.proc is None
    state = window.sched.export_waits()
    assert state["site_cooldown"]["slow.example"] > time.time() + 500
    window._save_waits()
    window._shutdown()
    restarted = world.start()
    assert restarted.sched.site_cooldown["slow.example"] > time.time() + 500


def test_e4_old_sites_task_promotes_and_downloads_without_moving_old_files(world):
    server = world.server
    server.add_json("www.pinterest.com", "/resource/PinResource/get/", pin_response(PIN))
    server.add("cdn.example.test", "/pin.jpg", b"\xff\xd8" + b"J" * 512)
    out = world.tmp / "downloads"
    out.mkdir(exist_ok=True)
    old = out / "sites/pinterest.com/alice/old.jpg"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"old fixture")
    state = S.TaskState(TaskSpec(url="https://www.pinterest.com/pin/123/", platform="sites", kind="single", out_dir=str(out)))
    tasks_file().write_text(json.dumps([state.to_dict()]), encoding="utf-8")
    window = world.start(restore_tasks=True)
    restored = window.sched.tasks[state.id]
    assert restored.spec.platform == "pinterest" and window.sched.paused
    window._set_paused(False)
    assert pump(lambda: not restored.unfinished), describe([restored])
    assert restored.status == S.DONE and old.read_bytes() == b"old fixture"
    assert (out / "pinterest/alice/20260103_123_1.jpg").is_file()


@pytest.mark.skipif(sys.platform != "win32", reason="exclusive Windows file handle")
def test_e5_exclusively_locked_subscriptions_are_readonly_and_never_replaced(world):
    store = SubscriptionStore(subscriptions_file())
    store.add("https://www.instagram.com/alice/", "fixture")
    original = store.path.read_bytes()
    with hold_open(store.path, share_read=False, share_write=False):
        window = world.start()
        dialog = window._open_subscriptions()
        assert window.subs.read_only and dialog.add_box.isReadOnly()
        assert not any("重新开始" in button.text() for button in dialog.findChildren(QPushButton))
        assert dialog.add_links("https://www.instagram.com/bob/") == (0, 0, 1)
        window.subs.save()
        dialog.close()
    assert store.path.read_bytes() == original


@pytest.mark.skipif(sys.platform != "win32", reason="exclusive Windows file handle")
def test_e6_locked_scheduler_state_cools_instagram_until_user_continues(world):
    path = scheduler_state_file()
    path.write_text('{"paused":false}', encoding="utf-8")
    original = path.read_bytes()
    with hold_open(path, share_read=False, share_write=False):
        window = world.start()
        assert window.sched.cooldown_until["instagram"] > time.time() + 1700
        assert "立即继续" in window.notices.action_labels
        window.notices.action_buttons[window.notices.action_labels.index("立即继续")].click()
        assert not window.sched.cooldown_until.get("instagram")
    assert path.read_bytes() == original


def test_e7_finish_exception_marks_failure_and_next_same_platform_task_runs(world, monkeypatch):
    for ident in (1, 2):
        world.server.add_json("fast.example", f"/api/{ident}", {"image": f"https://cdn.example.test/{ident}.jpg"})
        world.server.add("cdn.example.test", f"/{ident}.jpg", b"\xff\xd8" + b"J" * 512)
    window = world.start()
    original = window.sched._finish
    original_changed = window.sched.on_change
    changes = []
    def changed(state):
        changes.append((state.id, state.status, state.message, state.proc is None, state.retries))
        return original_changed(state)
    monkeypatch.setattr(window.sched, "on_change", changed)
    raised = []
    def finish(state, *args, **kwargs):
        if not raised:
            raised.append(state.id)
            raise RuntimeError("fixture finish exception")
        return original(state, *args, **kwargs)
    monkeypatch.setattr(window.sched, "_finish", finish)
    world.paste(window, "https://fast.example/post/1\nhttps://fast.example/post/2")
    assert pump(lambda: not getattr(window, "_sites_busy", set()))
    tasks = world.add(window)
    assert len(tasks) == 2 and pump(lambda: bool(raised) and
                                   any(row[0] in raised and "内部错误" in row[2] for row in changes), 45), describe(tasks)
    broken = next(t for t in tasks if t.id in raised)
    failed_attempt = next(row for row in changes if row[0] == broken.id and "内部错误" in row[2])
    assert failed_attempt[1] == S.QUEUED and failed_attempt[3] and failed_attempt[4] == 1
    assert "自动重试一次" in failed_attempt[2] and window.sched._finish_errors[broken.id] == 1
    assert pump(lambda: any(t.id != broken.id and t.status == S.DONE for t in tasks), 45), (
        describe(tasks), [(h.host, h.path, h.status) for h in world.server.hits],
        [(t.id, t.started, t.proc.pid if t.proc else None) for t in tasks])
    assert any(t.id != broken.id and t.status == S.DONE and t.ok == 1 for t in tasks)
    assert world.server.count("fast.example", "/api/2") == 1


def test_e8_platform_page_has_no_network_cookie_reads_or_kernel_imports(world, monkeypatch):
    window = world.start()
    cookie = world.tmp / "fixture-cookie.txt"
    cookie.write_text("fixture, not a real cookie", encoding="utf-8")
    window.s.cookies["instagram"] = {"mode": "file", "file": str(cookie)}
    opened, real_open, real_import = [], Path.open, builtins.__import__
    def guard_open(path, *args, **kwargs):
        assert path != cookie
        return real_open(path, *args, **kwargs)
    def guard_import(name, *args, **kwargs):
        assert name.split(".")[0] not in ("gallery_dl", "yt_dlp")
        return real_import(name, *args, **kwargs)
    monkeypatch.setattr(Path, "open", guard_open)
    monkeypatch.setattr(builtins, "__import__", guard_import)
    def show(dialog):
        opened.append(dialog)
        dialog.show()
        QApplication.processEvents()
        # (v0.26.2 removed the BT settings tab: 平台 is index 6 since the retirement, not v0.18's 7.)
        assert dialog.tabs.currentIndex() == 6 and dialog.platform_matrix.rows
        dialog.reject()
        return 0
    from cozone.gui.settings_dialog import SettingsDialog
    monkeypatch.setattr(SettingsDialog, "exec", show)
    before = len(world.server.hits)
    window._open_settings_tab("platforms")
    assert opened and len(world.server.hits) == before
