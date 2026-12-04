"""Offline security, risk-control, parsing & Studio UI contract tests for CNHiFi (hires.cnhifi.net)."""
from __future__ import annotations

from email.message import EmailMessage
import json
import logging
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from cozone.core import cnhifi_account as CA
from cozone.core import settings as S
from cozone.core.aggregation_sources import SourceRegistry, builtin_sources
from cozone.core.automation_rules import PasswordVaultStore
from cozone.core.cnhifi_music_provider import (
    CnhifiMusicProvider,
    MusicProviderError,
    parse_audio_spec,
    parse_detail_html,
    parse_search_html,
)
from cozone.core.diagnostics import NEVER_NAMES, never_bundled
from cozone.core.media_transport import MediaTransportError, MetadataResponse
from cozone.core.music_playback import streamable
from cozone.core.settings import LOGIN_PLATFORMS, Settings
from cozone.gui.cnhifi_login_dialog import CnhifiLoginDialog
from cozone.gui.music_player import resolve_playback
from cozone.gui.music_workspace import MusicWorkspace
from cozone.gui.studio.accounts_overlay import AccountsDialog
from cozone.gui.studio.engine_host import StudioHost
from cozone.gui.studio.page_discover import DiscoverHubPage


def _app():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _reset_cnhifi_pacing():
    """The pacing lock/timestamp are module-wide (shared by every account instance)."""
    CA._reset_pacing_state()
    yield
    CA._reset_pacing_state()


_SEARCH_HTML = """<!DOCTYPE HTML><html><head><meta charset="utf-8"><title>搜索</title></head><body>
<div class="tuijian_row">
  <a href="/show/?id=138142140140138" class="tuijian_item img-badge-box">
    <img src="https://hires-1317126120.cos.ap-guangzhou.myqcloud.com/demo1.webp" alt="魔杰座 [SHM-CD] 2026日版">
    <div class="zhuanji_title"><span class="vipzs">专享</span> 魔杰座 [SHM-CD] 2026日版</div>
    <div class="zhuanji_zz">周杰伦</div>
    <div class="felx_b"><div class="buhuanhang"><span class="bm">WAV|48kHz/24bit</span></div></div>
  </a>
  <a href="/show/?id=137136133139139" class="tuijian_item img-badge-box">
    <img src="https://hires-1317126120.cos.ap-guangzhou.myqcloud.com/demo2.webp" alt="[Mora原版] 太阳之子">
    <div class="zhuanji_title">[Mora原版] 太阳之子</div>
    <div class="zhuanji_zz">周杰伦</div>
    <div class="felx_b"><div class="buhuanhang"><span class="bm">FLAC|96kHz/24bit</span></div></div>
    <span class="img-badge">免费</span>
  </a>
</div>
</body></html>""".encode("utf-8")

_DETAIL_HTML = """<!DOCTYPE HTML><html><head><meta charset="utf-8"><title>魔杰座</title></head><body>
<div class="w1200">
  <div class="details_name">魔杰座 [SHM-CD] 2026日版</div>
  <div class="from"><a href="/search/?key=周杰伦"><span class="lanse">周杰伦</span></a></div>
  <div class="color333 biaoshi font14"><span class="lanse">WAV|48kHz/24bit</span></div>
  <a href="https://pan.baidu.com/s/1fixtureBaiduShareId?pwd=w98n" target="_blank"><div class="gobuy">立即下载</div></a>
  <div class="details_miaoshu">
    <script type="text/javascript">
      const ap = new APlayer({
        container: document.getElementById('aplayer01'),
        audio: [{
          name: '龙拳测试曲',
          artist: 'WAV|48kHz/24bit',
          url: 'https://cdn.example.test/audition/202692.mp3'
        }]
      });
    </script>
  </div>
  <div class="download" id="bottom">
    <div class="download_title">下载地址 默认解压密码：<input type="text" value="cndsd.com" id="copy"></div>
    <div class="download_btn">
      <a href="https://pan.baidu.com/s/1fixtureBaiduShareId?pwd=w98n" class="go_load">百度网盘</a>
      <a href="https://pan.quark.cn/s/fixtureQuarkId#/list/share?pwd=qk88" class="go_load">夸克网盘</a>
    </div>
  </div>
</div>
</body></html>""".encode("utf-8")

