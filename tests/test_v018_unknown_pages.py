"""Explicit deny pages do not hide supported fallback extractor shapes."""
import pytest

from cozone.core.router import page_refusal
from cozone.core.models import TaskSpec
from cozone.core.errors import PermanentError
from cozone.core.events import Emitter
from cozone.engines import x_engine


@pytest.mark.parametrize("url", ["https://x.com/", "https://x.com/home", "https://x.com/search?q=a",
                                 "https://x.com/i/bookmarks", "https://www.tiktok.com/foryou",
                                 "https://www.instagram.com/accounts/login/", "https://www.threads.com/search"])
def test_explicit_pages_are_refused(url):
    assert page_refusal(url) == "这个页面不能下载（不是主页、作品或合集链接）"


@pytest.mark.parametrize("url", ["https://x.com/i/user/123", "https://twitter.com/intent/user?user_id=123",
                                 "https://x.com/i/communities/123", "https://x.com/i/lists/123",
                                 "https://www.tiktok.com/share/video/123", "https://www.tiktok.com/share/photo/123"])
def test_valid_fallback_shapes_are_preserved(url):
    assert page_refusal(url) == ""


def test_x_engine_refuses_home_before_gallery_dl(monkeypatch, og_tmp):
    calls = []
    monkeypatch.setattr(x_engine, "run_gallery_dl", lambda *a, **k: calls.append(k))
    engine = x_engine.XEngine()
    with pytest.raises(PermanentError, match="这个页面不能下载"):
        engine.run(TaskSpec("https://x.com/home", "x", "unknown", str(og_tmp)), Emitter())
    assert calls == []
    spec = TaskSpec("https://x.com/i/lists/1", "x", "collection", str(og_tmp), cookies={"synthetic": True})
    engine.run(spec, Emitter())
    assert len(calls) == 1
