"""v0.18 contract K4, the seams of the scheduler, the stores and the window (C5 - C7), offscreen in the pytest process.

* ``sites``: ``SiteMatch.extractor`` comes last; ``rate_key(platform, url)`` is the platform key, and for 「其他网站」
  ``'sites:<registrable domain>'`` (pure); ``subscribable(url)``.
* ``scheduler``: ``SITE_COOLDOWN_KEY``, ``import_waits(d, *, source='main')``, ``site_states(now=None)``, and the gate
  text of a cooling site, ``SITE_COOL_TEXT``: it starts with ``COOL_TEXT_PREFIX``, so the window's wait texts
  (``mw_tasks.GATE_PREFIXES``) and the scheduler's stale-text clean-up take it as a gate text.
* ``bulk_queue.accepts_sites()``; ``subscriptions.PROFILE_SHORT_PLATFORMS`` from the descriptors' ``short_profiles``.
* ``mw_tasks._load_waits`` reads scheduler_state.json through ``durable.read_json``: only the file itself ('main') is
  removed after reading; the source goes to ``import_waits``; 'locked' / 'none' are told ``_waits_unread``.
  ``_save_waits`` keeps scheduler_state.json.bak every time (``keep_bak=0``).
* ``theme.SEMANTIC_COLORS``: every platform's entry is its ``platform:<key>`` token as (light, dark).

The tests named ``test_stub_...`` pin what a stub does as delivered; the group that fills the stub in rewrites them.
"""
from __future__ import annotations

import ast
import dataclasses
import importlib.util
import inspect
import json
import logging
import time
from pathlib import Path

import pytest
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication

from cozone.core import bulk_queue as BQ
from cozone.core import durable
from cozone.core import platforms as PF
from cozone.core import scheduler as S
from cozone.core import sites
from cozone.core import subscriptions as SUBS
from cozone.core import task_display as TD
from cozone.core.models import Platform, TaskSpec
from cozone.core.settings import Settings, scheduler_state_file
from cozone.gui import main_window as mw
from cozone.gui import mw_selfcheck as SC
from cozone.gui import mw_tasks as MT
from cozone.gui import theme as T
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)

_spec = importlib.util.spec_from_file_location("fault_inject", Path(__file__).parent / "tools" / "fault_inject.py")
FI = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(FI)

ROOT = Path(__file__).resolve().parents[1]
# v0.17's literal (subscriptions.py at a1f8978): the platforms whose share short links can lead to a profile
V017_PROFILE_SHORT = ("douyin", "tiktok", "xiaohongshu", "bilibili", "weibo")
# the ten platform entries of SEMANTIC_COLORS before v0.18 (light, dark) - gone (declared v018-semantic-colors)
V017_PLATFORM_TINTS = {
    "instagram": ("#e1306c", "#ff6b9d"), "x": ("#1583d4", "#5cb8ff"), "threads": ("#8b6cf0", "#b39dff"),
    "weibo": ("#e6162d", "#ff6b7a"), "bilibili": ("#0a85ad", "#4cc6f2"), "douyin": ("#fe2c55", "#ff7a95"),
    "tiktok": ("#10958a", "#4ad4c5"), "xiaohongshu": ("#ff2442", "#ff5c70"), "youtube": ("#e00000", "#ff6b6b"),
    "bt": ("#5b6b00", "#c2d64a"),
}
STATUS_KEYS = ["ok", "error", "warn", "running", "muted", "badge_bg", "badge_fg", "thumb_bg", "thumb_fg", "video_mark"]


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


# ====================================================================== sites (C5)
def test_the_match_record_gains_extractor_last():
    names = [f.name for f in dataclasses.fields(sites.SiteMatch)]
    assert names == ["url", "verdict", "site", "kernel", "kind", "owner", "reason", "extractor"]
    m = sites.SiteMatch("https://example.com/a", "ok", "example.com", "gallery-dl", "single", "", "")
    assert m.extractor == "", "v0.17's positional record still builds; extractor '' = none"
    assert sites.SiteMatch("u", "ok", extractor="gdl:tumblr:user").extractor == "gdl:tumblr:user"
    for fn, params in ((sites.match, ["url"]), (sites.match_cached, ["url"]), (sites.route, ["url", "m"]),
                       (sites.child_reason, ["url"]), (sites.ytdl_allowed, []), (sites.ytdl_match_filter, ["info"]),
                       (sites.subscribable, ["url"]), (sites.rate_key, ["platform", "url"])):
        assert list(inspect.signature(fn).parameters) == params, fn.__name__