_USER_VIP_HTML = """<!DOCTYPE HTML><html><head><title>VIP会员中心</title></head><body>
<div class="panel">
  <h3>登 录 号: 13800138000</h3>
  <h3>会员级别: <font color=#ff0000>钻石会员</font></h3>
  <a href="?action=logout">退出登录</a>
</div></body></html>""".encode("utf-8")

_LOGGED_OUT_HTML = """<!DOCTYPE html><html><head><title>访问受限</title></head><body>
<div class="mask"><h3>访问受限</h3><p>请登录后再操作，谢谢</p><a href="/user/?action=login">立即前往登录</a></div>
</body></html>""".encode("utf-8")

_RISK_HTML = """<!DOCTYPE html><html><head><title>系统提示</title></head><body>
<p>请求过于频繁，检测到异常访问。</p></body></html>""".encode("utf-8")


def _auth_state(now: float) -> list[dict]:
    long_exp = now + 10 * 86400.0
    short_exp = now + 3600.0
    return [
        {"name": "acc", "value": "fixture-acc", "expires": long_exp},
        {"name": "uid", "value": "fixture-uid", "expires": long_exp},
        {"name": "iiippp", "value": "1", "expires": short_exp},
    ]


def test_diagnostics_excludes_cnhifi_and_zlib_secrets(tmp_path: Path):
    assert "cnhifi_account.bin" in NEVER_NAMES
    assert "zlib_account.bin" in NEVER_NAMES
    assert never_bundled(tmp_path / "cnhifi_account.bin")
    assert never_bundled(tmp_path / "zlib_account.bin")
    assert CA.mask_phone("13800138000") == "138****8000"


def test_cnhifi_login_dpapi_persistence_no_plaintext_secret(tmp_path: Path):
    calls: list[tuple[str, dict]] = []
    now = 1_700_000_000.0

    def fake_exchange(endpoint, params, state, _cancel, _deadline, _proxy):
        calls.append((endpoint, dict(params)))
        exp = now + 3600.0
        if endpoint == "login_page":
            st = [{"name": "ASPSESSIONIDQ", "value": "S1", "expires": exp}]
            return MetadataResponse(CA.LOGIN_URL, b"<html><form id='regForm'></form></html>", "text/html", 200, {}), st
        if endpoint == "login":
            assert params["phone"] == "13800138000"
            assert params["password"] == "fixture-pass-999"
            st = state + [
                {"name": "acc", "value": "tkA", "expires": exp},
                {"name": "uid", "value": "tkU", "expires": exp},
            ]
            return MetadataResponse(CA.LOGIN_URL, b"<script>alert('\xe7\x99\xbb\xe5\xbd\x95\xe6\x88\x90\xe5\x8a\x9f');</script>", "text/html", 200, {}), st
        if endpoint == "user":
            return MetadataResponse(CA.USER_URL, _USER_VIP_HTML, "text/html", 200, {}), state
        raise AssertionError(endpoint)

    acc = CA.CnhifiAccount(root=tmp_path, exchange=fake_exchange, min_interval=0.0, jitter=0.0, now=lambda: now)
    label = acc.login("13800138000", "fixture-pass-999")
    assert "138****8000" in label and "钻石会员" in label
    assert acc.logged_in
    assert acc.vip_level == "钻石会员"
    assert [c[0] for c in calls] == ["login_page", "login", "user"]

    # DPAPI file never holds plaintext password or full unmasked phone
    store_bytes = (tmp_path / CA.STORE_FILENAME).read_bytes()
    assert b"fixture-pass-999" not in store_bytes
    assert b"13800138000" not in store_bytes
    assert b"tkA" not in store_bytes

    # Restored session reloads masked account & VIP badge without network
    restored = CA.CnhifiAccount(root=tmp_path, exchange=fake_exchange, min_interval=0.0, jitter=0.0, now=lambda: now)
    assert restored.logged_in
    assert restored.account_label == "138****8000"
    assert restored.vip_level == "钻石会员"

    restored.logout()
    assert not restored.logged_in
    assert not (tmp_path / CA.STORE_FILENAME).exists()


