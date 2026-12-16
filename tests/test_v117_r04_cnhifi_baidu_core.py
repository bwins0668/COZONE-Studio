"""v1.1.7 R04 core tests: Real Baidu-Netdisk CNHiFi (www.cnhifi.com / hr.cnhifi.net) & cookie preservation."""
from __future__ import annotations

from email.message import EmailMessage
import json
from pathlib import Path
import time
from types import SimpleNamespace

import pytest

from cozone.core import cnhifi_account as CA
from cozone.core import cnhifi_music_provider as CMP
from cozone.core import settings as S
from cozone.core.aggregation_models import CatalogItem
from cozone.core.hires_site_template import (
    CNHIFI_TEMPLATE,
    CNHIRES_TEMPLATE,
    HiResSiteTemplateSpec,
    HiResTemplateStore,
    parse_album_detail_with_template,
)
from cozone.core.media_transport import MetadataResponse


@pytest.fixture(autouse=True)
def _reset_cnhifi_state():
    CA._reset_pacing_state()
    CA.reset_mirror_cache()
    CA.invalidate_active()
    yield
    CA._reset_pacing_state()
    CA.reset_mirror_cache()
    CA.invalidate_active()


def _vip_cookies(now: float | None = None) -> list[dict]:
    ts = time.time() if now is None else float(now)
    return [
        {"name": "acc", "value": "vip-acc-token", "expires": ts + 86400.0},
        {"name": "uid", "value": "vip-uid-42", "expires": ts + 86400.0},
        {"name": "PHPSESSID", "value": "sess-init-99", "expires": ts + 3600.0},
    ]


# ---------------------------------------------------------------------------
# 1. Official hosts, ALIAS_HOSTS, DISPLAY_NAME & cross-host cookie preservation
# ---------------------------------------------------------------------------


def test_alias_hosts_official_host_predicate_and_display_name():
    required_aliases = (
        "www.cnhifi.com",
        "cnhifi.com",
        "hr.cnhifi.net",
        "hires.cnhifi.net",
        "cnhifi.net",
        "www.cnhifi.net",
        "cnhires.com",
        "www.cnhires.com",
    )
    for host in required_aliases:
        assert host in CA.ALIAS_HOSTS, f"Missing {host} in ALIAS_HOSTS"

    assert CA.DISPLAY_NAME == "CNHiFi 母带库 (cnhifi.com / hr.cnhifi.net)"
    assert CA.MIRROR_ORIGINS == (
        "https://www.cnhifi.com",
        "https://hr.cnhifi.net",
        "https://hires.cnhifi.net",
    )

    for official in (
        "www.cnhifi.com",
        "cnhifi.com",
        ".cnhifi.com",
        "hr.cnhifi.net",
        "hires.cnhifi.net",
        "cnhifi.net",
        "www.cnhifi.net",
        ".cnhifi.net",
        "https://www.cnhifi.com/show/?id=abc",
        "https://hr.cnhifi.net/user/?action=login",
    ):
        assert CA.is_cnhifi_official_host(official) is True, official

    for untrusted in (
        "",
        "cnhires.com",
        "www.cnhires.com",
        "evil.cnhifi.com",
        "fakecnhifi.com",
        "cnhifi.net.evil.example",
        "https://other.example.com/show/?id=1",
    ):
        assert CA.is_cnhifi_official_host(untrusted) is False, untrusted


