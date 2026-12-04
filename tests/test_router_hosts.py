"""core/router.py host matching: look-alike hosts are rejected (dot boundary) and the two
misclassifications from the audit are fixed. (Broad URL-shape coverage lives in test_router.py.)"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cozone.core.models import LinkKind, Platform  # noqa: E402
from cozone.core.router import classify  # noqa: E402


@pytest.mark.parametrize("url", [
    "https://evilweibo.com/u/123",
    "https://notinstagram.com/nasa",
    "https://xbilibili.com/bangumi/play/ss1",
    "https://xtiktok.com/@user",
    "https://fakethreads.com/@zuck",
    "https://mydouyin.com/user/abc",
    "https://weibo.com.evil.example/u/123",
    "https://bilibili.com.attacker.test/video/BV1xx411c7mD",
])
def test_lookalike_hosts_are_unknown(url):
    assert classify(url).platform is Platform.UNKNOWN


@pytest.mark.parametrize("url, platform", [
    ("https://weibo.com/u/123", Platform.WEIBO),
    ("https://www.weibo.com/u/123", Platform.WEIBO),
    ("https://m.weibo.cn/detail/123", Platform.WEIBO),
    ("https://instagram.com/nasa", Platform.INSTAGRAM),
    ("https://www.instagram.com/nasa/", Platform.INSTAGRAM),
    ("https://space.bilibili.com/123", Platform.BILIBILI),
    ("https://www.bilibili.com/video/BV1xx411c7mD", Platform.BILIBILI),
    ("https://bilibili.com/video/BV1xx411c7mD", Platform.BILIBILI),
    ("https://www.tiktok.com/@nasa", Platform.TIKTOK),
    ("https://www.threads.net/@zuck", Platform.THREADS),
    ("https://www.douyin.com/user/abc", Platform.DOUYIN),
    ("https://www.iesdouyin.com/share/video/123", Platform.DOUYIN),
])
def test_real_hosts_and_subdomains_still_match(url, platform):
    assert classify(url).platform is platform


def test_video_weibo_show_fid_is_a_single_video():
    r = classify("https://video.weibo.com/show?fid=1034:5047128905252934")
    assert (r.platform, r.kind, r.ident) == (Platform.WEIBO, LinkKind.SINGLE, "1034:5047128905252934")


def test_weibo_p_page_home_is_a_profile():
    r = classify("https://weibo.com/p/1005055644764907/home?from=page_100505")
    assert (r.platform, r.kind) == (Platform.WEIBO, LinkKind.PROFILE)
    assert r.ident == "5644764907"      # the uid behind the 100505 page-type prefix


def test_instagram_share_links_are_short_links():
    assert classify("https://www.instagram.com/share/reel/_abc123/").kind is LinkKind.SHORT
    assert classify("https://www.instagram.com/share/p/abc/").kind is LinkKind.SHORT
    assert classify("https://www.instagram.com/reel/Cxyz123/").kind is LinkKind.SINGLE


def test_bilibili_canonical_url_rewrites_lookalike_hosts():
    from cozone.engines.bilibili_engine import canonical_url

    assert canonical_url("https://xbilibili.com/bangumi/play/ss1?p=2") == "https://www.bilibili.com/bangumi/play/ss1?p=2"
    assert canonical_url("https://evil.example/list/1") == "https://www.bilibili.com/list/1"
    assert canonical_url("https://www.bilibili.com/bangumi/play/ss1") == "https://www.bilibili.com/bangumi/play/ss1"
    assert canonical_url("https://t.bilibili.com/123") == "https://t.bilibili.com/123"


def test_x_third_party_ids_must_be_digits():
    from cozone.engines.x_engine import _tweet_id

    assert _tweet_id("/../../../pwn", "123") == "123"
    assert _tweet_id("..\\..\\pwn", "123") == "123"
    assert _tweet_id(456, "123") == "456"
    assert _tweet_id(None, "123") == "123"