def test_cnhifi_anti_risk_pacing_caching_daily_cap_and_circuit_breaker(tmp_path: Path):
    clock = [100.0]
    sleeps: list[float] = []
    wall = [1_700_000_000.0]
    network_calls: list[tuple[str, dict]] = []
    mode = ["ok"]

    def fake_sleep(sec: float):
        sleeps.append(sec)
        clock[0] += sec

    def fake_exchange(endpoint, params, state, _cancel, _deadline, _proxy):
        network_calls.append((endpoint, dict(params)))
        clock[0] += 0.05
        if mode[0] == "429":
            raise MediaTransportError("媒体返回HTTP 429")
        if mode[0] == "risk_html":
            return MetadataResponse(CA.ORIGIN + "/search/", _RISK_HTML, "text/html", 200, {}), state
        if mode[0] == "logged_out":
            return MetadataResponse(CA.ORIGIN + "/search/", _LOGGED_OUT_HTML, "text/html", 200, {}), state
        if endpoint == "search":
            return MetadataResponse(CA.ORIGIN + "/search/?key=test", _SEARCH_HTML, "text/html", 200, {}), state
        if endpoint == "show":
            return MetadataResponse(CA.ORIGIN + "/show/?id=138142140140138", _DETAIL_HTML, "text/html", 200, {}), state
        raise AssertionError(endpoint)

    acc = CA.CnhifiAccount(
        root=tmp_path,
        exchange=fake_exchange,
        min_interval=2.5,
        jitter=0.0,
        max_daily=3,
        monotonic=lambda: clock[0],
        now=lambda: wall[0],
        sleep=fake_sleep,
    )
    acc._state = _auth_state(wall[0])
    acc._account_mask = "138****8000"

    # 1. Search -> cached second search hits RAM (0 extra network calls)
    r1 = acc.fetch("search", {"key": "周杰伦"})
    r2 = acc.fetch("search", {"key": "周杰伦"})
    assert r1 is r2
    assert len(network_calls) == 1

    # 2. Show enforces serial >= 2.5s pacing interval
    t_before = clock[0]
    acc.fetch("show", {"id": "138142140140138"})
    assert len(network_calls) == 2
    assert clock[0] - t_before >= 2.5
    assert sleeps

    # 3. Third live request succeeds; fourth exceeds daily budget=3 cleanly
    acc.fetch("search", {"key": "林俊杰"})
    assert acc.daily_requests == 3
    with pytest.raises(CA.CnhifiAccountError) as cap_err:
        acc.fetch("search", {"key": "陈奕迅"})
    assert cap_err.value.code == "daily_cap"
    assert len(network_calls) == 3

    # 4. Advance next day -> resets daily quota, test 429 risk-control circuit breaker
    wall[0] += 86400.0
    mode[0] = "429"
    with pytest.raises(CA.CnhifiAccountError) as rc_err:
        acc.fetch("search", {"key": "邓紫棋"})
    assert rc_err.value.code == "rate_limit"
    assert acc.cooldown_remaining > 1700.0

    # Subsequent calls refused immediately without hitting network while in cooldown
    calls_before = len(network_calls)
    with pytest.raises(CA.CnhifiAccountError) as cd_err:
        acc.fetch("search", {"key": "邓紫棋"})
    assert cd_err.value.code == "cooldown"
    assert len(network_calls) == calls_before

    # Cooldown persisted across reload
    acc_reloaded = CA.CnhifiAccount(root=tmp_path, exchange=fake_exchange, min_interval=0.0, jitter=0.0, now=lambda: wall[0])
    assert acc_reloaded.cooldown_remaining > 1700.0
    acc_reloaded.reset_cooldown()
    assert acc_reloaded.cooldown_remaining == 0.0

    # 5. Logged out HTML clears auth cookies without cooldown loop
    mode[0] = "logged_out"
    with pytest.raises(CA.CnhifiAccountError) as lo_err:
        acc_reloaded.fetch("show", {"id": "137136133139139"})
    assert lo_err.value.code == "logged_out"
    assert not acc_reloaded.logged_in


