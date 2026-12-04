"""小红书 as the 8th platform: registration, settings defaults / round trip / a v0.8 settings.json without it,
Cookie 状态 (``web_session`` on the xiaohongshu.com domain), probe link and the worker's message.  Qt-free."""
from __future__ import annotations

import json
import time

from cozone.core import cookies as CK
from cozone.core import settings as SET
from cozone.core.models import KIND_LABELS, PLATFORM_LABELS, LinkKind, Platform, TaskOptions, TaskSpec
from cozone.core.probe_urls import PLATFORMS as PROBE_PLATFORMS
from cozone.core.probe_urls import PROBE_PROFILE, PROBE_SINGLE
from cozone.core.router import classify
from cozone.core.settings import LOGIN_PLATFORMS, PLATFORMS, Settings, login_cookie_file
from cozone.engines import REGISTRY, get_engine

V08_PLATFORMS = ["instagram", "x", "threads", "weibo", "bilibili", "douyin", "tiktok"]


def test_registered_everywhere():
    assert Platform("xiaohongshu") is Platform.XIAOHONGSHU and PLATFORM_LABELS[Platform.XIAOHONGSHU] == "小红书"
    assert PLATFORMS[:8] == V08_PLATFORMS + ["xiaohongshu"]             # appended: existing rows keep their place
    import tests.test_contracts_v017_platforms as v017                  # (v0.17: only the new platforms may follow)

    v017.declared_append(V08_PLATFORMS + ["xiaohongshu", "youtube"], PLATFORMS)     # (v0.14: youtube after it)
    assert SET.DEFAULT_LIMITS["xiaohongshu"] in (1, 2) and SET.DEFAULT_SLEEP["xiaohongshu"] >= 2.0
    assert set(SET.DEFAULT_SLEEP) == set(PLATFORMS) and set(SET.DEFAULT_LIMITS) == set(PLATFORMS) | {"bt"}
    assert REGISTRY["xiaohongshu"] == "xiaohongshu_engine:XiaohongshuEngine"
    assert get_engine("xiaohongshu").name == "xiaohongshu"
    # (v0.17: the platforms added since have no probe either)
    assert set(PROBE_PLATFORMS) <= set(PLATFORMS)
    from cozone.core.platforms import ADDED

    assert set(PLATFORMS) - set(PROBE_PLATFORMS) <= {"youtube"} | set(ADDED)
    r = classify(PROBE_SINGLE["xiaohongshu"])
    assert r.platform == Platform.XIAOHONGSHU and r.kind == LinkKind.SINGLE and "xsec_token=" in r.url
    # anonymous profiles list nothing downloadable (masked note ids): no profile probe / --network-dry case
    assert "xiaohongshu" not in PROBE_PROFILE
    assert KIND_LABELS[LinkKind.SHORT] == "短链接"


def test_defaults_follow_the_other_domestic_platforms(fresh_appdata):
    s = Settings()
    for table in (s.limits, s.sleep, s.proxy_policy, s.proxy_custom, s.cookies, s.quality_cap):
        assert "xiaohongshu" in table
    assert s.proxy_policy["xiaohongshu"] == s.proxy_policy["weibo"] == "global"
    assert s.proxy_custom["xiaohongshu"] == "" and s.quality_cap["xiaohongshu"] == 0
    assert s.cookies["xiaohongshu"] == {"mode": "auto", "file": "", "browser": "firefox"}
    assert s.cookie_spec("xiaohongshu") is None


def test_round_trip(fresh_appdata, og_tmp):
    f = og_tmp / "xhs_cookies.txt"
    f.write_text("# Netscape HTTP Cookie File\n", "utf-8")
    s = Settings()
    s.limits["xiaohongshu"], s.sleep["xiaohongshu"] = 2, 5.5
    s.quality_cap["xiaohongshu"] = 720
    s.proxy_policy["xiaohongshu"] = "custom"
    s.proxy_custom["xiaohongshu"] = "socks5://127.0.0.1:1080"
    s.cookies["xiaohongshu"] = {"mode": "file", "browser": "firefox", "file": str(f)}
    s.save()
    t = Settings.load()
    assert t.load_errors == []
    assert (t.limits["xiaohongshu"], t.sleep["xiaohongshu"], t.max_height_for("xiaohongshu")) == (2, 5.5, 720)
    assert t.proxy_for("xiaohongshu") == "socks5://127.0.0.1:1080"
    assert t.cookie_spec("xiaohongshu") == {"file": str(f)}
    assert t.proxy_policy_text("xiaohongshu") == "自定义 socks5://127.0.0.1:1080"