@pytest.mark.parametrize("platform,url,want", [
    ("sites", "https://staff.tumblr.com/post/123", "sites:tumblr.com"),
    ("sites", "https://www.tumblr.com/staff", "sites:tumblr.com"),
    ("sites", "tumblr.com/staff", "sites:tumblr.com"),
    ("sites", "HTTPS://Staff.Tumblr.COM./x", "sites:tumblr.com"),
    ("sites", "https://www.example.co.jp/a/b", "sites:example.co.jp"),
    ("sites", "https://m.shop.example.co.jp/", "sites:example.co.jp"),
    ("sites", "https://a.b.example.com.cn/", "sites:example.com.cn"),
    ("sites", "https://user@video.example.org:8443/v/1?x=1", "sites:example.org"),
    ("sites", "http://127.0.0.1:8080/a", "sites:127.0.0.1"),
    ("sites", "https://localhost/a", "sites:localhost"),
    ("sites", "", "sites:"),
    ("sites", "https://[::1", "sites:"),
    (Platform.SITES, "https://staff.tumblr.com/", "sites:tumblr.com"),
    ("instagram", "https://www.instagram.com/nasa/", "instagram"),
    ("x", "https://staff.tumblr.com/", "x"),
    (Platform.YOUTUBE, "https://www.youtube.com/watch?v=1", "youtube"),
    ("bt", "magnet:?xt=urn:btih:" + "a" * 40, "bt"),
    ("unknown", "https://example.com/", "unknown"),
])
def test_rate_key_is_the_platform_and_the_site_for_other_sites(platform, url, want):
    assert sites.rate_key(platform, url) == want
    assert sites.rate_key(platform, url) == want, "pure: the same answer again"


def test_rate_key_never_loads_an_extractor_or_asks_the_network(monkeypatch):
    monkeypatch.setattr(sites, "_kernels", lambda: pytest.fail("rate_key must not load the extractors"))
    monkeypatch.setattr(sites, "match", lambda u: pytest.fail("rate_key must not judge the link"))
    assert sites.rate_key("sites", "https://staff.tumblr.com/") == "sites:tumblr.com"
    assert sites.RATE_KEY_PREFIX == "sites:" == sites.SITES + ":"
    assert sites.rate_key("sites", "https://a.example.com/") != sites.rate_key("sites", "https://b.example.net/")


def test_stub_subscribable_refuses_every_link():
    assert sites.SITES_NO_SUBSCRIBE == "其他网站的这个链接暂不支持订阅"
    for url in ("https://staff.tumblr.com/", "https://example.com/user/alice", "", "not a link"):
        assert sites.subscribable(url) == sites.SITES_NO_SUBSCRIBE
    # G1 filled the whitelist: an explicit, already judged user extractor is subscribable without a kernel load.
    url = "https://v018-subscribe.example/user/alice"
    sites._CACHE[url] = sites.SiteMatch(url, "ok", kind="profile", extractor="gdl:example:user")
    try:
        assert sites.subscribable(url) == ""
    finally:
        sites._CACHE.pop(url, None)


def test_accepts_sites_is_off_as_delivered():
    assert BQ.SITES_IMPORT is True and BQ.accepts_sites() is True
    assert list(inspect.signature(BQ.accepts_sites).parameters) == []


# ====================================================================== the scheduler (C6)
@pytest.fixture
def sched():
    s = S.Scheduler(lambda: (0, {}), lambda st: None)
    yield s
    s.shutdown()


def test_the_scheduler_seams_have_the_contracts_names(sched):
    assert S.SITE_COOLDOWN_KEY == "site_cooldown" and S.SITE_STATES == ("cooldown", "running", "")
    sig = inspect.signature(S.Scheduler.import_waits)
    assert list(sig.parameters) == ["self", "d", "source"]
    source = sig.parameters["source"]
    assert source.kind is inspect.Parameter.KEYWORD_ONLY and source.default == "main"
    assert list(inspect.signature(S.Scheduler.site_states).parameters) == ["self", "now"]
    assert inspect.signature(S.Scheduler.site_states).parameters["now"].default is None
    assert "main" in durable.SOURCES and set(SC.WAITS_UNREAD_SOURCES) <= set(durable.SOURCES)