def test_cnhifi_worker_policy_headers_and_cookie_cap():
    req = {
        "operation": "metadata",
        "url": "https://hires.cnhifi.net/search/?key=%E5%91%A8%E6%9D%B0%E4%BC%A6",
        "referer": "",
        "max_bytes": 1024 * 1024,
        "io_timeout": 10.0,
        "proxy": None,
        "timeout": 20.0,
        "allow_loopback": False,
        "cnhifi_session": {"policy": "cnhifi", "endpoint": "search", "params": {"key": "周杰伦"}, "state": _auth_state(CA.time.time())},
    }
    pol = CA.worker_policy(req)
    hdrs = CA.worker_headers(pol, req["url"])
    assert "Chrome/" in hdrs["User-Agent"]
    assert hdrs["Referer"] == "https://hires.cnhifi.net/"
    assert "acc=fixture-acc" in hdrs["Cookie"]
    assert CA.worker_headers(pol, "https://other.example.com/") == {}

    # Rejects path traversal in show id
    with pytest.raises(CA.CnhifiAccountError):
        CA.worker_policy({
            **req,
            "url": "https://hires.cnhifi.net/show/?id=../etc/passwd",
            "cnhifi_session": {"policy": "cnhifi", "endpoint": "show", "params": {"id": "../etc/passwd"}, "state": []},
        })

    # Merges 22+ ASP session cookies within MAX_COOKIES=48
    msg = EmailMessage()
    for i in range(24):
        msg.add_header("Set-Cookie", f"gs{i}=val{i}; Path=/; Max-Age=3600; Secure")
    resp = SimpleNamespace(headers=msg)
    CA.worker_response(pol, resp, "https://hires.cnhifi.net/search/")
    assert len(CA.worker_result(pol, b"")) == 27


def test_cnhifi_parsers_and_lazy_unauthenticated_provider(tmp_path: Path, monkeypatch):
    # Provider unauthenticated makes ZERO network calls
    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    CA.invalidate_active()
    prov = CnhifiMusicProvider()
    page = prov.search("周杰伦")
    assert page.items == ()
    assert page.warnings and "尚未登录" in page.warnings[0]

    # Audio spec parser
    q = parse_audio_spec("WAV|48kHz/24bit")
    assert q is not None and q.lossless is True and q.sample_rate == 48000 and q.bit_depth == 24 and q.codec == "wav"
    assert parse_audio_spec("DSD64").codec == "dsd"

    # Search parser + detail parser with netdisk + audition preview separation
    items = parse_search_html(_SEARCH_HTML, query="周杰伦")
    assert len(items) == 2
    assert items[0].item_id == "138142140140138"
    assert items[0].title == "魔杰座 [SHM-CD] 2026日版"
    assert items[0].creators == ("周杰伦",)
    assert items[0].formats == ("WAV|48kHz/24bit",)
    assert "cnhifi:tier:vip" in items[0].evidence
    assert "cnhifi:tier:free" in items[1].evidence

    opts = parse_detail_html(_DETAIL_HTML, items[0])
    nd_opts = [o for o in opts if o.format == "netdisk"]
    aud_opts = [o for o in opts if "cnhifi:audition_stream" in o.evidence]
    assert len(nd_opts) == 2  # baidu + quark deduplicated
    assert nd_opts[0].mime == "application/x-cozone-netdisk"
    assert "netdisk_platform:baidu" in nd_opts[0].evidence
    assert "netdisk_pwd:w98n" in nd_opts[0].evidence
    assert "unzip_pwd:cndsd.com" in nd_opts[0].evidence
    assert len(aud_opts) == 1
    assert aud_opts[0].availability == "preview"
    assert not aud_opts[0].downloadable
    assert not streamable(aud_opts[0])

    # Builtin source ordering preserves first 8 music slots for existing UI checks
    ids = [r["id"] for r in builtin_sources("music")]
    assert "cnhifi_music" in ids and "cnhifi_music" not in ids[:8]
    reg = SourceRegistry("music", fetch=lambda *_a, **_k: pytest.fail("constructor network"))
    assert "cnhifi_music" in {p.info.id for p in reg.providers()}
    assert reg.diagnostics() == ()

    # PlaybackResolver falls back cleanly to APlayer audition stream for cnhifi_music
    fake_prov = CnhifiMusicProvider(fetch=lambda *_a, **_k: MetadataResponse(CA.ORIGIN + "/show/?id=138142140140138", _DETAIL_HTML, "text/html"))
    url, label = resolve_playback(items[0], "auto", {"cnhifi_music": fake_prov}, None)
    assert url == "https://cdn.example.test/audition/202692.mp3"
    assert label == "站内试听"


