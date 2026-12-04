"""v0.93.1: WEBTOON as a comic source (fake pages only)."""
from __future__ import annotations

import pytest

from cozone.core import comic_models as C
from cozone.core import comic_webtoon as W
from test_v093_comic_core import Clock, GO, Response, http, kind, png

WORK = "thriller/i-dare-you/9981"
IMG = "https://webtoon-phinf.pstatic.net/2026/a_{}.png"


def card(n, title, *, bad=False, cover="https://swebtoon-phinf.pstatic.net/c.jpg?type=q90"):
    return (f'<li><a href="https://www.webtoons.com/zh-hant/thriller/w-{n}/list?title_no={n}" class="link">'
            f'<div data-title-unsuitable-for-children="{"true" if bad else "false"}"><img loading="lazy" src="{cover}" alt=""></div>'
            f'<div class="genre">驚悚</div><strong class="title">{title}</strong></a></li>')


LIST = ('<meta property="og:title" content="丟臉 &amp; 遊戲"/><meta property="og:image" content="https://swebtoon-phinf.pstatic.net/c.jpg"/>'
        '<meta property="og:description" content="簡介\n第二行"/><meta property="com-linewebtoon:webtoon:author" content="甲 / 乙" />'
        + "".join(f'<li data-episode-no="{n}"><span class="subj"><span>第{n}話 &lt;b&gt;</span></span></li>' for n in (152, 151)))
VIEW = "".join(f'<img class="_images" data-url="{IMG.format(i)}?type=q90">' for i in range(3))


def source(*answers):
    clock, calls = Clock(), []
    todo = list(answers)

    def net(method, url, *, max_bytes, cancel=None, body=None, timeout=30, referer=""):
        calls.append((url, referer))
        a = todo.pop(0)
        if isinstance(a, tuple):
            return a
        return 200, {}, a.encode() if isinstance(a, str) else a

    s = W.WebtoonSource(http=net, clock=clock, sleep=clock.sleep, weekday=lambda: 1)
    return s, calls, clock


def test_building_asks_nothing_and_today_is_the_weekday():
    s, calls, _ = source(card(1, "甲"))
    assert calls == []
    r = s.search("", 1, GO)
    assert calls[0][0] == "https://www.webtoons.com/zh-hant/originals/tuesday"
    assert (r.items[0].id, r.items[0].title, r.items[0].subtitle) == ("thriller/w-1/1", "甲", "驚悚")
    assert r.items[0].cover == "https://swebtoon-phinf.pstatic.net/c.jpg?type=q90"


def test_age_marked_works_and_foreign_covers_are_left_out():
    s, _, _ = source(card(1, "甲", bad=True) + card(2, "乙", cover="https://evil.example/c.jpg") + card(3, ""))
    items = s.search("", 1, GO).items
    assert [(i.title, i.cover) for i in items] == [("乙", ""), ("未命名", "https://swebtoon-phinf.pstatic.net/c.jpg?type=q90")]


def test_the_catalogue_is_kept_for_an_hour_and_paged_locally():
    s, calls, clock = source("".join(card(i, f"T{i}") for i in range(1, 100)), card(1, "新"))
    a, b, c = (s.search("", n, GO) for n in (1, 2, 3))
    assert (len(a.items), len(b.items), len(c.items)) == (48, 48, 3) and (a.has_next, b.has_next, c.has_next) == (True, True, False)
    assert len(calls) == 1
    clock.t += W.TTL
    assert s.search("", 1, GO).items[0].title == "新"


def test_search_is_local_over_every_shelf_and_folds_traditional_letters():
    pages = [card(i + 1, t) for i, t in enumerate(("戀愛要溫柔", "B", "C", "D", "E", "F", "G", "學園 戀愛"))]
    s, calls, _ = source(*pages)
    got = s.search("恋爱", 1, GO)
    assert [i.title for i in got.items] == ["學園 戀愛", "戀愛要溫柔"] or {i.title for i in got.items} == {"學園 戀愛", "戀愛要溫柔"}
    assert len(calls) == 8 and not any("search" in u for u, _r in calls)
    s.search("b", 1, GO)
    assert len(calls) == 8


def test_an_unreadable_page_is_an_error_not_an_empty_shelf():
    s, _, _ = source("<html></html>")
    assert kind(s.search, "", 1, GO) == "network"
    s, _, _ = source()
    s.category = "../x"
    assert kind(s.search, "", 1, GO) == "missing"


def test_detail_and_numbered_chapters_use_one_list_page():
    s, calls, _ = source(LIST)
    d = s.detail(WORK, GO)
    assert (d.item.title, d.authors, d.description) == ("丟臉 & 遊戲", ("甲", "乙"), "簡介\n第二行")
    one, two = s.chapters(WORK, 1, GO), s.chapters(WORK, 2, GO)
    assert (len(one.chapters), one.has_next, len(two.chapters), two.has_next) == (100, True, 52, False)
    assert one.chapters[0].title == "第 1 话" and two.chapters[-1].title == "第152話 <b>"
    assert calls == [("https://www.webtoons.com/zh-hant/thriller/i-dare-you/list?title_no=9981", "")]
    assert "page=" not in calls[0][0]                                   # robots.txt closes page=1 and what begins so