def test_stub_import_waits_takes_every_source_as_before(sched):
    now = sched.clock()
    doc = {"saved": now, "paused": False, "cooldown_until": {"x": now + 300.0}, "throttle": {"x": 1},
           "throttle_raised": {"x": now - 5.0}}
    for source in durable.SOURCES:
        sched.cooldown_until.clear()
        sched.throttle.clear()
        sched.import_waits(doc, source=source)
        assert sched.cooldown_until["x"] == pytest.approx(now + 300.0, abs=1) and sched.throttle == {"x": 1}, source
        sched.cooldown_until.clear()
        sched.import_waits({}, source=source)
        if source in ("locked", "none"):
            assert sched.cooldown_until["instagram"] == pytest.approx(now + 1800, abs=1)
        else:
            assert sched.cooldown_until == {}, source
    sched.import_waits(doc)                         # (v0.17's call: the file itself)
    assert "x" in sched.cooldown_until


def test_stub_site_states_is_empty(sched):
    assert sched.site_states() == {} and sched.site_states(time.time()) == {}
    sched.cool_down("sites:example.test", 300)
    row = sched.site_states()["example.test"]
    assert row["state"] == "cooldown" and row["queued"] == 0 and row["until"] > sched.clock()


def test_a_cooling_sites_gate_text_is_a_gate_text_of_the_window_and_the_scheduler():
    text = S.SITE_COOL_TEXT.format(secs=120, site="tumblr.com")
    assert text == "平台限流，等待 120 秒（tumblr.com）"
    assert text.startswith(S.COOL_TEXT_PREFIX), "the scheduler clears it like a platform's (stale-text clean-up)"
    assert text.startswith(MT.GATE_PREFIXES), "the window shows its wait text over it"
    assert S.Scheduler.cooldown_text.__doc__ and S.COOL_TEXT_PREFIX == "平台限流，等待"


class _Waits:
    """What ``TasksMixin._refresh_waits`` uses of the window."""

    def __init__(self, tasks, site_states=None):
        self.s = Settings()
        self.s.window_enabled = False
        self.sched = type("Sched", (), {"tasks": {t.id: t for t in tasks}})()
        self.model = self
        self.waits: dict = {}
        self.sites = site_states or {}

    def _site_states(self):
        return dict(self.sites)

    def set_waits(self, waits):
        self.waits = dict(waits)


def test_refresh_waits_takes_a_site_gate_text_like_a_platforms():
    noted = S.TaskState(TaskSpec(url="https://staff.tumblr.com/", platform="sites", kind="profile", out_dir="x"))
    own = S.TaskState(TaskSpec(url="https://example.org/v/1", platform="sites", kind="single", out_dir="x"))
    noted.status = own.status = S.QUEUED
    noted.message = S.SITE_COOL_TEXT.format(secs=120, site="tumblr.com")
    own.message = "网络错误，30 秒后自动重试"
    until = time.time() + 1800
    w = _Waits([noted, own], {"tumblr.com": {"state": "cooldown", "until": until, "queued": 1}})
    MT.TasksMixin._refresh_waits(w, {})
    assert w.waits == {noted.id: f"tumblr.com 冷却至 {TD.clock_text(until)}"}, "the site gate is specific; own reasons stay"


# ====================================================================== the bulk queue and subscriptions
def test_profile_short_platforms_come_from_the_descriptors():
    assert all(isinstance(p, Platform) for p in SUBS.PROFILE_SHORT_PLATFORMS)
    assert SUBS.PROFILE_SHORT_PLATFORMS == tuple(Platform(p.key) for p in PF.REGISTRY if p.short_profiles)
    old = [p.value for p in SUBS.PROFILE_SHORT_PLATFORMS if PF.info(p.value).since < 17]
    assert sorted(old) == sorted(V017_PROFILE_SHORT) and len(old) == len(V017_PROFILE_SHORT), "v0.17's five exactly"
    assert set(p.value for p in SUBS.PROFILE_SHORT_PLATFORMS) - set(V017_PROFILE_SHORT) <= set(PF.ADDED)
    if PF.builtin("pinterest"):
        assert Platform("pinterest") in SUBS.PROFILE_SHORT_PLATFORMS, "pin.it may lead to a board"