def test_cnhifi_studio_ui_dialogs_and_netdisk_handoff(tmp_path: Path, monkeypatch):
    _app()
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    CA.invalidate_active()

    s = Settings(out_dir=str(tmp_path / "dl"), auto_update_kernel=False, motion_mode="reduced")
    host = StudioHost(s)
    try:
        # 1. AccountsDialog keeps exact grid count while exposing CNHiFi button
        acct_dlg = AccountsDialog(host)
        assert acct_dlg._grid.count() == len(LOGIN_PLATFORMS)
        acct_dlg.close()
        acct_dlg.deleteLater()

        # 2. CnhifiLoginDialog renders StudioDialogHeader & masked login notice
        login_dlg = CnhifiLoginDialog()
        assert login_dlg.state_label.textFormat() == Qt.PlainText
        assert "未登录" in login_dlg.state_label.text()
        login_dlg.close()
        login_dlg.deleteLater()

        # 3. MusicWorkspace + DiscoverHubPage netdisk handoff saves unzip password & admits Baidu share
        disc = DiscoverHubPage(host)
        disc.ensure_tab("music")
        ws = disc.music_workspace()
        assert isinstance(ws, MusicWorkspace)
        assert hasattr(ws, "cnhifi_account_button")

        items = parse_search_html(_SEARCH_HTML, query="周杰伦")
        opts = parse_detail_html(_DETAIL_HTML, items[0])
        choices = ws._choices(items[0], opts)
        assert any("百度网盘" in c.label and "整包转网盘下载" in c.label for c in choices)
        assert any("浏览目录挑单曲" in c.label for c in choices)
        batch_choice = next(c for c in choices if c.options and not c.options[0].option_id.endswith("::pick"))

        admitted: list[tuple] = []
        monkeypatch.setattr(host, "admit_text", lambda line, **kw: admitted.append((line, kw)) or (1, 0, []))
        # Inject minimal AdmissionResult into admissions list passed by _admit_netdisk_hit
        def fake_admit_text(line, **kw):
            adm = kw.get("admissions")
            if isinstance(adm, list):
                adm.append(SimpleNamespace(task_id="task_cn1"))
            admitted.append((line, kw))
            return 1, 0, []

        monkeypatch.setattr(host, "admit_text", fake_admit_text)
        assert ws._enqueue(items[0], batch_choice) is True
        assert len(admitted) == 1
        assert "https://pan.baidu.com/s/1fixtureBaiduShareId" in admitted[0][0]
        assert "w98n" in admitted[0][0]

        vault_entries = PasswordVaultStore(tmp_path).load()
        assert any(e.password == "cndsd.com" for e in vault_entries)

        disc.shutdown()
        disc.close()
        disc.deleteLater()
    finally:
        host.shutdown()


def _search_policy(state: list[dict]) -> dict:
    req = {
        "operation": "metadata",
        "url": "https://hires.cnhifi.net/search/?key=x",
        "referer": "",
        "max_bytes": 1024 * 1024,
        "io_timeout": 10.0,
        "proxy": None,
        "timeout": 20.0,
        "allow_loopback": False,
        "cnhifi_session": {"policy": "cnhifi", "endpoint": "search", "params": {"key": "x"}, "state": state},
    }
    return CA.worker_policy(req)


def _login_exchange(now: float):
    def fake_exchange(endpoint, params, state, _cancel, _deadline, _proxy):
        exp = now + 3600.0
        if endpoint == "login_page":
            return MetadataResponse(CA.LOGIN_URL, b"<html><form id='regForm'></form></html>", "text/html", 200, {}), state
        if endpoint == "login":
            return MetadataResponse(
                CA.LOGIN_URL, b"<script>alert('ok');</script>", "text/html", 200, {}
            ), state + [
                {"name": "acc", "value": "tkA", "expires": exp},
                {"name": "uid", "value": "tkU", "expires": exp},
            ]
        if endpoint == "user":
            return MetadataResponse(CA.USER_URL, _USER_VIP_HTML, "text/html", 200, {}), state
        raise AssertionError(endpoint)

    return fake_exchange