def test_v08_settings_file_loads_with_defaults(fresh_appdata):
    """A settings.json written by v0.8 has every per-platform table without 小红书: it loads without a single
    correction, keeps the user's values and fills the new platform with the defaults."""
    v08 = {
        "out_dir": "D:\\下载\\OmniGrab", "max_tasks": 4,
        "limits": {p: 2 for p in V08_PLATFORMS}, "sleep": {p: 1.5 for p in V08_PLATFORMS},
        "proxy": "", "use_system_proxy": True,
        "proxy_policy": {**{p: "global" for p in V08_PLATFORMS}, "weibo": "direct"},
        "proxy_custom": {p: "" for p in V08_PLATFORMS},
        "cookies": {p: {"mode": "auto", "file": "", "browser": "firefox"} for p in V08_PLATFORMS},
        "quality_cap": {**{p: 0 for p in V08_PLATFORMS}, "bilibili": 1080}, "max_file_mb": 500,
    }
    (fresh_appdata / "settings.json").write_text(json.dumps(v08, ensure_ascii=False), "utf-8")
    s = Settings.load()
    assert s.load_errors == []
    assert s.limits["xiaohongshu"] == SET.DEFAULT_LIMITS["xiaohongshu"] and s.limits["weibo"] == 2
    assert s.sleep["xiaohongshu"] == SET.DEFAULT_SLEEP["xiaohongshu"] and s.sleep["x"] == 1.5
    assert s.proxy_policy["xiaohongshu"] == "global" and s.proxy_policy["weibo"] == "direct"
    assert s.proxy_custom["xiaohongshu"] == "" and s.cookies["xiaohongshu"]["mode"] == "auto"
    assert s.quality_cap["xiaohongshu"] == 0 and s.quality_cap["bilibili"] == 1080 and s.max_file_mb == 500
    assert s.out_dir == "D:\\下载\\OmniGrab" and s.max_tasks == 4
    s.save()                                                    # and the next start reads all 8 back unchanged
    again = json.loads((fresh_appdata / "settings.json").read_text("utf-8"))
    assert all("xiaohongshu" in again[k] for k in ("limits", "sleep", "proxy_policy", "proxy_custom", "cookies",
                                                   "quality_cap"))


def _netscape(*rows) -> str:
    lines = ["# Netscape HTTP Cookie File"]
    for dom, name, exp in rows:
        lines.append("\t".join([dom, "TRUE", "/", "TRUE", str(int(exp)), name, "dummy"]))
    return "\n".join(lines) + "\n"


def test_cookie_status_web_session(fresh_appdata):
    s = Settings()
    assert CK.cookie_status("xiaohongshu", s).state == "none"
    assert CK.need_login_hint("xiaohongshu", s) == "（未配置登录 Cookie）"
    f = login_cookie_file("xiaohongshu")
    f.write_text(_netscape((".xiaohongshu.com", "a1", time.time() + 300 * 86400),
                           (".xiaohongshu.com", "web_session", time.time() + 200 * 86400)), "utf-8")
    st = CK.cookie_status("xiaohongshu", s)
    assert (st.state, st.source, st.key_names, st.count) == ("ok", "login", ["web_session"], 2)
    assert st.domains == ["xiaohongshu.com"] and "dummy" not in st.detail()
    # a web_session of another site does not count (domain-checked like every platform)
    f.write_text(_netscape((".douyin.com", "web_session", time.time() + 200 * 86400)), "utf-8")
    assert CK.cookie_status("xiaohongshu", s).state == "missing_key"
    assert set(CK.all_cookie_status(s)) == set(LOGIN_PLATFORMS)
    # a login made from abroad lives on rednote.com (the site sends overseas visitors there)
    f.write_text(_netscape((".rednote.com", "a1", time.time() + 300 * 86400),
                           (".rednote.com", "web_session", time.time() + 200 * 86400)), "utf-8")
    st = CK.cookie_status("xiaohongshu", s)
    assert (st.state, st.key_names, st.domains) == ("ok", ["web_session"], ["rednote.com"])


def test_login_helper_tables_in_step():
    from cozone.gui import login_dialog as ld

    assert ld.LOGIN_URLS["xiaohongshu"].startswith("https://www.xiaohongshu.com/")
    assert ld.SESSION_KEYS["xiaohongshu"] == CK.SESSION_COOKIES["xiaohongshu"][0] == "web_session"
    assert ld.COOKIE_DOMAINS["xiaohongshu"] == CK.SESSION_DOMAINS["xiaohongshu"] == ("xiaohongshu.com", "rednote.com")
    for table in (ld.LOGIN_URLS, ld.COOKIE_DOMAINS, ld.SESSION_KEYS, CK.SESSION_COOKIES, CK.SESSION_DOMAINS):
        assert set(table) == set(LOGIN_PLATFORMS)


def test_worker_unsupported_message_lists_xiaohongshu(og_tmp):
    from cozone.core import worker

    msgs = []

    class Em:
        def log(self, *a, **k):
            pass

        warn = log

        def error(self, msg, **k):
            msgs.append(msg)

        def done(self):
            pass

    worker.run_worker(TaskSpec(url="https://example.com/a", platform="unknown", kind="unknown", out_dir=str(og_tmp),
                               options=TaskOptions()), Em())
    assert msgs and "TikTok / 小红书 / " in msgs[0]          # (v0.14: YouTube / 磁力链接 follow)
