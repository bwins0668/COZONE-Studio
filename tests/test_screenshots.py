"""Opt-in: run tests/gui_scripts/screenshots.py on a subset in the dark theme and require that the mechanical
checks (a)–(e) of docs/screenshots/README.md report *zero* violations.

Skipped unless ``OG_SHOTS=1`` is set: the script renders through the *windows* QPA platform (hidden windows,
real fonts) and takes ~60 s for one theme / eight windows.  The output goes to a temp dir, never to
docs/screenshots; regenerating the committed PNGs is a manual step:

    $env:OG_SHOTS = "1"; pytest tests/test_screenshots.py -q          # the gate below
    python -X utf8 tests/gui_scripts/screenshots.py                     # the real thing (docs/screenshots)
"""
from __future__ import annotations

import json
import os

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("OG_SHOTS") != "1",
                                reason="screenshot generation: set OG_SHOTS=1 to enable")

# the windows the gate renders (dark theme); 'update' and 'login' are cheap and come along for the PNG checks
SUBSET = "main,library,subscriptions,health,settings,cookie,maintenance,update,login"
EXPECTED_PNGS = {
    "main.png", "main@1000x640.png",
    "settings_general.png", "settings_concurrency.png", "settings_cookie.png", "settings_network.png",
    "settings_quality.png", "settings_bt.png", "settings_youtube.png",                     # (v0.14: the new pages)
    "subscriptions.png", "subscriptions@default.png", "health.png", "health@default.png",
    "library_list.png", "library_grid.png", "library_grid@default.png",
    "library_new.png", "viewer.png", "viewer@default.png",                       # v0.9 新内容 / 大图浏览
    "cookie.png", "cookie@default.png",
    "maintenance_storage.png", "maintenance_cleanup.png", "maintenance_diag.png", "maintenance_storage@default.png",
    "update.png", "login_manual.png", "login_manager.png",
}
CHECK_KEYS = ("a_toolbar", "b_text_fits", "c_contrast", "d_bounds", "e_white", "f_painted")     # (v0.16: + f)


def _violations(results: dict) -> list[str]:
    out = []
    for name, res in results.items():
        if name.startswith("_"):
            for line in res.get("palette") or []:
                out.append(f"[theme] {line}")
            continue
        for key in CHECK_KEYS:
            for line in res.get(key) or []:
                out.append(f"{name} ({key[0]}) {line}")
    return out


def test_screenshot_checks_have_zero_violations(run_gui_script, og_tmp):
    out = og_tmp / "shots"
    log = run_gui_script("screenshots.py", "SCREENSHOTS OK", "--out", str(out), "--themes", "dark",
                         "--only", SUBSET, "--no-readme", "--platform", "windows", timeout=600,
                         env_extra={"OG_SHOTS_PLATFORM": "windows"})
    assert "theme dark" in log
    names = {p.name for p in (out / "dark").glob("*.png")}
    assert EXPECTED_PNGS <= names, EXPECTED_PNGS - names
    for p in (out / "dark").glob("*.png"):
        assert p.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n", p
        assert p.stat().st_size > 5000, p
    data = json.loads((out / "checks.json").read_text("utf-8"))
    res = data["dark"]["results"]
    assert res["main"]["size"] == [1280, 800]
    assert isinstance(res["main"]["a_toolbar"], list) and isinstance(res["main"]["e_white"], list)
    assert "palette" in res["_theme"]
    assert not (out / "README.md").exists()                                  # --no-readme
    # the gate: every mechanical check of every rendered window (and the theme-level colour check) is clean
    bad = _violations(res)
    assert not bad, "mechanical check violations:\n  " + "\n  ".join(bad)


# v0.14: tests/gui_scripts/shots_v014.py - BT / YouTube rows, the new settings pages, the notice, the file list and
# 「BT 未完成的数据」, both themes, with its row-fit and no-scroll-bar checks in (b)
V014_PAGES = ("concurrency", "network", "quality", "bt", "youtube")
V014_PNGS = {"main_v014.png", "main_v014@1000x640.png", "bt_notice@default.png", "bt_files@default.png",
             "bt_files.png", "bt_files_noroom@default.png", "bt_files_save@default.png",  # (v0.14 review: 保存选择)
             "maintenance_bt@default.png", "maintenance_bt.png"} | {
    f"settings_v014_{t}{s}.png" for t in V014_PAGES for s in ("", "@default")}


def test_v014_screenshots_have_zero_violations(run_gui_script, og_tmp):
    out = og_tmp / "shots_v014"
    log = run_gui_script("shots_v014.py", "V014 SHOTS OK", "--out", str(out), "--themes", "light,dark",
                         "--platform", "windows", timeout=600, env_extra={"OG_SHOTS_PLATFORM": "windows"})
    assert f"V014 SHOTS OK: {2 * len(V014_PNGS)} png" in log
    data = json.loads((out / "checks.json").read_text("utf-8"))
    bad = []
    for theme in ("light", "dark"):
        assert V014_PNGS <= {p.name for p in (out / theme).glob("*.png")}, theme
        assert data[theme]["results"]["main_v014@1000x640"]["size"] == [1000, 640]
        bad += [f"{theme}: {line}" for line in _violations(data[theme]["results"])]
    assert not bad, "mechanical check violations:\n  " + "\n  ".join(bad)
    # (v0.14 review known (d): each theme on its own clean %APPDATA% - the dark window restored the light one's rows)
    assert data["dark"]["results"]["_rows"] == data["light"]["results"]["_rows"] == {"n": 10, "paused": False}, \
        (data["light"]["results"]["_rows"], data["dark"]["results"]["_rows"])
    # (known (c) / ux_docs-7: the deep BT folder and the four 「BT 未完成的数据」 rows are checked as well)
    assert {"deep_bt_folder", "maintenance_bt_four_rows"} <= set(data["dark"]["results"])
