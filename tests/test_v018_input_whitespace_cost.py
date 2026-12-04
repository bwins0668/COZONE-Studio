"""Non-timing complexity and literal behavior regressions for the whitespace shortcut.

One all-isspace test loops over codepoints; codepoint count is not a pytest case count.
The old search implementation should fail the 200-link search bound without a timing deadline.
"""
from __future__ import annotations

import re
import sys

import pytest

from cozone.core import router


IG = "https://www.instagram.com/p/AbCdEfGhI/"
X = "https://x.com/alice/status/123456789"
YT = "https://youtu.be/dQw4w9WgXcQ"
MAGNET = ("magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"
          "&dn=name&tr=https://tracker.example/a")
ARCHIVE = "https://web.archive.org/web/20240101/" + IG
BARE = "x.com/alice"


def _split_and_observe_search(text, monkeypatch):
    """Observe all searches only during this direct call; no copied regex/algorithm oracle."""
    searched_lengths = []
    original_re = router.re

    class SearchObserver:
        def __getattr__(self, name):
            return getattr(original_re, name)

        def search(self, pattern, value, *args, **kwargs):
            searched_lengths.append(len(value))
            return original_re.search(pattern, value, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(router, "re", SearchObserver())
        result = router._split_glued(text)
    return result, searched_lengths


def test_two_hundred_newline_urls_do_not_search_growing_prefixes(monkeypatch):
    # A non-whitespace bare-host seam exercises the real fallback and proves the spy is live.
    control, control_searches = _split_and_observe_search(BARE + IG, monkeypatch)
    assert control == BARE + " " + IG
    assert control_searches and max(control_searches) > 0, control_searches

    text = "\n".join(f"https://www.instagram.com/p/Cost{i:07d}/" for i in range(200))
    result, searched_lengths = _split_and_observe_search(text, monkeypatch)
    assert result == text
    assert len(searched_lengths) <= 1, searched_lengths
    assert all(length == 0 for length in searched_lengths), searched_lengths


def test_every_python_whitespace_boundary_preserves_the_original_text_without_rescans(monkeypatch):
    spaces = [chr(codepoint) for codepoint in range(sys.maxunicode + 1) if chr(codepoint).isspace()]
    assert {"\x1c", "\x1d", "\x1e", "\x1f", "\u00a0", "\u3000", "\u2028", "\u2029"} <= set(spaces)
    urls = [f"https://www.instagram.com/p/Space{i:07d}/" for i in range(200)]
    for space in spaces:
        assert re.fullmatch(r"\s", space, re.I), f"U+{ord(space):04X}"
        text = space.join(urls)
        result, searched_lengths = _split_and_observe_search(text, monkeypatch)
        assert result == text, f"U+{ord(space):04X}"
        assert len(searched_lengths) <= 1, (f"U+{ord(space):04X}", searched_lengths)
        assert all(length == 0 for length in searched_lengths), (f"U+{ord(space):04X}", searched_lengths)
        # First scheme with active=None, a real bare host before it, and case-insensitive magnet matching.
        text = space + BARE + space + "MAGNET:" + MAGNET[len("magnet:"):] + space + IG
        assert router._split_glued(text) == text, f"U+{ord(space):04X}"


@pytest.mark.parametrize("text, expected", [
    pytest.param(IG, IG, id="scheme-at-zero"),
    pytest.param("\t" + IG, "\t" + IG, id="active-none-tab"),
    pytest.param("前文 " + IG, "前文 " + IG, id="active-none-prose-space"),
    pytest.param(BARE + "\u3000" + IG, BARE + "\u3000" + IG, id="bare-before-unicode-space"),
    pytest.param(BARE + IG, BARE + " " + IG, id="bare-nonspace-seam"),
    pytest.param(IG + X, IG + " " + X, id="adjacent-no-whitespace"),
    pytest.param(IG + "\n" + X + YT, IG + "\n" + X + " " + YT, id="newline-then-adjacent"),
    pytest.param(IG + X + "\u3000" + YT, IG + " " + X + "\u3000" + YT, id="earlier-out-and-last-retained"),
    pytest.param("https://a.example/?url=" + IG, "https://a.example/?url=" + IG, id="embedded-query-equals"),
    pytest.param("https://weibo.cn/sinaurl?u=" + IG, "https://weibo.cn/sinaurl?u=" + IG, id="explicit-wrapper-query"),
    pytest.param(BARE + "?url=" + IG, BARE + "?url=" + IG, id="bare-embedded-query"),
    pytest.param(IG + "?igsh=YWJjZA==" + X, IG + "?igsh=YWJjZA== " + X, id="base64-padding-adjacency"),
    pytest.param(ARCHIVE, ARCHIVE, id="archive-inner-url"),
    pytest.param("web.archive.org/web/2024/" + IG, "web.archive.org/web/2024/" + IG, id="bare-archive-inner-url"),
    pytest.param(MAGNET, MAGNET, id="magnet-tracker-inner-url"),
    pytest.param(MAGNET + IG, MAGNET + " " + IG, id="magnet-then-glued-url"),
    pytest.param("prefixMAGNET:?xt=urn:btih:" + "0" * 40,
                 "prefix MAGNET:?xt=urn:btih:" + "0" * 40, id="uppercase-magnet-nonspace-prefix"),
    pytest.param("HTTPS://a.example/p\nHTTP://b.example/p", "HTTPS://a.example/p\nHTTP://b.example/p",
                 id="uppercase-http-newline"),
    pytest.param(IG + "\u200b" + X, IG + "\u200b " + X, id="zero-width-is-not-whitespace"),
    pytest.param(IG + "\ufeff" + X, IG + "\ufeff " + X, id="bom-is-not-whitespace"),
])
def test_whitespace_shortcut_keeps_literal_old_boundary_results(text, expected):
    assert router._split_glued(text) == expected


def test_real_extraction_keeps_archive_outer_and_magnet_tracker_identity():
    assert router.extract_urls(ARCHIVE + "\n" + X) == [ARCHIVE, X]
    assert router.extract_urls(MAGNET + "\u3000" + IG) == [MAGNET, IG]
    assert router.classify(X).key() == "x:single:123456789"
    assert router.classify(MAGNET).key() == "bt:single:0123456789abcdef0123456789abcdef01234567"
