"""Draft real routing/fixture cases. These do NOT prove engine extraction.

If promoted, run behind the existing own-profile/network guard. The receipt must
call the capability local-routing, never download/online health. Existing engine
tests and their oracles are retained unchanged for a later separately reviewed
engine capability manifest.
"""
import json
from pathlib import Path

from cozone.core.router import safe_classify

FIXTURES = Path(__file__).parent / "fixtures"


def _check(url, platform, kind, tab):
    route = safe_classify(url)
    assert (route.platform.value, route.kind.value, route.tab) == (platform, kind, tab)


def test_youtube_supported_video_and_recorded_fixture():
    data = json.loads((FIXTURES / "youtube/formats_jNQXAC9IVRw.json").read_text("utf-8"))
    assert data["id"] == "jNQXAC9IVRw" and data["formats"]
    _check("https://www.youtube.com/watch?v=jNQXAC9IVRw", "youtube", "single", "")


def test_youtube_refuses_search_and_preserves_recorded_fixture():
    before = (FIXTURES / "youtube/formats_jNQXAC9IVRw.json").read_bytes()
    _check("https://www.youtube.com/results?search_query=offline", "youtube", "unknown", "搜索")
    assert (FIXTURES / "youtube/formats_jNQXAC9IVRw.json").read_bytes() == before


def test_pinterest_supported_pin_and_handwritten_fixture():
    data = json.loads((FIXTURES / "pinterest/pin.json").read_text("utf-8"))
    assert data["id"] == "123" and data["pinner"]["username"] == "alice"
    _check("https://www.pinterest.com/pin/123/", "pinterest", "single", "")


def test_pinterest_refuses_search_and_preserves_handwritten_fixture():
    before = (FIXTURES / "pinterest/pin.json").read_bytes()
    _check("https://www.pinterest.com/search/pins/?q=offline", "pinterest", "unknown", "搜索")
    assert (FIXTURES / "pinterest/pin.json").read_bytes() == before


def test_threads_supported_post_and_recorded_fixture():
    data = json.loads((FIXTURES / "threads/post.json").read_text("utf-8"))
    assert isinstance(data, dict) and data
    _check("https://www.threads.net/@nasa/post/ABC123", "threads", "single", "")


def test_threads_refuses_replies_and_preserves_recorded_fixture():
    before = (FIXTURES / "threads/post.json").read_bytes()
    _check("https://www.threads.net/@nasa/replies", "threads", "profile", "回复")
    assert (FIXTURES / "threads/post.json").read_bytes() == before


def test_niconico_supported_video_and_handwritten_fixture():
    data = json.loads((FIXTURES / "niconico/watch.json").read_text("utf-8"))
    assert data["meta"]["status"] == 200 and data["data"]["video"]["id"] == "sm9"
    _check("https://www.nicovideo.jp/watch/sm9", "niconico", "single", "")


def test_niconico_refuses_live_and_preserves_handwritten_fixture():
    before = (FIXTURES / "niconico/watch.json").read_bytes()
    _check("https://live.nicovideo.jp/watch/lv123", "niconico", "unknown", "直播")
    assert (FIXTURES / "niconico/watch.json").read_bytes() == before


def test_twitch_supported_recording_and_handwritten_fixture():
    data = json.loads((FIXTURES / "twitch/video.json").read_text("utf-8"))
    assert data["id"] == "123" and data["broadcastType"] == "ARCHIVE"
    _check("https://www.twitch.tv/videos/123", "twitch", "single", "")


def test_twitch_refuses_live_and_preserves_handwritten_fixture():
    before = (FIXTURES / "twitch/video.json").read_bytes()
    _check("https://www.twitch.tv/channel", "twitch", "unknown", "直播")
    assert (FIXTURES / "twitch/video.json").read_bytes() == before


def test_tumblr_supported_post_and_handwritten_fixture():
    data = json.loads((FIXTURES / "tumblr/post.json").read_text("utf-8"))
    assert data["id"] == 123 and data["type"] == "photo"
    _check("https://www.tumblr.com/alice/123", "tumblr", "single", "")


def test_tumblr_refuses_likes_and_preserves_handwritten_fixture():
    before = (FIXTURES / "tumblr/post.json").read_bytes()
    _check("https://www.tumblr.com/likes", "tumblr", "unknown", "喜欢")
    assert (FIXTURES / "tumblr/post.json").read_bytes() == before