def test_cnhifi_parser_overflow_raises_music_provider_error():
    from cozone.core.cnhifi_music_provider import _Document

    document = _Document()
    with pytest.raises(MusicProviderError):
        for _ in range(30001):
            document.handle_starttag("div", [])


def test_cnhifi_cookie_cap_true_overflow_and_same_host_path_allowlist():
    pol = _search_policy(_auth_state(CA.time.time()))
    msg = EmailMessage()
    for i in range(CA.MAX_COOKIES):
        msg.add_header("Set-Cookie", f"gs{i}=val{i}; Path=/search/; Max-Age=3600; Secure")
    CA.worker_response(pol, SimpleNamespace(headers=msg), CA.ORIGIN + "/search/")
    merged = CA.worker_result(pol, b"")
    assert len(merged) == CA.MAX_COOKIES
    assert any(row["name"] == "gs0" for row in merged)  # same host, any path: accepted

    foreign = EmailMessage()
    foreign.add_header("Set-Cookie", "evil=1; Domain=evil.example; Path=/; Max-Age=3600")
    CA.worker_response(pol, SimpleNamespace(headers=foreign), CA.ORIGIN + "/search/")
    assert all(row["name"] != "evil" for row in CA.worker_result(pol, b""))

    # 49 Set-Cookie headers really exceed MAX_COOKIES=48
    overflow = EmailMessage()
    for i in range(CA.MAX_COOKIES + 1):
        overflow.add_header("Set-Cookie", f"ov{i}=val{i}; Path=/; Max-Age=3600")
    with pytest.raises(CA.CnhifiAccountError):
        CA.worker_response(_search_policy([]), SimpleNamespace(headers=overflow), CA.ORIGIN + "/search/")
    with pytest.raises(CA.CnhifiAccountError):
        CA._state(_auth_state(CA.time.time()) * 17)


def test_cnhifi_login_never_leaks_password_in_errors_or_logs(tmp_path: Path, caplog):
    caplog.set_level(logging.DEBUG)
    secret = "fixture-pass-999"

    def fake_exchange(endpoint, params, state, _cancel, _deadline, _proxy):
        if endpoint == "login_page":
            return MetadataResponse(CA.LOGIN_URL, b"<html><form id='regForm'></form></html>", "text/html", 200, {}), state
        if endpoint == "login":
            return MetadataResponse(CA.LOGIN_URL, "密码错误".encode("utf-8"), "text/html", 200, {}), state
        raise AssertionError(endpoint)

    acc = CA.CnhifiAccount(root=tmp_path, exchange=fake_exchange, min_interval=0.0, jitter=0.0)
    with pytest.raises(CA.CnhifiAccountError) as err:
        acc.login("13800138000", secret)
    assert err.value.code == "bad_credentials"
    assert secret not in str(err.value)
    assert secret not in caplog.text
    store = tmp_path / CA.STORE_FILENAME
    assert not store.exists() or secret.encode("utf-8") not in store.read_bytes()


def test_cnhifi_login_refused_during_risk_cooldown(tmp_path: Path):
    calls: list[str] = []

    def fake_exchange(*_args, **_kwargs):
        calls.append("network")
        raise AssertionError("login must not reach the network during the cooldown")

    acc = CA.CnhifiAccount(root=tmp_path, exchange=fake_exchange, min_interval=0.0, jitter=0.0)
    acc._trip_cooldown()
    assert acc.cooldown_remaining > 0
    with pytest.raises(CA.CnhifiAccountError) as err:
        acc.login("13800138000", "fixture-pass-999")
    assert err.value.code == "cooldown"
    assert calls == []
    assert acc.cooldown_remaining > 0  # the refusal never clears the fuse


