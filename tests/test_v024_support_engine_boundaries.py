"""Actual worker refusal entry points; no fake route/receipt/engine success.

Four existing loopback engine tests remain the acceptance oracles. This new
module only checks named refusals before a real engine may be admitted.
"""
import io

from cozone import engines
from cozone.core import worker
from cozone.core.events import Emitter, parse_line
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.router import safe_classify


def _refused(monkeypatch, og_tmp, key, url, tab):
    route = safe_classify(url)
    assert route.platform.value == key and route.tab == tab
    admitted = []

    def forbidden_engine(*args):
        admitted.append(args)
        raise AssertionError("named refusal reached engine admission")

    monkeypatch.setattr(engines, "get_engine", forbidden_engine)
    output = io.StringIO()
    spec = TaskSpec(url=url, platform=key, kind=route.kind.value, out_dir=str(og_tmp / "output"),
                    options=TaskOptions())
    worker.run_worker(spec, Emitter(output))
    events = [parse_line(line) for line in output.getvalue().splitlines() if line.strip()]
    assert all(isinstance(event, dict) for event in events)
    errors = [e for e in events if e.get("t") == "error"]
    assert not admitted and len(errors) == 1
    assert errors[0]["kind"] == "unsupported" and tab in errors[0]["msg"]
    assert not any(e.get("t") == "file" for e in events)
    assert events[-1]["t"] == "done" and events[-1]["ok"] == 0
    assert not (og_tmp / "output").exists()


def test_niconico_worker_refuses_live_before_engine(monkeypatch, og_tmp, fresh_appdata):
    _refused(monkeypatch, og_tmp, "niconico", "https://live.nicovideo.jp/watch/lv123", "直播")


def test_pinterest_worker_refuses_search_before_engine(monkeypatch, og_tmp, fresh_appdata):
    _refused(monkeypatch, og_tmp, "pinterest", "https://www.pinterest.com/search/pins/?q=offline", "搜索")


def test_twitch_worker_refuses_live_before_engine(monkeypatch, og_tmp, fresh_appdata):
    _refused(monkeypatch, og_tmp, "twitch", "https://www.twitch.tv/channel", "直播")


def test_tumblr_worker_refuses_likes_before_engine(monkeypatch, og_tmp, fresh_appdata):
    _refused(monkeypatch, og_tmp, "tumblr", "https://www.tumblr.com/likes", "喜欢")