def test_profile_short_platforms_is_only_asked_whether_it_holds_a_platform():
    """The tuple is in registry order, v0.17's literal was not (douyin, tiktok, xiaohongshu, bilibili, weibo): only
    ``in`` ever reads it, so the order is not seen anywhere."""
    name = "PROFILE_SHORT_PLATFORMS"
    defined, reads, other = [], [], []
    for f in sorted((ROOT / "cozone").rglob("*.py")):
        tree = ast.parse(f.read_text("utf-8"))
        tested = {id(c) for n in ast.walk(tree) if isinstance(n, ast.Compare)
                  for op, c in zip(n.ops, n.comparators, strict=True) if isinstance(op, (ast.In, ast.NotIn))}
        for n in ast.walk(tree):
            if (isinstance(n, ast.Name) and n.id == name) or (isinstance(n, ast.Attribute) and n.attr == name):
                where = f"{f.name}:{n.lineno}"
                if isinstance(n.ctx, ast.Store):
                    defined.append(where)
                else:
                    (reads if id(n) in tested else other).append(where)
    assert len(defined) == 1 and defined[0].startswith("subscriptions.py:"), defined
    assert reads and other == [], f"read other than with `in`: {other}"


# ====================================================================== scheduler_state.json in the window (C7)
class _Sched:
    def __init__(self, export=None):
        self.calls: list = []
        self.export = export or {}

    def import_waits(self, d, *, source="main"):
        self.calls.append((d, source))

    def export_waits(self):
        return dict(self.export)


class _Win:
    """What ``_load_waits`` / ``_save_waits`` use of the window."""

    def __init__(self, export=None):
        self.sched = _Sched(export)
        self.unread: list = []

    def _waits_unread(self, source):
        self.unread.append(source)


DOC = {"saved": 1.0, "paused": False, "cooldown_until": {"instagram": 2.0}, "throttle": {}, "throttle_raised": {}}
BAK = {"saved": 0.5, "paused": True, "cooldown_until": {}, "throttle": {"x": 1}, "throttle_raised": {}}


@pytest.fixture
def waits_file(fresh_appdata, monkeypatch):
    monkeypatch.setattr(durable, "_sleep", lambda s: None)      # (a held file is not waited for: the same answer)
    f = scheduler_state_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    return f


def _load() -> tuple:
    w = _Win()
    got = MT.TasksMixin._load_waits(w)
    return w, got


def test_load_waits_main_takes_the_file_over_and_removes_it(waits_file):
    f = waits_file
    f.write_text(json.dumps(DOC), "utf-8")
    w, got = _load()
    assert got == DOC and w.sched.calls == [(DOC, "main")] and w.unread == []
    assert not f.exists() and not durable.bak_path(f).exists(), "read once, as before"


def test_load_waits_bak_uses_the_backup_of_a_damaged_or_missing_file(waits_file):
    f, bak = waits_file, durable.bak_path(waits_file)
    f.write_text("{broken", "utf-8")
    bak.write_text(json.dumps(BAK), "utf-8")
    w, got = _load()
    assert got == BAK and w.sched.calls == [(BAK, "bak")] and w.unread == []
    assert not f.exists() and f.with_name(f.name + ".bad").read_text("utf-8") == "{broken", "set aside, not deleted"
    assert bak.exists(), "the backup stays"
    w, got = _load()                                    # (the file is gone: its backup again)
    assert got == BAK and w.sched.calls == [(BAK, "bak")] and w.unread == []


def test_load_waits_locked_leaves_the_file_alone_and_says_so(waits_file):
    f = waits_file
    f.write_text(json.dumps(DOC), "utf-8")
    with FI.hold_open(f, share_read=False, share_write=False):
        w, got = _load()
    assert got == {} and w.sched.calls == [({}, "locked")] and w.unread == ["locked"]
    assert json.loads(f.read_text("utf-8")) == DOC, "held by another program: never removed or changed"
    durable.bak_path(f).write_text(json.dumps(BAK), "utf-8")
    with FI.hold_open(f, share_read=False, share_write=False):
        w, got = _load()
    assert got == BAK and w.sched.calls == [(BAK, "locked")] and w.unread == ["locked"], "the backup's content"
    assert f.exists()


def test_load_waits_none_sets_the_damaged_file_aside_and_says_so(waits_file):
    f = waits_file
    f.write_text(json.dumps(DOC), "utf-8")
    FI.damage(f, "zero")
    w, got = _load()
    assert got == {} and w.sched.calls == [({}, "none")] and w.unread == ["none"]
    assert not f.exists() and f.with_name(f.name + ".bad").exists()


