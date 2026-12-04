"""The real hidden browser (engines/xhs_browser.XhsBrowser) against a local fake 小红书 profile page, offline.

tests/tools/xhs_browser_selftest.py runs in a child process (QtWebEngine never loads into pytest): one browser
works through six scenarios, each with its own local server.  Checked: the login cookie reaches the site, the
page's own server-rendered notes come first (with the pinned flag), scrolling makes the page ask for every
further page until ``has_more`` is false (95 notes, in order, no duplicates), ``user/me`` (and the page state's
``loggedIn``) tells a visitor from a login, a rednote-style ``new Set([])`` in the page state parses, the profile
data comes from ``user/otherinfo`` when the state has none, an API refusal (-101) / a 461 captcha half-way / a
redirect to the login page are reported, and a page that says there is no more stops the listing.
v0.12: a render process killed while the page is scrolled is noticed within seconds (``Batch.crashed``; the engine
ends the listing as an interruption, tests/test_xhs_engine.py), and the next listing loads the page again.
v0.13: the real engine listing over the real browser killed at the same depth twice, 7 hours apart, writes that depth
into the marker and rests; each batch's memory reading matches an outside sample of the render process within 10 %
and counts the page's own cards; a renderer past ``MEM_CAP_MB`` stops the scrolling.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tests" / "tools" / "xhs_browser_selftest.py"


def _webengine() -> bool:
    try:
        import importlib.util

        return importlib.util.find_spec("PySide6.QtWebEngineWidgets") is not None
    except (ImportError, ValueError):
        return False


pytestmark = pytest.mark.skipif(not _webengine(), reason="QtWebEngine (完整版组件) 未安装")


@pytest.fixture(scope="module")
def results(tmp_path_factory) -> dict:
    appdata = tmp_path_factory.mktemp("xhs_appdata")
    import os

    env = dict(os.environ, PYTHONPATH=str(ROOT), QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8",
               PYTHONUTF8="1", APPDATA=str(appdata), OG_TEST_HOME=str(appdata))
    p = subprocess.run([sys.executable, "-X", "utf8", str(TOOL), "full", "guest", "captcha", "nomore",
                        "login_redirect", "csr", "timeout", "crash",               # v0.11 G4: + timeout, v0.12: + crash
                        "crash_marker", "mem", "memcap"],                         # v0.13
                       cwd=str(ROOT), env=env, capture_output=True, timeout=360)
    out = p.stdout.decode("utf-8", "replace")
    assert p.returncode == 0 and "XHS_SELFTEST_DONE" in out, \
        f"exit {p.returncode}\n{out}\n{p.stderr.decode('utf-8', 'replace')[-3000:]}"
    res = {}
    for line in out.splitlines():
        if line.startswith("{"):
            d = json.loads(line)
            res[d["scenario"]] = d
    return res


def test_whole_profile_is_listed_by_scrolling(results):
    r = results["full"]
    b = r["begin"]
    assert b["nickname"] == "本地测试" and b["posted"] == 95 and b["cards"] == 30 and b["has_more"] is True
    assert b["guest"] is False and b["me"] == "小号" and b["sticky_first"] and not b["issue"]
    assert [s["cards"] for s in r["steps"]] == [30, 30, 5] and r["steps"][-1]["has_more"] is False
    assert r["n_ids"] == r["unique"] == 95 and r["in_order"] and r["api_tokens"] == 65
    assert r["seen"]["cookie"] and r["seen"]["posted"] == 3 and r["seen"]["profile"] == 1 and r["n_cookies"] == 1


def test_visitor_is_reported(results):
    r = results["guest"]
    assert r["begin"]["guest"] is True
    assert r["steps"] and r["steps"][-1]["issue"] == "login"
    assert r["engine_error"] == "need_login"                     # v0.11 G4: the engine says 需要登录


def test_captcha_half_way_is_reported(results):
    r = results["captcha"]
    assert [s["cards"] for s in r["steps"]] == [30, 0] and r["steps"][-1]["issue"] == "captcha"
    assert r["n_ids"] == 60
    assert r["engine_error"] == "need_verify"                    # v0.11 G4: logged in -> 需要验证, no retry


def test_whole_profile_time_cap(results):
    """v0.11 G4: past LIST_TIMEOUT list_next no longer scrolls (the 20-minute cap of a logged-in listing)."""
    r = results["timeout"]
    assert r["begin"]["cards"] == 30 and r["begin"]["has_more"] is True
    assert r["steps"] == [{"cards": 0, "has_more": False, "idle": False, "issue": "", "pages": r["steps"][0]["pages"],
                           "timed_out": True}]
    assert r["n_ids"] == 30 and r["engine_error"] == ""


def test_structure_samples_hold_no_values(results):
    """v0.11 G4: the answers the page received were kept as structure only (engines/capture.py)."""
    r = results["captures"]
    assert r["files"] >= 3 and {"user_posted", "user_me", "user_otherinfo"} <= set(r["endpoints"])
    assert r["leaked"] == []


def test_page_without_more_stops(results):
    r = results["nomore"]
    assert [s["has_more"] for s in r["steps"]] == [False] and r["n_ids"] == 60


def test_profile_data_from_the_api_when_the_page_state_has_none(results):
    r = results["csr"]
    assert r["begin"]["nickname"] == "接口昵称" and r["begin"]["posted"] == 95 and r["begin"]["cards"] == 30
    assert r["n_ids"] == 95


def test_redirect_to_login_is_reported(results):
    r = results["login_redirect"]
    assert r["begin"]["issue"] == "login" and r["begin"]["url_path"] == "/login" and r["begin"]["cards"] == 0
    assert r["engine_error"] == "need_login"                     # v0.11 G4


def test_a_killed_render_process_is_noticed_within_seconds(results):
    """v0.12 (a planning probe): renderProcessTerminated fires, list_next returns at once
    instead of waiting for its time-outs (v0.11: 「页面滚动没有加载出更多笔记」 after every wait ran out)."""
    r = results["crash"]
    assert r["begin"]["cards"] == 30 and r["begin"]["pid"] and not r["begin"]["crashed"]
    assert r["next"]["crashed"] and r["next"]["has_more"] is False and r["next"]["cards"] == 0
    assert r["next"]["secs"] < 5 and r["next"]["why"]
    assert r["again"]["crashed"] and r["again"]["secs"] < 0.5
    assert r["reopen"]["cards"] == 30 and not r["reopen"]["crashed"] and r["reopen"]["new_pid"]


def test_a_page_that_dies_at_the_same_depth_rests(results):
    """v0.13: the real engine listing over the real browser, the render process killed at the second scroll (60 notes)
    in two full scans 7 hours apart: the marker records the depth, the folder rests, and the incremental update after
    it never scrolls (v0.12: every update scrolled with the 小号 to the crash again)."""
    first, second, third = results["crash_marker"]["runs"]
    assert first["crashed"] and first["scrolls"] == 2
    assert (first["kind"], first["depth"], first["stuck"], first["resting"]) == ("interrupted", 60, 1, False)
    assert second["crashed"] and second["scrolls"] == 2
    assert (second["depth"], second["stuck"], second["resting"]) == (60, 2, True) and second["rest_told"]
    assert third["scrolls"] == 0 and not third["crashed"] and third["resting"] and third["resting_note"]


def test_the_page_memory_matches_an_outside_sample(results):
    """v0.13: each batch's reading (renderer private bytes, note cards in the page) - what the engine logs - is within
    10 % of a sample of the render process taken right after it; the card count is the page's own."""
    r = results["mem"]
    rows = r["rows"]
    assert len(rows) >= 5 and rows[-1]["listed"] == 300 and r["covers"] > 0
    for row in rows:
        mb, outside = row["mem"]["mb"], row["outside"]
        assert mb and outside and abs(mb - outside) <= 0.10 * outside, row
        assert row["mem"]["cards"] == row["listed"], row
    assert rows[-1]["mem"]["mb"] > rows[0]["mem"]["mb"], "the page grows with its covers"


def test_a_renderer_past_the_memory_cap_stops_the_scrolling(results):
    r = results["memcap"]
    assert r["begin_cards"] == 30 and r["mem_full"] and r["has_more"] is False and r["cards"] == 0
    assert r["asked"] == 0, "no further page was asked for"