def test_cross_host_cookie_preservation_across_hires_hr_and_www_mirrors(tmp_path: Path):
    now = time.time()
    req = {
        "operation": "metadata",
        "url": "https://hires.cnhifi.net/show/?id=mpqFLbtAX5EP1BuiC7uO5gQAAAAAAAhDX",
        "referer": "",
        "max_bytes": 1024 * 1024,
        "io_timeout": 10.0,
        "proxy": None,
        "timeout": 20.0,
        "allow_loopback": False,
        "cnhifi_session": {
            "policy": "cnhifi",
            "endpoint": "show",
            "params": {"id": "mpqFLbtAX5EP1BuiC7uO5gQAAAAAAAhDX"},
            "state": _vip_cookies(now),
        },
    }
    pol = CA.worker_policy(req)

    # Hop 1: hires.cnhifi.net receives all VIP cookies
    h1 = CA.worker_headers(pol, "https://hires.cnhifi.net/show/?id=mpqFLbtAX5EP1BuiC7uO5gQAAAAAAAhDX")
    assert "acc=vip-acc-token" in h1["Cookie"]
    assert "uid=vip-uid-42" in h1["Cookie"]
    assert "PHPSESSID=sess-init-99" in h1["Cookie"]
    assert h1["Referer"] == "https://hires.cnhifi.net/search/"

    # Hop 2: 301 redirect to hr.cnhifi.net MUST preserve VIP cookies and accept Set-Cookie
    h2 = CA.worker_headers(pol, "https://hr.cnhifi.net/show/?id=mpqFLbtAX5EP1BuiC7uO5gQAAAAAAAhDX")
    assert "acc=vip-acc-token" in h2["Cookie"]
    assert "uid=vip-uid-42" in h2["Cookie"]
    assert "PHPSESSID=sess-init-99" in h2["Cookie"]
    assert h2["Referer"] == "https://hr.cnhifi.net/search/"

    hr_set = EmailMessage()
    hr_set.add_header("Set-Cookie", "PHPSESSID=hr-refreshed-77; Domain=.cnhifi.net; Path=/; Max-Age=3600; Secure")
    hr_set.add_header("Set-Cookie", "iiippp=42; Path=/; Max-Age=86400; Secure")
    CA.worker_response(pol, SimpleNamespace(headers=hr_set), "https://hr.cnhifi.net/show/?id=mpqFLbtAX5EP1BuiC7uO5gQAAAAAAAhDX")

    # Hop 3: redirect / fetch on www.cnhifi.com preserves BOTH original VIP cookies AND hr cookies
    h3 = CA.worker_headers(pol, "https://www.cnhifi.com/show/?id=mpqFLbtAX5EP1BuiC7uO5gQAAAAAAAhDX")
    assert "acc=vip-acc-token" in h3["Cookie"]
    assert "uid=vip-uid-42" in h3["Cookie"]
    assert "PHPSESSID=hr-refreshed-77" in h3["Cookie"]
    assert "iiippp=42" in h3["Cookie"]
    assert h3["Referer"] == "https://www.cnhifi.com/search/"

    www_set = EmailMessage()
    www_set.add_header("Set-Cookie", "acc=www-upgraded-acc; Domain=.cnhifi.com; Path=/; Max-Age=86400; Secure")
    www_set.add_header("Set-Cookie", "evil=steal; Domain=evil.example; Path=/; Max-Age=3600")
    CA.worker_response(pol, SimpleNamespace(headers=www_set), "https://www.cnhifi.com/show/?id=mpqFLbtAX5EP1BuiC7uO5gQAAAAAAAhDX")

    final_jar = {row["name"]: row["value"] for row in CA.worker_result(pol, b"")}
    assert final_jar["acc"] == "www-upgraded-acc"
    assert final_jar["uid"] == "vip-uid-42"
    assert final_jar["PHPSESSID"] == "hr-refreshed-77"
    assert final_jar["iiippp"] == "42"
    assert "evil" not in final_jar

    # Hop 4: untrusted external domain gets ZERO cookies and cannot poison state
    assert CA.worker_headers(pol, "https://evil.example/show/?id=1") == {}
    evil_msg = EmailMessage()
    evil_msg.add_header("Set-Cookie", "hijack=1; Path=/; Max-Age=3600")
    CA.worker_response(pol, SimpleNamespace(headers=evil_msg), "https://evil.example/")
    assert all(row["name"] != "hijack" for row in CA.worker_result(pol, b""))

    # worker_policy also accepts direct www.cnhifi.com & hr.cnhifi.net requests while rejecting non-official/HTTP
    for mirror_url in (
        "https://www.cnhifi.com/user/?action=login",
        "https://hr.cnhifi.net/user/?action=login",
        "https://hires.cnhifi.net/user/?action=login",
    ):
        pol_login = CA.worker_policy(
            {
                **req,
                "url": mirror_url,
                "cnhifi_session": {"policy": "cnhifi", "endpoint": "login_page", "params": {}, "state": []},
            }
        )
        assert pol_login["url"] == mirror_url

    for bad_url in (
        "http://www.cnhifi.com/user/?action=login",
        "https://evil.example/user/?action=login",
    ):
        with pytest.raises(CA.CnhifiAccountError):
            CA.worker_policy(
                {
                    **req,
                    "url": bad_url,
                    "cnhifi_session": {"policy": "cnhifi", "endpoint": "login_page", "params": {}, "state": []},
                }
            )

    # CnhifiAccount.same_origin_cookie_header shares across official mirrors, never leaks to cnhires.com/external
    acc = CA.CnhifiAccount(root=tmp_path, now=lambda: now)
    acc._state = _vip_cookies(now)
    assert "acc=vip-acc-token" in acc.same_origin_cookie_header("https://www.cnhifi.com/upload/a.webp")
    assert "acc=vip-acc-token" in acc.same_origin_cookie_header("https://hr.cnhifi.net/upload/a.webp")
    assert "acc=vip-acc-token" in acc.same_origin_cookie_header("https://hires.cnhifi.net/upload/a.webp")
    assert acc.same_origin_cookie_header("https://cnhires.com/upload/a.webp") == ""
    assert acc.same_origin_cookie_header("https://evil.example/a.webp") == ""


