"""Per-platform proxy policy (v0.7): ``Settings.proxy_for`` follows ``proxy_policy[platform]`` --
"global" (今天的行为: 手填 > 系统代理 > 直连), "direct" (never a proxy, even with a system proxy on) and
"custom" (a validated http(s):// or socks5(h):// URL per platform); ``Settings.load`` fills the fields for
an old settings.json, coerces junk and demotes an unusable custom URL to global with a ``load_errors``
note; ``HealthProbe`` accepts the policy callable so probes use the same proxy as real tasks.  Offline,
isolated %APPDATA% (``fresh_appdata``), the registry-based system proxy is monkeypatched.
"""
from __future__ import annotations

import json

import pytest

from cozone.core import health as H
from cozone.core import settings as SET
from cozone.core.settings import PLATFORMS, Settings, normalize_proxy_url

SYS = "http://127.0.0.1:7890"


@pytest.fixture
def sysproxy(monkeypatch):
    """The Windows system proxy as seen by Settings (None = 未开启)."""
    state = {"url": SYS}
    monkeypatch.setattr(SET, "system_proxy", lambda: state["url"])
    return state


# ====================================================================== URL validation
@pytest.mark.parametrize("url, want", [
    ("http://127.0.0.1:7890", "http://127.0.0.1:7890"),
    ("  https://proxy.local:8443/ ", "https://proxy.local:8443/"),
    ("socks5://127.0.0.1:1080", "socks5://127.0.0.1:1080"),
    ("socks5h://user:pw@10.0.0.2:1080", "socks5h://user:pw@10.0.0.2:1080"),
    ("http://proxy.example.com", "http://proxy.example.com"),
    ("", None), ("   ", None), (None, None), (7890, None),
    ("127.0.0.1:7890", None),                 # no scheme
    ("ftp://127.0.0.1:21", None),             # wrong scheme
    ("socks4://127.0.0.1:1080", None),
    ("http://", None),                        # no host
    ("http://127.0.0.1:abc", None),           # bad port
    ("http://127.0.0.1:99999", None),
    ("http://127.0.0.1:7890/path", None),     # a proxy has no path / query
    ("http://127.0.0.1:7890?x=1", None),
    ("http://127.0.0.1 :7890", None),         # whitespace inside
])
def test_normalize_proxy_url(url, want):
    assert normalize_proxy_url(url) == want


# ====================================================================== policies
def test_default_policy_is_global_and_equals_effective_proxy(sysproxy):
    s = Settings()
    assert s.proxy_policy == {p: "global" for p in PLATFORMS} and s.proxy_custom == {p: "" for p in PLATFORMS}
    for p in PLATFORMS:
        assert s.proxy_for(p) == s.effective_proxy() == SYS
    s.proxy = "http://10.0.0.1:3128"
    assert s.proxy_for("x") == "http://10.0.0.1:3128"
    s.proxy = ""
    s.use_system_proxy = False
    assert s.proxy_for("x") is None
    assert s.proxy_policy_text("x") == "跟随全局"


def test_direct_ignores_global_and_system_proxy(sysproxy):
    s = Settings()
    s.proxy = "http://10.0.0.1:3128"
    s.proxy_policy["weibo"] = s.proxy_policy["bilibili"] = "direct"
    assert s.proxy_for("weibo") is None and s.proxy_for("bilibili") is None
    assert s.proxy_for("instagram") == "http://10.0.0.1:3128", "other platforms keep following the global setting"
    s.proxy = ""
    assert s.effective_proxy() == SYS and s.proxy_for("weibo") is None
    assert s.proxy_policy_text("weibo") == "直连"


def test_custom_uses_its_own_url_and_falls_back_when_invalid(sysproxy):
    s = Settings()
    s.proxy_policy["x"] = "custom"
    s.proxy_custom["x"] = "socks5://127.0.0.1:1080"
    assert s.proxy_for("x") == "socks5://127.0.0.1:1080"
    assert s.proxy_for("threads") == SYS
    assert s.proxy_policy_text("x") == "自定义 socks5://127.0.0.1:1080"
    # an unusable custom URL never reaches a task: global behaviour instead
    for bad in ("", "127.0.0.1:1080", "ftp://x", "http://h:oops"):
        s.proxy_custom["x"] = bad
        assert s.proxy_for("x") == SYS, bad
    sysproxy["url"] = None
    assert s.proxy_for("x") is None
    # an unknown policy value or a broken container behaves like global
    s.proxy_policy["x"] = "whatever"
    assert s.proxy_for("x") is None
    s.proxy_policy = "junk"
    assert s.proxy_for("x") is None
    s.proxy_policy = {"x": "custom"}
    s.proxy_custom = None
    assert s.proxy_for("x") is None


def test_system_proxy_interaction(sysproxy):
    s = Settings()
    s.proxy_policy.update(instagram="global", weibo="direct", x="custom")
    s.proxy_custom["x"] = "http://127.0.0.1:7891"
    # system proxy on
    assert (s.proxy_for("instagram"), s.proxy_for("weibo"), s.proxy_for("x")) == (SYS, None, "http://127.0.0.1:7891")
    # system proxy off: global -> direct, custom still its own node
    sysproxy["url"] = None
    assert (s.proxy_for("instagram"), s.proxy_for("weibo"), s.proxy_for("x")) == (None, None, "http://127.0.0.1:7891")
    # "use system proxy" unticked: same as off
    sysproxy["url"] = SYS
    s.use_system_proxy = False
    assert s.proxy_for("instagram") is None and s.proxy_for("x") == "http://127.0.0.1:7891"