def test_pages_and_pictures_carry_the_referer_only_to_the_picture_host():
    s, calls, _ = source(VIEW, png(3, 4))
    p = s.pages(WORK + "#7", GO)
    assert len(p) == 3 and s.read(p[1], GO) == png(3, 4)
    assert calls == [("https://www.webtoons.com/zh-hant/thriller/i-dare-you/ep/viewer?title_no=9981&episode_no=7", ""),
                     (IMG.format(1) + "?type=q90", "https://www.webtoons.com/")]


@pytest.mark.parametrize("bad", ["", "a/b", "a/b/x", "../b/1", "A/b/1", WORK + "/x", WORK + "?x=1", None, "a/b/1#2"])
def test_only_plain_work_ids_reach_the_network(bad):
    s, calls, _ = source()
    assert kind(s.detail, bad, GO) == "missing" and kind(s.chapters, bad, 1, GO) == "missing" and calls == []


@pytest.mark.parametrize("bad", ["", WORK, WORK + "#", WORK + "#x", WORK + "#1&x", "../a/b/1#1", None])
def test_only_plain_chapter_ids_reach_the_network(bad):
    s, calls, _ = source()
    assert kind(s.pages, bad, GO) == "missing" and calls == []


@pytest.mark.parametrize("url", ["http://webtoon-phinf.pstatic.net/a.png", "https://evil.example/a.png", "https://webtoon-phinf.pstatic.net.evil/a",
                                 "https://u@webtoon-phinf.pstatic.net/a", "https://webtoon-phinf.pstatic.net:8443/a", "https://webtoon-phinf.pstatic.net:x/a",
                                 "//webtoon-phinf.pstatic.net/a"])
def test_pictures_come_from_the_two_hosts_only(url):
    s, calls, _ = source(f'<img class="_images" data-url="{url}">')
    assert kind(s.pages, WORK + "#1", GO) == "external"
    assert kind(s.cover, url, GO) == "missing" and len(calls) == 1


def test_names_with_spaces_and_foreign_letters_are_encoded():
    s, _, _ = source(card(1, "甲", cover="https://webtoon-phinf.pstatic.net/1/4) 图 8.jpg?type=q90"))
    assert s.search("", 1, GO).items[0].cover == "https://webtoon-phinf.pstatic.net/1/4)%20%E5%9B%BE%208.jpg?type=q90"


def test_a_redirect_is_followed_inside_the_site_only():
    here = "https://www.webtoons.com/zh-hant/thriller/i-dare-you/第1話/viewer?title_no=9981&episode_no=1"
    s, calls, _ = source((301, {"location": here}, b""), VIEW)
    assert len(s.pages(WORK + "#1", GO)) == 3 and calls[1][0].isascii()
    for target in ("https://evil.example/zh-hant/x", "http://www.webtoons.com/zh-hant/x", "https://www.webtoons.com/en/x", "//evil.example/zh-hant/"):
        s, calls, _ = source((302, {"location": target}, b""))
        assert kind(s.pages, WORK + "#1", GO) == "unsafe" and len(calls) == 1
    s, _, _ = source(*[(301, {"location": here}, b"")] * 3)
    assert kind(s.pages, WORK + "#1", GO) == "network"


@pytest.mark.parametrize("target", ["https://www.webtoons.com/zh-hant/ageGate?x=1", "https://www.webtoons.com/member/login"])
def test_an_age_check_or_login_is_left_to_the_site(target):
    s, calls, _ = source((302, {"location": target}, b""))
    assert kind(s.pages, WORK + "#1", GO) == "external" and len(calls) == 1


@pytest.mark.parametrize("status, want", [(404, "missing"), (500, "network"), (403, "limited"), (429, "limited")])
def test_page_status(status, want):
    s, calls, clock = source((status, {}, b""))
    assert kind(s.search, "", 1, GO) == want
    if want == "limited":
        clock.t += 599
        assert kind(s.search, "", 1, GO) == "limited" and kind(s.cover, IMG.format(1), GO) == "limited" and len(calls) == 1


def test_a_refused_picture_does_not_lock_the_whole_site():
    s, _, _ = source(VIEW, (403, {}, b""), png())
    p = s.pages(WORK + "#1", GO)
    assert kind(s.read, p[0], GO) == "network" and s.read(p[1], GO) == png()


def test_a_chapter_without_pictures_is_asked_for_again_later():
    s, _, _ = source("<html>", VIEW)
    assert kind(s.pages, WORK + "#1", GO) == "external"
    assert len(s.pages(WORK + "#1", GO)) == 3


def test_a_page_index_outside_the_chapter():
    s, calls, _ = source(VIEW)
    s.pages(WORK + "#1", GO)
    assert kind(s.read, C.PageRef(WORK + "#1", 3, ""), GO) == "missing" and kind(s.read, C.PageRef(WORK + "#1", -1, ""), GO) == "missing"


def test_pictures_are_checked_by_content():
    s, _, _ = source(VIEW, b"<html>")
    assert kind(s.read, s.pages(WORK + "#1", GO)[0], GO) == "unsupported"


def test_the_transport_sends_a_referer_only_when_asked():
    h, seen = http(Response())
    h("GET", "https://a.example/", max_bytes=9, referer="https://r.example/")
    h("GET", "https://a.example/", max_bytes=9)
    assert seen[0]["headers"]["Referer"] == "https://r.example/" and "Referer" not in seen[1]["headers"]