def test_load_waits_missing_takes_nothing_and_says_nothing(waits_file):
    w, got = _load()
    assert got == {} and w.sched.calls == [({}, "missing")] and w.unread == []
    assert not waits_file.exists()


def test_load_waits_survives_a_notice_that_raises(waits_file, caplog):
    waits_file.write_text("[]", "utf-8")                # (not an object: damaged, no backup)

    class Boom(_Win):
        def _waits_unread(self, source):
            raise RuntimeError("测试")

    w = Boom()
    with caplog.at_level(logging.ERROR, logger="cozone.gui"):
        assert MT.TasksMixin._load_waits(w) == {}
    assert w.sched.calls == [({}, "none")] and "调度状态文件读不出的提示出错" in caplog.text


def test_save_waits_keeps_the_version_it_replaces(waits_file):
    f, bak = waits_file, durable.bak_path(waits_file)
    w = _Win(DOC)
    MT.TasksMixin._save_waits(w)
    assert json.loads(f.read_text("utf-8")) == DOC and not bak.exists(), "(nothing to keep yet)"
    w.sched.export = BAK
    MT.TasksMixin._save_waits(w)
    assert json.loads(f.read_text("utf-8")) == BAK and json.loads(bak.read_text("utf-8")) == DOC
    w.sched.export = DOC
    MT.TasksMixin._save_waits(w)
    assert json.loads(bak.read_text("utf-8")) == BAK, "every time (keep_bak=0)"


def test_save_waits_never_raises(waits_file, monkeypatch):
    def full(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(durable, "atomic_write_text", full)
    assert MT.TasksMixin._save_waits(_Win(DOC)) is None


def test_the_window_starts_with_a_held_state_file_and_leaves_it_alone(app, waits_file, og_tmp, monkeypatch):
    told = []
    monkeypatch.setattr(SC.SelfCheckMixin, "_waits_unread", lambda self, source: told.append(source))
    f = waits_file
    f.write_text(json.dumps(dict(DOC, saved=time.time(), cooldown_until={"instagram": time.time() + 900})), "utf-8")
    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates = str(og_tmp / "dl"), False, False
    with FI.hold_open(f, share_read=False, share_write=False):
        w = mw.MainWindow(s)
        try:
            QApplication.processEvents()
            assert told == ["locked"] and w._saved_waits == {}
        finally:
            w.sched.shutdown()
            if w._indexer is not None:
                w._indexer.stop()
    assert f.exists() and json.loads(f.read_text("utf-8"))["cooldown_until"]["instagram"] > time.time()


# ====================================================================== the self check's new hook
def test_waits_unread_lives_in_the_self_check_only():
    defined = [k.__name__ for k in mw.MainWindow.__mro__ if "_waits_unread" in vars(k)]
    assert defined == ["SelfCheckMixin"], defined
    assert list(inspect.signature(SC.SelfCheckMixin._waits_unread).parameters) == ["self", "source"]
    assert SC.WAITS_UNREAD_SOURCES == ("locked", "none")


def test_stub_waits_unread_only_logs(caplog):
    stub = SC.SelfCheckMixin()
    with caplog.at_level(logging.WARNING, logger="cozone.gui"):
        for source in SC.WAITS_UNREAD_SOURCES:
            assert stub._waits_unread(source) is None
    assert caplog.text.count("scheduler_state.json") == 2 and "locked" in caplog.text and "none" in caplog.text


# ====================================================================== the theme (C7)
def test_semantic_colors_of_every_platform_are_its_tokens():
    keys = list(T.SEMANTIC_COLORS)
    assert keys[:len(STATUS_KEYS)] == STATUS_KEYS, "the status entries first, as ever"
    assert keys[len(STATUS_KEYS):] == list(PF.keys()), "then every platform in registry order"
    for p in PF.REGISTRY:
        light, dark = T.TOKENS["light"][f"platform:{p.key}"], T.TOKENS["dark"][f"platform:{p.key}"]
        assert T.SEMANTIC_COLORS[p.key] == (light, dark), p.key
        assert T.ui_color(p.key, dark=False) == QColor(light) == T.token(f"platform:{p.key}", "light"), p.key
        assert T.ui_color(p.key, dark=True) == QColor(dark) == T.dot_color(p.key, "dark"), p.key
    for k, tint in V017_PLATFORM_TINTS.items():
        assert T.SEMANTIC_COLORS[k] != tint, f"{k}: v0.17's tint is gone (declared v018-semantic-colors)"
