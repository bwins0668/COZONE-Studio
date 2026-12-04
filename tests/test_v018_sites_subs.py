from __future__ import annotations

import time
import pytest

from cozone.core import sites
from cozone.core.subscriptions import SubscriptionStore, sub_key, subscribe_problem
from cozone.core.task_state import _url_key


def test_only_explicit_user_extractors_can_be_subscribed_and_roundtrip(og_tmp, monkeypatch):
    url = "https://example.test/User/Case?Token=AbC"
    m = sites.SiteMatch(url, "ok", "example.test", kind="profile", extractor="gdl:example:user")
    monkeypatch.setitem(sites._CACHE, url, m)
    assert subscribe_problem(url) == ""
    store = SubscriptionStore(og_tmp / "subscriptions.json")
    sub, added = store.add(url)
    assert added and sub.platform == "sites" and sub.kind == "profile"
    sub.name, sub.images, sub.videos, sub.interval_hours = "自定名字", True, False, 12
    store.save()
    restored = SubscriptionStore.load(store.path).items[0]
    assert (restored.url, restored.name, restored.images, restored.videos, restored.interval_hours) == \
        (url, "自定名字", True, False, 12)
    post = "https://example.test/Post/1"
    monkeypatch.setitem(sites._CACHE, post, sites.SiteMatch(post, "ok", kind="single", extractor="gdl:example:post"))
    assert subscribe_problem(post)
    assert store.add(post) == (None, False)


def test_generic_identity_preserves_path_and_query_case_across_task_and_subscription_keys():
    urls = ("https://example.test/Case?token=A", "https://example.test/case?token=A",
            "https://example.test/Case?token=a")
    assert len({_url_key(u) for u in urls}) == len({sub_key(u) for u in urls}) == 3
    assert _url_key("HTTPS://EXAMPLE.TEST/Case?token=A#frag") == _url_key(urls[0])
    assert _url_key("https://example.test/Case?token=A/") != _url_key(urls[0])


def test_saved_sites_subscription_promotes_to_builtin_and_keeps_user_choices(og_tmp):
    path = og_tmp / "subs.json"
    path.write_text('[{"url":"https://x.com/alice","platform":"sites","ident":"",'
                    '"name":"我的名字","images":true,"videos":false,"interval_hours":24}]', encoding="utf-8")
    s = SubscriptionStore.load(path).items[0]
    assert (s.platform, s.kind, s.ident, s.name, s.images, s.videos, s.interval_hours) == \
        ("x", "profile", "alice", "我的名字", True, False, 24)


@pytest.fixture(scope="module")
def app(request):
    from tests import qt_helpers
    return qt_helpers.qapp(request)


def test_restarted_sites_subscription_warms_off_gui_thread_and_queues(app, fresh_appdata, og_tmp, monkeypatch):
    import threading
    from PySide6.QtWidgets import QApplication
    from cozone.core.settings import Settings
    from cozone.core.subscriptions import Subscription
    from cozone.gui.main_window import MainWindow

    url = "https://example.test/User"
    monkeypatch.setitem(sites._CACHE, url, None)
    calls = []
    def judge(link):
        calls.append(threading.current_thread())
        result = sites.SiteMatch(link, "ok", "example.test", kind="profile", extractor="gdl:example:user")
        sites._CACHE[link] = result
        return result
    monkeypatch.setattr(sites, "match", judge)
    settings = Settings()
    settings.out_dir, settings.restore_tasks = str(og_tmp), False
    settings.check_updates, settings.last_seen_version = False, "x"
    w = MainWindow(settings)
    w._set_paused(True)
    sub = Subscription(url, "sites", "", name="旧订阅")
    w.subs.items.append(sub)
    try:
        w.update_subscriptions([sub])
        end = time.monotonic() + 5
        while not w.sched.tasks and time.monotonic() < end:
            QApplication.processEvents()
            time.sleep(0.01)
        assert len(w.sched.tasks) == 1 and next(iter(w.sched.tasks.values())).spec.platform == "sites"
        assert calls and all(thread is not threading.main_thread() for thread in calls)
    finally:
        w.sched.shutdown()
        if w._indexer is not None:
            w._indexer.stop()
        w.close()
