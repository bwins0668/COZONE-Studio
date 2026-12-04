"""Public, login-free links used to check that each platform still works.

Shared by the daily platform health probe (``core/health.py``) and the network test-suite
(``tests/test_e2e_network.py``).  One single-post link per platform (cheap: resolves one item), plus
one profile link where anonymous listing works.  All content is public; probes run with
``TaskOptions.dry_run=True`` and download nothing.
"""
from __future__ import annotations

# platform -> single post / video link
PROBE_SINGLE: dict[str, str] = {
    "bilibili": "https://www.bilibili.com/video/BV1wP4y1P72h",
    "weibo": "https://weibo.com/2803301701/RpdeudrJo",
    "douyin": "https://www.douyin.com/note/7082989087535172896",
    "threads": "https://www.threads.com/@zuck/post/Ddt7cL5EfUG",
    "instagram": "https://www.instagram.com/p/DeAYvsnn4la/",
    "x": "https://x.com/NASA/status/2116256206922616862",
    "tiktok": "https://www.tiktok.com/@nasa/video/7702504724049743117",
    # 小红书 opens a note only with its share token; App share tokens seen in 2026-11 stopped working after
    # ~6-9 weeks, so this link (shared 2026-11-01, an illustrator's wallpaper note) needs a fresh share now and
    # then.  No profile probe: anonymous profile pages mask the note ids (nothing can be listed without login).
    "xiaohongshu": "https://www.xiaohongshu.com/discovery/item/6ae715930000000025019d76"
                   "?xsec_token=CBWQvVe-dyAmakKI5BhniIPEeW50EW_YTvkmVjIYXjXgY=&xsec_source=app_share",
    # v0.14: YouTube's first upload (19 s, 4 requests: watch page, two player API calls, the player JS).  The probe
    # fails like a task does when YouTube changed:
    # JS challenges not solved, or only the visionos client's formats left (engines/youtube_engine.py, dry run).
    # No profile probe: a channel listing is more requests for what the video already shows.
    "youtube": "https://www.youtube.com/watch?v=jNQXAC9IVRw",
}

# platform -> profile link (anonymous listing); Douyin profiles need the full build's signing service
PROBE_PROFILE: dict[str, str] = {
    "bilibili": "https://space.bilibili.com/528182630",
    "weibo": "https://weibo.com/u/2803301701",
    "douyin": "https://www.douyin.com/user/MS4wLjABAAAAQV_pA5lnyzp587JGcMnybVxpK-T0Ogdqeh-QkDAYfUM",
    "threads": "https://www.threads.com/@nasa",
    "instagram": "https://www.instagram.com/nasa/",
    "x": "https://x.com/NASA",
    "tiktok": "https://www.tiktok.com/@nasa",
}

PLATFORMS: tuple[str, ...] = tuple(PROBE_SINGLE)