def test_probe_active_mirror_priority_and_fallback():
    seen: list[str] = []

    def _www_ok(mirror: str):
        seen.append(mirror)
        return mirror == "https://www.cnhifi.com"

    assert CA.probe_active_mirror(probe_fn=_www_ok) == "https://www.cnhifi.com"
    assert seen == ["https://www.cnhifi.com"]

    seen.clear()

    def _fallback_hr(mirror: str):
        seen.append(mirror)
        if mirror == "https://www.cnhifi.com":
            raise OSError("timeout")
        if mirror == "https://hr.cnhifi.net":
            return {"status": 200, "url": "https://hr.cnhifi.net/"}
        return False

    assert CA.probe_active_mirror(probe_fn=_fallback_hr) == "https://hr.cnhifi.net"
    assert seen == ["https://www.cnhifi.com", "https://hr.cnhifi.net"]

    # Rejects untrusted redirect string from probe_fn and continues to next official mirror
    def _bad_redir(mirror: str):
        if mirror == "https://www.cnhifi.com":
            return "https://evil.example/"
        if mirror == "https://hr.cnhifi.net":
            return "https://hr.cnhifi.net/"
        return False

    assert CA.probe_active_mirror(probe_fn=_bad_redir) == "https://hr.cnhifi.net"


# ---------------------------------------------------------------------------
# 2. URL canonicalization across www.cnhifi.com, hr.cnhifi.net, hires, cnhires & ./show
# ---------------------------------------------------------------------------