def test_cnhifi_login_page_risk_html_trips_fuse(tmp_path: Path):
    def fake_exchange(endpoint, params, state, _cancel, _deadline, _proxy):
        assert endpoint == "login_page"
        return MetadataResponse(CA.LOGIN_URL, _RISK_HTML, "text/html", 200, {}), state

    acc = CA.CnhifiAccount(root=tmp_path, exchange=fake_exchange, min_interval=0.0, jitter=0.0)
    with pytest.raises(CA.CnhifiAccountError) as err:
        acc.login("13800138000", "fixture-pass-999")
    assert err.value.code in ("rate_limit", "captcha")
    assert acc.cooldown_remaining > 1700.0


def test_cnhifi_risk_detection_prefers_status_attribute(tmp_path: Path):
    class _StatusError(MediaTransportError):
        status = 429

    def fake_exchange(*_args, **_kwargs):
        raise _StatusError("opaque upstream failure")

    wall = 1_700_000_000.0
    acc = CA.CnhifiAccount(
        root=tmp_path, exchange=fake_exchange, min_interval=0.0, jitter=0.0, now=lambda: wall
    )
    acc._state = _auth_state(wall)
    with pytest.raises(CA.CnhifiAccountError) as err:
        acc.fetch("search", {"key": "x"})
    assert err.value.code == "rate_limit"
    assert acc.cooldown_remaining > 1700.0


def test_cnhifi_login_persist_failure_degrades_to_ram_session(tmp_path: Path, monkeypatch):
    from cozone.core import proxy_secrets

    def boom(_path, _data):
        raise OSError("fixture disk full")

    monkeypatch.setattr(proxy_secrets, "private_write", boom)
    invalidated: list[bool] = []
    monkeypatch.setattr(CA, "invalidate_active", lambda: invalidated.append(True))
    now = 1_700_000_000.0
    acc = CA.CnhifiAccount(
        root=tmp_path, exchange=_login_exchange(now), min_interval=0.0, jitter=0.0, now=lambda: now
    )
    label = acc.login("13800138000", "fixture-pass-999")
    assert "138****8000" in label
    assert acc.logged_in
    assert invalidated == [True]
    assert not (tmp_path / CA.STORE_FILENAME).exists()


def test_cnhifi_stale_instance_does_not_clobber_newer_login(tmp_path: Path):
    now = 1_700_000_000.0
    exchange = _login_exchange(now)
    stale = CA.CnhifiAccount(root=tmp_path, exchange=exchange, min_interval=0.0, jitter=0.0, now=lambda: now)
    fresh = CA.CnhifiAccount(root=tmp_path, exchange=exchange, min_interval=0.0, jitter=0.0, now=lambda: now)
    fresh.login("13800138000", "fixture-pass-999")
    # The stale instance loaded before the login; its write-back must be refused.
    stale._clear_auth_cookies()
    restored = CA.CnhifiAccount(root=tmp_path, exchange=exchange, min_interval=0.0, jitter=0.0, now=lambda: now)
    assert restored.logged_in


def test_cnhifi_reset_cooldown_persists_when_logged_out(tmp_path: Path):
    wall = 1_700_000_000.0
    acc = CA.CnhifiAccount(root=tmp_path, now=lambda: wall)
    assert not acc.logged_in
    acc._trip_cooldown(120.0)
    assert acc.cooldown_remaining > 0
    reloaded = CA.CnhifiAccount(root=tmp_path, now=lambda: wall)
    assert reloaded.cooldown_remaining > 0
    reloaded.reset_risk_cooldown()
    assert reloaded.cooldown_remaining == 0.0
    again = CA.CnhifiAccount(root=tmp_path, now=lambda: wall)
    assert again.cooldown_remaining == 0.0


def test_cnhifi_persisted_cooldown_is_validated(tmp_path: Path):
    wall = 1_700_000_000.0
    secrets = CA._Secrets()
    path = tmp_path / CA.STORE_FILENAME

    def write(payload: dict) -> None:
        path.write_bytes(secrets.protect(json.dumps(payload).encode("utf-8")).encode("ascii"))

    base = {"schema": CA.SCHEMA, "cookies": [], "daily_date": "", "daily_requests": 0}
    write({**base, "cooldown_until": wall + 10 * 86400.0})
    assert CA.CnhifiAccount(root=tmp_path, now=lambda: wall).cooldown_remaining == 0.0
    write({**base, "cooldown_until": "not-a-number"})
    assert CA.CnhifiAccount(root=tmp_path, now=lambda: wall).cooldown_remaining == 0.0


