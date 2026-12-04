"""vhub_missav: pure URL builders / parsers over the real missav.ws fixture.

The fixture (``fixtures/vhub/missav_list.html``) was saved from the live page by
the W1 G2 probe — parsing it here proves the card regex against the real DOM
shape with zero network use (house rule: 测试套件零公网请求).
"""
from __future__ import annotations

from pathlib import Path
import re

from cozone.core import vhub_missav as vm

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "vhub" / "missav_list.html"


def _cards() -> list[vm.MissAvCard]:
    assert FIXTURE.exists(), f"missing fixture: {FIXTURE}"
    return vm.parse_cards_html(FIXTURE.read_text(encoding="utf-8"))


def test_parse_fixture_card_count_and_shape() -> None:
    cards = _cards()
    assert 10 <= len(cards) <= 36, f"expected a catalog page, got {len(cards)}"
    for card in cards:
        assert card.url.startswith("https://missav.ws/"), card.url
        assert card.cover.startswith("https://d.surrit.com/"), card.cover
        assert "cover-t.jpg" in card.cover, card.cover


def test_parse_fixture_fields() -> None:
    cards = _cards()
    first = cards[0]
    assert re.fullmatch(r"\d+:\d{2}(:\d{2})?", first.duration), first.duration
    assert first.badge, "first card should carry a badge (中文字幕 page)"
    assert first.title, "first card should carry a title"
    titles = sum(1 for c in cards if c.title)
    assert titles >= len(cards) * 0.9, "most cards must parse a title"
    durations = sum(1 for c in cards if c.duration)
    assert durations >= len(cards) * 0.9, "most cards must parse a duration"
    badges = sum(1 for c in cards if c.badge)
    assert badges >= len(cards) * 0.5, "the 中文字幕 list should carry badges"
    previews = [c for c in cards if c.preview]
    assert previews and previews[0].preview.endswith("preview.mp4")


def test_parse_cards_js_payloads() -> None:
    payload = (
        '[{"url":"https://missav.ws/hmn-916-chinese-subtitle",'
        '"cover":"https://d.surrit.com/hmn-916-chinese-subtitle/cover-t.jpg",'
        '"preview":"https://d.surrit.com/hmn-916-chinese-subtitle/preview.mp4",'
        '"title":"HMN-916","duration":"2:37:54","badge":"中文字幕"},'
        '{"url":"https://missav.ws/x","cover":"data:image/png;base64,xxx","title":"x"},'
        '{"url":"","cover":"https://d.surrit.com/a/cover-t.jpg"}]'
    )
    cards = vm.parse_cards_js(payload)
    assert len(cards) == 1
    assert cards[0].duration == "2:37:54" and cards[0].badge == "中文字幕"
    assert vm.parse_cards_js("not json") == []
    assert vm.parse_cards_js(None) == []
    assert vm.parse_cards_js("[null, 3, []]") == []


def test_url_builders() -> None:
    assert vm.list_url("chinese-subtitle") == "https://missav.ws/dm278/chinese-subtitle"
    assert vm.list_url("chinese-subtitle", 3).endswith("chinese-subtitle?page=3")
    assert vm.list_url("new", 1) == "https://missav.ws/new"
    assert vm.list_url("today-hot", 2) == "https://missav.ws/dm301/today-hot?page=2"
    assert vm.list_url("unknown-cat") == "https://missav.ws/dm278/chinese-subtitle"
    assert vm.search_url("中文 字") == "https://missav.ws/search?q=%E4%B8%AD%E6%96%87%20%E5%AD%97"
    assert vm.detail_url("hmn-916-chinese-subtitle") == "https://missav.ws/hmn-916-chinese-subtitle"


def test_parse_m3u8_js() -> None:
    payload = '["https://c.surrit.com/abc/playlist.m3u8", "https://x/e.m3u8"]'
    assert vm.parse_m3u8_js(payload) == payload.strip("[]").replace('"', "").split(", ")
    assert vm.parse_m3u8_js("[]") == []
    assert vm.parse_m3u8_js("bad") == []
    assert vm.parse_m3u8_js(None) == []


def test_interstitial_title_markers() -> None:
    assert vm.is_interstitial_title("請稍候五秒")
    assert vm.is_interstitial_title("Just a moment...")
    assert vm.is_interstitial_title("")
    assert not vm.is_interstitial_title("中文字幕 AV 在線看 - MissAV")
    assert not vm.is_interstitial_title("HMN-916 - MissAV")


def test_categories_table_is_consistent() -> None:
    keys = [k for k, _, _ in vm.CATEGORIES]
    assert len(keys) == len(set(keys))
    assert set(vm.CATEGORY_KEYS) == set(keys)
    assert "chinese-subtitle" in vm.CATEGORY_KEYS