def test_canonicalize_urls_and_album_urls_all_official_and_alias_domains():
    # Relative ./show/?id=... links (real www.cnhifi.com HTML format)
    assert (
        CA.canonicalize_cnhires_url("./show/?id=mpqFLbtAX5EP1BuiC7uO5gQAAAAAAAhDX")
        == "https://www.cnhifi.com/show/?id=mpqFLbtAX5EP1BuiC7uO5gQAAAAAAAhDX"
    )
    assert (
        CA.canonicalize_cnhires_url("./show/?id=abc123", origin="https://hr.cnhifi.net")
        == "https://hr.cnhifi.net/show/?id=abc123"
    )
    assert CA.canonicalize_cnhires_url("http://cnhifi.com/show/?id=abc123") == "https://www.cnhifi.com/show/?id=abc123"
    assert CA.canonicalize_cnhires_url("https://www.cnhifi.com/show/?id=abc123") == "https://www.cnhifi.com/show/?id=abc123"
    assert CA.canonicalize_cnhires_url("https://hr.cnhifi.net/show/?id=abc123") == "https://hr.cnhifi.net/show/?id=abc123"
    assert CA.canonicalize_cnhires_url("https://cnhires.com/thread-100.htm") == "https://hires.cnhifi.net/thread-100.htm"

    # canonicalize_cnhifi_album_url accepts all 5 required domains + relative ./show/?id=...
    assert CMP.canonicalize_cnhifi_album_url("./show/?id=A_01-z") == "https://www.cnhifi.com/show/?id=A_01-z"
    assert CMP.canonicalize_cnhifi_album_url("https://www.cnhifi.com/show/?id=A_01-z") == "https://www.cnhifi.com/show/?id=A_01-z"
    assert CMP.canonicalize_cnhifi_album_url("http://cnhifi.com/show/?id=A_01-z") == "https://www.cnhifi.com/show/?id=A_01-z"
    assert CMP.canonicalize_cnhifi_album_url("https://hr.cnhifi.net/show/?id=A_01-z") == "https://hr.cnhifi.net/show/?id=A_01-z"
    assert CMP.canonicalize_cnhifi_album_url("https://hires.cnhifi.net/show/?id=A_01-z") == "https://www.cnhifi.com/show/?id=A_01-z"
    assert CMP.canonicalize_cnhifi_album_url("https://cnhires.com/show/?id=A_01-z") == "https://www.cnhifi.com/show/?id=A_01-z"
    assert CMP.canonicalize_cnhifi_album_url("www.cnhires.com/show/?id=A_01-z") == "https://www.cnhifi.com/show/?id=A_01-z"

    # Rejects non-CNHiFi hosts & traversal IDs
    assert CMP.canonicalize_cnhifi_album_url("https://evil.example/show/?id=A_01-z") == ""
    assert CMP.canonicalize_cnhifi_album_url("https://www.cnhifi.com/show/?id=../etc/passwd") == ""


# ---------------------------------------------------------------------------
# 3. CNHIRES_TEMPLATE branding, mirror priority, Baidu primary & "cnhifi" alias
# ---------------------------------------------------------------------------