# ====================================================================== load / save
def test_old_settings_json_without_the_fields_loads_with_defaults(fresh_appdata):
    f = fresh_appdata / "settings.json"
    old = {k: v for k, v in json.loads(json.dumps(SET.asdict(Settings()))).items()
           if k not in ("proxy_policy", "proxy_custom", "archive_days", "archive_keep")}
    old["proxy"] = "http://10.0.0.1:3128"
    f.write_text(json.dumps(old, ensure_ascii=False), "utf-8")
    s = Settings.load()
    assert s.load_errors == []
    assert s.proxy_policy == {p: "global" for p in PLATFORMS} and s.proxy_custom == {p: "" for p in PLATFORMS}
    assert s.archive_days == 30 and s.archive_keep == 2000
    assert all(s.proxy_for(p) == "http://10.0.0.1:3128" for p in PLATFORMS)
    s.save()
    data = json.loads(f.read_text("utf-8"))
    assert data["proxy_policy"]["weibo"] == "global" and data["proxy_custom"]["weibo"] == ""
    assert data["archive_days"] == 30 and data["archive_keep"] == 2000


def test_load_coerces_policy_fields(fresh_appdata, sysproxy):
    f = fresh_appdata / "settings.json"
    f.write_text(json.dumps({
        "proxy_policy": {"weibo": "direct", "x": "custom", "instagram": "custom", "threads": 5, "tiktok": "tunnel"},
        "proxy_custom": {"x": " socks5://127.0.0.1:1080 ", "instagram": "127.0.0.1:7890", "bilibili": 42},
        "archive_days": "45", "archive_keep": "lots",
    }, ensure_ascii=False), "utf-8")
    s = Settings.load()
    # valid values kept (URL stripped), missing platforms filled
    assert s.proxy_policy["weibo"] == "direct" and s.proxy_policy["x"] == "custom"
    assert s.proxy_custom["x"] == "socks5://127.0.0.1:1080" and s.proxy_for("x") == "socks5://127.0.0.1:1080"
    assert s.proxy_policy["douyin"] == "global" and s.proxy_custom["douyin"] == ""
    # junk policy -> global, reported; invalid custom URL -> policy global but the text is kept for the dialog
    assert s.proxy_policy["threads"] == "global" and s.proxy_policy["tiktok"] == "global"
    assert s.proxy_policy["instagram"] == "global" and s.proxy_custom["instagram"] == "127.0.0.1:7890"
    assert s.proxy_for("instagram") == SYS
    assert s.proxy_custom["bilibili"] == ""
    assert s.archive_days == 45 and s.archive_keep == 2000
    bad = " ".join(s.load_errors)
    for key in ("proxy_policy.threads", "proxy_policy.tiktok", "proxy_custom.instagram", "proxy_custom.bilibili", "archive_keep"):
        assert key in bad, (key, s.load_errors)
    for key in ("proxy_policy.weibo", "proxy_policy.x", "proxy_custom.x", "proxy_policy.douyin", "archive_days"):
        assert key + " =" not in bad, (key, s.load_errors)
    # the corrected settings load cleanly afterwards
    s.save()
    s2 = Settings.load()
    assert s2.load_errors == [] and s2.proxy_policy == s.proxy_policy and s2.proxy_custom == s.proxy_custom


def test_load_tolerates_non_dict_policy_containers(fresh_appdata):
    (fresh_appdata / "settings.json").write_text(json.dumps({"proxy_policy": "direct", "proxy_custom": ["x"]}), "utf-8")
    s = Settings.load()
    assert s.proxy_policy == {p: "global" for p in PLATFORMS} and s.proxy_custom == {p: "" for p in PLATFORMS}
    bad = " ".join(s.load_errors)
    assert "proxy_policy =" in bad and "proxy_custom =" in bad


# ====================================================================== HealthProbe follows the policy
def test_health_probe_accepts_policy_callable(og_tmp, sysproxy):
    s = Settings()
    s.proxy_policy.update(weibo="direct", x="custom")
    s.proxy_custom["x"] = "http://127.0.0.1:7891"
    seen: dict[str, object] = {}

    def runner(spec, timeout, job=None, on_proc=None):
        seen[spec.platform] = spec.proxy
        return H.ProbeResult(True, None, "ok", 1.0, 0.1)

    probe = H.HealthProbe(proxy=s.proxy_for, runner=runner, out_dir=str(og_tmp / "pt"), timeout=1, parallel=2)
    res = probe.run(["weibo", "x", "instagram"])
    assert set(res) == {"weibo", "x", "instagram"} and all(r.ok for r in res.values())
    assert seen == {"weibo": None, "x": "http://127.0.0.1:7891", "instagram": SYS}
    # a plain string / None still work as before
    assert H.HealthProbe(proxy="http://p:1").proxy_for("x") == "http://p:1"
    assert H.HealthProbe(proxy=None).proxy_for("x") is None and H.HealthProbe(proxy="").proxy_for("x") is None

    def boom(platform):
        raise RuntimeError("policy broke")

    assert H.HealthProbe(proxy=boom).proxy_for("x") is None, "a failing policy means direct, not a crashed probe"
    assert H.HealthProbe(proxy=lambda p: "").proxy_for("x") is None