def test_cnhifi_global_pacing_shared_by_instances(tmp_path: Path):
    clock = [100.0]
    sleeps: list[float] = []
    calls: list[str] = []
    wall = 1_700_000_000.0

    def fake_sleep(sec: float):
        sleeps.append(sec)
        clock[0] += sec

    def fake_exchange(endpoint, params, state, _cancel, _deadline, _proxy):
        calls.append(endpoint)
        clock[0] += 0.05
        return MetadataResponse(CA.ORIGIN + "/show/?id=1", _DETAIL_HTML, "text/html", 200, {}), state

    def make():
        acc = CA.CnhifiAccount(
            root=tmp_path, exchange=fake_exchange, min_interval=2.5, jitter=0.0,
            monotonic=lambda: clock[0], now=lambda: wall, sleep=fake_sleep,
        )
        acc._state = _auth_state(wall)
        return acc

    first, second = make(), make()
    first.fetch("show", {"id": "138142140140138"})
    t0 = clock[0]
    second.fetch("show", {"id": "137136133139139"})
    assert clock[0] - t0 >= 2.5
    assert sleeps
    assert len(calls) == 2


def test_cnhifi_global_io_lock_serializes_instances(tmp_path: Path):
    wall = 1_700_000_000.0
    guard = threading.Lock()
    active = [0]
    peak = [0]

    def fake_exchange(endpoint, params, state, _cancel, _deadline, _proxy):
        with guard:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.15)
        with guard:
            active[0] -= 1
        return MetadataResponse(CA.ORIGIN + "/show/?id=1", _DETAIL_HTML, "text/html", 200, {}), state

    def make():
        acc = CA.CnhifiAccount(root=tmp_path, exchange=fake_exchange, min_interval=0.0, jitter=0.0, now=lambda: wall)
        acc._state = _auth_state(wall)
        return acc

    first, second = make(), make()
    threads = [
        threading.Thread(target=first.fetch, args=("show", {"id": "138142140140138"})),
        threading.Thread(target=second.fetch, args=("show", {"id": "137136133139139"})),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
        assert not thread.is_alive()
    assert peak[0] == 1


def test_cnhifi_daily_cap_checks_cache_before_counting(tmp_path: Path):
    wall = 1_700_000_000.0
    calls: list[str] = []

    def fake_exchange(endpoint, params, state, _cancel, _deadline, _proxy):
        calls.append(endpoint)
        return MetadataResponse(CA.ORIGIN + "/search/?key=x", _SEARCH_HTML, "text/html", 200, {}), state

    acc = CA.CnhifiAccount(
        root=tmp_path, exchange=fake_exchange, min_interval=0.0, jitter=0.0, max_daily=1, now=lambda: wall
    )
    acc._state = _auth_state(wall)
    first = acc.fetch("search", {"key": "周杰伦"})
    assert acc.fetch("search", {"key": "周杰伦"}) is first  # cached hit is still allowed at the cap
    assert acc.daily_requests == 1
    with pytest.raises(CA.CnhifiAccountError) as err:
        acc.fetch("search", {"key": "林俊杰"})
    assert err.value.code == "daily_cap"
    assert calls == ["search"]


def test_cnhifi_login_dialog_shutdown_cancels_owned_workers():
    from cozone.gui.qthreads import FnWorker

    _app()
    started = threading.Event()

    def blocking_work(stop):
        started.set()
        while not stop():
            time.sleep(0.005)
        return "stopped"

    def attach(dialog):
        workers = []
        for attr, slot in (("_worker", dialog._login_done), ("_verify_worker", dialog._check_done)):
            worker = FnWorker(blocking_work, abandon=True)
            worker.done.connect(slot)
            setattr(dialog, attr, worker)
            worker.start()
            workers.append(worker)
        return workers

    for closer in ("reject", "close"):
        started.clear()
        dialog = CnhifiLoginDialog()
        workers = attach(dialog)
        assert started.wait(2)
        getattr(dialog, closer)()
        assert dialog._worker is None and dialog._verify_worker is None
        for worker in workers:
            assert worker.cancelled
            assert worker.wait(3000)
        dialog.deleteLater()