def test_hires_template_branding_mirrors_baidu_primary_and_alias(tmp_path: Path):
    assert CNHIRES_TEMPLATE.id == "cnhires"
    assert CNHIRES_TEMPLATE.site_id == "cnhires"
    assert CNHIFI_TEMPLATE is CNHIRES_TEMPLATE
    assert "cnhifi" in CNHIRES_TEMPLATE.id_aliases
    assert CNHIRES_TEMPLATE.origin == "https://www.cnhifi.com"
    assert CNHIRES_TEMPLATE.base_url == "https://www.cnhifi.com"
    assert CNHIRES_TEMPLATE.fallback_mirrors == ("https://hr.cnhifi.net", "https://hires.cnhifi.net")
    assert CNHIRES_TEMPLATE.all_mirrors == (
        "https://www.cnhifi.com",
        "https://hr.cnhifi.net",
        "https://hires.cnhifi.net",
    )
    assert CNHIRES_TEMPLATE.primary_netdisk == "baidu"
    assert CNHIRES_TEMPLATE.preferred_netdisks[0] == "baidu"
    assert "CNHiFi" in CNHIRES_TEMPLATE.name
    assert "CNHiRes (cnhires.com)" not in CNHIRES_TEMPLATE.name
    assert "CNHiRes (cnhires.com)" not in CNHIRES_TEMPLATE.description
    assert CNHIRES_TEMPLATE.aliases[:4] == (
        "www.cnhifi.com",
        "cnhifi.com",
        "hr.cnhifi.net",
        "hires.cnhifi.net",
    )
    assert "cnhires.com" in CNHIRES_TEMPLATE.aliases

    for host in ("www.cnhifi.com", "cnhifi.com", "hr.cnhifi.net", "hires.cnhifi.net", "cnhires.com"):
        assert CNHIRES_TEMPLATE.matches_host(host) is True

    store = HiResTemplateStore(tmp_path / "hires_templates.json")
    assert store.get("cnhires") == CNHIRES_TEMPLATE
    assert store.get("cnhifi") == CNHIRES_TEMPLATE

    # Legacy persisted v1.1.6 hires.cnhifi.net template upgrades transparently on load
    legacy_path = tmp_path / "legacy_templates.json"
    legacy_path.write_text(
        json.dumps(
            {
                "schema": "cozone.hires-templates.v1",
                "templates": [
                    {
                        "id": "cnhires",
                        "name": "CNHiRes (cnhires.com)",
                        "aliases": ["cnhires.com", "hires.cnhifi.net"],
                        "origin": "https://hires.cnhifi.net",
                        "enabled": True,
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    migrated_store = HiResTemplateStore(legacy_path)
    migrated = migrated_store.get("cnhifi")
    assert migrated is not None
    assert migrated.origin == "https://www.cnhifi.com"
    assert "www.cnhifi.com" in migrated.aliases
    assert migrated.primary_netdisk == "baidu"

    # JSON round-trip preserves base_url, fallback_mirrors, primary_netdisk, id_aliases
    roundtripped = HiResSiteTemplateSpec.from_dict(CNHIRES_TEMPLATE.to_dict())
    assert roundtripped.origin == "https://www.cnhifi.com"
    assert roundtripped.fallback_mirrors == ("https://hr.cnhifi.net", "https://hires.cnhifi.net")
    assert roundtripped.primary_netdisk == "baidu"
    assert "cnhifi" in roundtripped.id_aliases


# ---------------------------------------------------------------------------
# 4. Baidu #1 platform order & live-like ./show/?id=... + VIP gate parsing
# ---------------------------------------------------------------------------


def test_default_platform_order_baidu_first_across_metadata_options_and_template():
    assert CMP.DEFAULT_CNHIFI_PLATFORM_ORDER == ("baidu", "quark", "115", "pan123", "aliyun")
    assert CMP.DEFAULT_CNHIFI_PLATFORM_ORDER[0] == "baidu"

    # Detail HTML intentionally lists Aliyun / 123 / 115 / Quark BEFORE Baidu
    detail_html = """<!DOCTYPE html><html><body>
      <div class="details_name">测试母带合集 [FLAC 24bit/96kHz]</div>
      <div class="from">测试乐团</div>
      <div class="biaoshi">FLAC|96kHz/24bit</div>
      <div class="download">
        <input id="copy" value="cndsd.com">
        <a href="https://www.alipan.com/s/aliDemo001?pwd=aaaa">阿里云盘</a>
        <a href="https://www.123pan.com/s/p123Demo002?pwd=bbbb">123云盘</a>
        <a href="https://115.com/s/s115Demo003?password=cccc">115网盘</a>
        <a href="https://pan.quark.cn/s/qkDemo004?pwd=dddd">夸克网盘</a>
        <a href="https://pan.baidu.com/s/1bdDemo005?pwd=w98n">百度网盘</a>
      </div>
    </body></html>""".encode("utf-8")

    meta = CMP.extract_detail_metadata(detail_html, origin="https://www.cnhifi.com")
    assert [m["platform"] for m in meta["mirrors"]] == ["baidu", "quark", "115", "pan123", "aliyun"]
    assert meta["mirrors"][0]["access_code"] == "w98n"
    assert meta["vip_required"] is False

    stub = CatalogItem(
        provider_id="cnhifi_music",
        item_id="demo99",
        kind="music",
        title="测试母带合集",
        source_url="https://www.cnhifi.com/show/?id=demo99",
    )
    opts = CMP.parse_detail_html(detail_html, stub, origin="https://www.cnhifi.com")
    nd_plats = [
        next(ev.split(":", 1)[1] for ev in o.evidence if ev.startswith("netdisk_platform:"))
        for o in opts
        if o.format == "netdisk"
    ]
    assert nd_plats == ["baidu", "quark", "115", "pan123", "aliyun"]

    tpl_detail = parse_album_detail_with_template(detail_html, item=stub, template=CNHIRES_TEMPLATE)
    assert [m.platform for m in tpl_detail.mirrors] == ["baidu", "quark", "115", "pan123", "aliyun"]


def test_parse_www_and_hr_relative_show_html_vip_gate_and_public_provider(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    CA.invalidate_active()

    # Realistic www.cnhifi.com HTML: text-only Top-10 ranking list + rich tuijian_item cover cards
    www_home_html = """<!DOCTYPE html><html><head><title>HIRES AUDIO</title></head><body>
      <div class="it_expertxt">
        <a href="./show/?id=mpqFLbtAX5EP1BuiC7uO5gQAAAAAAAhDX"><p class="it_expertit">
          <span class="newlistxuh">1</span>
          Various Artists - Qobuz精选Best of 2026 - Pop
          <span class="inbm">FLAC|44.1kHz/24bit</span>
          <img src="./images/hr.png" class="am_biaoshi" alt="Hi-Res">
        </p></a>
      </div>
      <div class="tuijian_row">
        <a href="./show/?id=mpqFLbtAX5EP1BuiC7uO5gQAAAAAAAhDX" class="tuijian_item img-badge-box">
          <img src="https://hires-1317126120.cos.ap-guangzhou.myqcloud.com/2026121507279129.webp" alt="Qobuz精选Best of 2026 - Pop">
          <div class="zhuanji_title"><span class="vipzs">专享</span> Qobuz精选Best of 2026 - Pop</div>
          <div class="zhuanji_zz">Various Artists</div>
          <div class="felx_b"><span class="bm">FLAC|44.1kHz/24bit</span></div>
        </a>
        <a href="./show/?id=mTANxtioXAtv59Mh_gp5TMQAAAAAAANag" class="tuijian_item img-badge-box">
          <img src="https://hires-1317126120.cos.ap-guangzhou.myqcloud.com/fdsay35we3yq.jpg" alt="请到天涯海角来 (2.8MHz DSD)">
          <div class="zhuanji_title">请到天涯海角来 (2.8MHz DSD)</div>
          <div class="zhuanji_zz">沈小岑</div>
          <div class="felx_b"><span class="bm">DSD64|2.8MHz/1bit</span></div>
          <span class="img-badge">免费</span>
        </a>
      </div>
    </body></html>""".encode("utf-8")

    # Parse for www.cnhifi.com
    www_items = CMP.parse_search_html(www_home_html, origin="https://www.cnhifi.com")
    assert len(www_items) == 2
    assert www_items[0].item_id == "mpqFLbtAX5EP1BuiC7uO5gQAAAAAAAhDX"
    assert www_items[0].title == "Qobuz精选Best of 2026 - Pop"
    assert www_items[0].creators == ("Various Artists",)
    assert www_items[0].artwork_url == "https://hires-1317126120.cos.ap-guangzhou.myqcloud.com/2026121507279129.webp"
    assert www_items[0].source_url == "https://www.cnhifi.com/show/?id=mpqFLbtAX5EP1BuiC7uO5gQAAAAAAAhDX"
    assert www_items[1].formats == ("DSD64|2.8MHz/1bit",)

    # Parse same ./show/?id=... HTML when served by hr.cnhifi.net
    hr_items = CMP.parse_search_html(www_home_html, origin="https://hr.cnhifi.net")
    assert hr_items[0].source_url == "https://hr.cnhifi.net/show/?id=mpqFLbtAX5EP1BuiC7uO5gQAAAAAAAhDX"

    # Realistic VIP-gated detail page with APlayer audition + login-required Baidu section
    vip_detail_html = """<!DOCTYPE html><html><head><title>Qobuz精选Best of 2026 - Pop</title></head><body>
      <div class="details_img">
        <img src="https://hires-1317126120.cos.ap-guangzhou.myqcloud.com/2026121507279129.webp" alt="Qobuz精选Best of 2026 - Pop">
      </div>
      <div class="details_name">Qobuz精选Best of 2026 - Pop</div>
      <div class="from"><a href="/search/?key=Various%20Artists"><span class="lanse">Various Artists</span></a></div>
      <div class="biaoshi">FLAC|44.1kHz/24bit</div>
      <div class="details_xx2">
        <div class="xx2_item"><span class="fb">发布:</span> <span>2026-12-16</span></div>
      </div>
      <div class="details_miaoshu">
        01. Track One 03:45<br>02. Track Two 04:12
        <script>
          new APlayer({ audio: [{ name: 'Track One', url: 'https://cdn.example.test/preview/01.mp3' }] });
        </script>
      </div>
      <div class="download" id="bottom">
        <div class="download_title">下载地址</div>
        <div class="download_btn">
          <a href="/user/" class="downshow">当前级别没有下载权限，<span class="login-required">请先登录！</span></a>
        </div>
      </div>
    </body></html>""".encode("utf-8")

    meta_vip = CMP.extract_detail_metadata(vip_detail_html, item=www_items[0], origin="https://www.cnhifi.com")
    assert meta_vip["vip_required"] is True
    assert meta_vip["vip_note"] == "登录 CNHiFi 账号即可自动获取百度网盘提取码"
    assert meta_vip["audition_url"] == "https://cdn.example.test/preview/01.mp3"
    assert meta_vip["release_info"] == "发布: 2026-12-16"
    assert len(meta_vip["tracks"]) == 2

    # VIP-gated Baidu link whose extraction code is masked also attaches vip_required=True + friendly note
    vip_masked_baidu_html = """<!DOCTYPE html><html><body>
      <div class="details_name">半公开百度专辑</div>
      <div class="download">
        <a href="https://pan.baidu.com/s/1maskedShareId">百度网盘 提取码：**** 请先登录查看</a>
      </div>
    </body></html>""".encode("utf-8")
    meta_masked = CMP.extract_detail_metadata(vip_masked_baidu_html, origin="https://www.cnhifi.com")
    assert meta_masked["vip_required"] is True
    assert meta_masked["vip_note"] == "登录 CNHiFi 账号即可自动获取百度网盘提取码"
    assert meta_masked["mirrors"][0]["platform"] == "baidu"
    assert meta_masked["mirrors"][0]["vip_required"] is True
    assert "登录 CNHiFi 账号即可自动获取百度网盘提取码" in meta_masked["mirrors"][0]["note"]

    # Unauthenticated CnhifiMusicProvider.browse() & .detail() DO NOT bail out empty; they use public mirror
    seen_public_calls: list[tuple[str, dict]] = []

    def _fake_public_fetch(endpoint, params=None, **_kw):
        seen_public_calls.append((endpoint, dict(params or {})))
        if endpoint == "browse":
            return MetadataResponse("https://www.cnhifi.com/", www_home_html, "text/html", 200, {})
        if endpoint == "show":
            return MetadataResponse(
                "https://www.cnhifi.com/show/?id=mpqFLbtAX5EP1BuiC7uO5gQAAAAAAAhDX",
                vip_detail_html,
                "text/html",
                200,
                {},
            )
        raise AssertionError(endpoint)

    monkeypatch.setattr(CMP, "fetch_public_cnhifi_page", _fake_public_fetch)
    prov = CMP.CnhifiMusicProvider()  # No logged-in VIP cookies!
    page = prov.browse(limit=10)
    assert len(page.items) == 2
    assert not page.warnings
    assert page.items[0].source_url == "https://www.cnhifi.com/show/?id=mpqFLbtAX5EP1BuiC7uO5gQAAAAAAAhDX"

    opts = prov.detail(page.items[0])
    assert any(o.availability == "preview" and o.url == "https://cdn.example.test/preview/01.mp3" for o in opts)
    needs_auth = [o for o in opts if o.availability == "needs_auth"]
    assert len(needs_auth) == 1
    assert needs_auth[0].note == "登录 CNHiFi 账号即可自动获取百度网盘提取码"
    assert "cnhifi:vip_required" in needs_auth[0].evidence

    meta_live_like = prov.detail_metadata(page.items[0])
    assert meta_live_like["vip_required"] is True
    assert meta_live_like["vip_note"] == "登录 CNHiFi 账号即可自动获取百度网盘提取码"
    assert [c[0] for c in seen_public_calls] == ["browse", "show", "show"]

    # fetch_public_cnhifi_page falls back cleanly from www.cnhifi.com to hr.cnhifi.net
    fallback_urls: list[str] = []

    def _mock_http_get(url: str, *, headers=None, timeout=10.0):
        fallback_urls.append(url)
        if "www.cnhifi.com" in url:
            raise OSError("simulated www outage")
        return MetadataResponse("https://hr.cnhifi.net/", www_home_html, "text/html", 200, {})

    resp_fb = CA.fetch_public_cnhifi_page("browse", {}, use_cache=False, http_get=_mock_http_get)
    assert resp_fb.url == "https://hr.cnhifi.net/"
    assert any("www.cnhifi.com" in u for u in fallback_urls)
    assert any("hr.cnhifi.net" in u for u in fallback_urls)


# ---------------------------------------------------------------------------
# 5. Live smoke verification against https://www.cnhifi.com/
# ---------------------------------------------------------------------------


@pytest.mark.network
def test_live_smoke_www_cnhifi_com_public_catalog_and_baidu_detail(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    CA.invalidate_active()
    CA.reset_mirror_cache()

    active_mirror = CA.probe_active_mirror(force=True, timeout=10.0)
    assert CA.is_cnhifi_official_host(active_mirror)
    prov = CMP.CnhifiMusicProvider()
    page = prov.browse(limit=12, timeout=15.0)

    assert len(page.items) >= 5, f"Expected >=5 live CNHiFi albums, got {len(page.items)} (warnings={page.warnings})"
    for item in page.items[:5]:
        assert item.title
        assert "/show/?id=" in item.source_url
        assert CA.is_cnhifi_official_host(item.source_url)
        assert CMP.canonicalize_cnhifi_album_url(item.source_url) == item.source_url

    # Live detail check on first homepage album (VIP or free)
    first_meta = prov.detail_metadata(page.items[0], timeout=15.0)
    assert first_meta["title"]
    if first_meta["vip_required"]:
        assert first_meta["vip_note"] == "登录 CNHiFi 账号即可自动获取百度网盘提取码"

    # Live free-audition detail check confirms real Baidu Netdisk share extraction
    free_page = prov.browse(category="free", limit=5, timeout=15.0)
    assert len(free_page.items) >= 1
    free_meta = prov.detail_metadata(free_page.items[0], timeout=15.0)
    assert free_meta["title"]
    assert free_meta["mirrors"], "Expected live free CNHiFi album to expose Baidu Netdisk share link"
    assert free_meta["mirrors"][0]["platform"] == "baidu"
    assert "baidu.com" in free_meta["mirrors"][0]["url"]
