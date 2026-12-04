"""Actual Ctrl+V: v0.18 shapes still land alone on fresh lines and undo as one action."""
import pytest

from cozone.core import platforms as PF
from tests.test_v017_paste import app as app, ed as ed, paste_checked, reset


@pytest.mark.parametrize("text,links", [
    ("https://www.instagram.com/p/AbC/?igsh=YWJj==https://x.com/a/status/1",
     ["https://www.instagram.com/p/AbC/?igsh=YWJj==", "https://x.com/a/status/1"]),
    ("[链接](https://x.com/a/status/1)", ["https://x.com/a/status/1"]),
    ("https://x.com/a/status/1复制链接", ["https://x.com/a/status/1"]),
    ("看看 bsky.app/profile/alice.example", ["https://bsky.app/profile/alice.example"]),
])
def test_share_shapes_in_the_real_editor(ed, text, links):
    reset(ed, "已有内容")
    paste_checked(ed, text, "已有内容\n" + "\n".join(links) + "\n", (len(links) + 1, 0, True))


def test_same_line_exact_repeats_are_counted(ed):
    reset(ed)
    ed.place_links("https://x.com/a https://x.com/a")
    assert ed.toPlainText() == "https://x.com/a\n" and ed.results[-1].dup == 1


@pytest.mark.parametrize("text", ["我在 x.com 上看到的", "abc@x.com/alice", "x.com"])
def test_prose_and_email_paste_stay_plain_text(ed, text):
    from tests.test_v017_paste import ctrl_v

    reset(ed)
    before = len(ed.results)
    ctrl_v(ed, text)
    assert ed.toPlainText() == text and len(ed.results) == before


@pytest.mark.parametrize("key,bare", [("niconico", "nicovideo.jp/watch/sm9"), ("pinterest", "pin.it/abc")])
def test_new_platform_bare_links_when_built_in(ed, key, bare):
    if not PF.builtin(key):
        pytest.skip("platform intentionally switched off until its engine is complete")
    reset(ed)
    paste_checked(ed, bare, "https://" + bare + "\n", (1, 0, True))
