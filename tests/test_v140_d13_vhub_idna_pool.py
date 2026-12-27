"""COZONE v1.4.0 D13 offline acceptance suite:
- VHub IDNA / NFKC domain normalization (fullwidth ASCII, fullwidth/ideographic dots,
  ligatures, invisible formatters, punycode xn-- decoding & canonical ASCII encoding)
- Compliance & SSRF enforcement on obfuscated domains across vhub_models, vhub_registry,
  and vhub_resolver
- HTTPAdapter(pool_connections=96, pool_maxsize=96) across vhub_models, vhub_registry,
  and vhub_resolver sessions with concurrent cross-source thread safety
- 70-source pool preservation, v1.3.0 helper preservation, pure UTF-8 LF, 0 disclosure hits

Strictly 100% offline: zero external network requests, zero QtWebEngine imports.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import socket
import sys
from typing import Any

import pytest
import requests

from cozone.core import vhub_models, vhub_registry, vhub_resolver
from cozone.core.vhub_models import (
    VHUB_HTTP_POOL_CONNECTIONS,
    VHUB_HTTP_POOL_MAXSIZE,
    VhubStreamCandidate,
    VhubStreamResult,
    check_vhub_host_compliance,
    close_all_vhub_http_sessions,
    ensure_vhub_session_pool,
    expand_vhub_host_variants,
    get_vhub_http_session,
    is_compliant_vhub_text,
    normalize_vhub_host,
    validate_vhub_url,
)
from cozone.core.vhub_registry import (
    REGISTRY_HTTP_POOL_CONNECTIONS,
    REGISTRY_HTTP_POOL_MAXSIZE,
    find_alternate_vhub_sources,
    get_vhub_registry_session,
)
from cozone.core.vhub_resolver import (
    RESOLVER_HTTP_POOL_CONNECTIONS,
    RESOLVER_HTTP_POOL_MAXSIZE,
    _is_forbidden_compliance_url,
    build_adaptive_header_fallbacks,
    detect_disguised_ts_playlist,
    extract_static_streams,
    get_vhub_resolver_session,
    is_blocked_ad_url,
    is_disguised_ts_segment,
    strip_disguised_image_ts_header,
    validate_stream_result_ssrf,
)
from tests.test_v088_ui_polish import FORBIDDEN_DISCLOSURE_RE

REPO_ROOT = Path(__file__).resolve().parent.parent

D13_OWNED_FILES: tuple[Path, ...] = (
    REPO_ROOT / "cozone/core/vhub_models.py",
    REPO_ROOT / "cozone/core/vhub_registry.py",
    REPO_ROOT / "cozone/core/vhub_resolver.py",
    REPO_ROOT / "tests/test_v140_d13_vhub_idna_pool.py",
)


@pytest.fixture(autouse=True)
def _offline_isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def _block_network(*args: Any, **kwargs: Any):
        raise AssertionError(f"Offline test blocked real socket connection: {args!r}")

    monkeypatch.setattr(socket, "create_connection", _block_network)
    monkeypatch.setattr(vhub_registry, "sources_path", lambda: tmp_path / "vhub_sources.json")
    vhub_registry.reload_registry()
    close_all_vhub_http_sessions()
    try:
        yield tmp_path
    finally:
        close_all_vhub_http_sessions()
        vhub_registry.reload_registry()


# ---------------------------------------------------------------------- 1. NFKC & IDNA host normalization


def test_normalize_vhub_host_handles_fullwidth_dots_idn_and_ips() -> None:
    # Fullwidth ASCII & all RFC 3490 Unicode dot variants ('。', '．', '｡')
    assert normalize_vhub_host("\uff45\uff58\uff41\uff4d\uff50\uff4c\uff45.org") == "example.org"
    assert normalize_vhub_host("video\u3002example\u3002org") == "video.example.org"
    assert normalize_vhub_host("video\uff0eexample\uff0eorg") == "video.example.org"
    assert normalize_vhub_host("video\uff61example\uff61org") == "video.example.org"
    assert normalize_vhub_host("EXAMPLE.ORG\u3002") == "example.org"

    # Compatibility ligatures and RFC 3454 invisible formatters
    assert normalize_vhub_host("in\ufb06agram.com") == "instagram.com"
    assert normalize_vhub_host("insta\u200bgram.com") == "instagram.com"
    assert normalize_vhub_host("local\u00adhost") == "localhost"

    # Benign Unicode IDN -> canonical IDNA ASCII punycode
    expected_cn_puny = "\u4e2d\u56fd".encode("idna").decode("ascii")
    assert expected_cn_puny.startswith("xn--")
    assert normalize_vhub_host("\u4e2d\u56fd.example.com") == f"{expected_cn_puny}.example.com"
    assert normalize_vhub_host("\u4e2d\u56fd\u3002example\u3002com") == f"{expected_cn_puny}.example.com"
    assert normalize_vhub_host(f"{expected_cn_puny}.example.com") == f"{expected_cn_puny}.example.com"

    # IPv4 & IPv6 normalization (including fullwidth digits & ideographic dots)
    assert normalize_vhub_host("127\u30020\u30020\u30021") == "127.0.0.1"
    assert normalize_vhub_host("\uff11\uff12\uff17\uff0e\uff10\uff0e\uff10\uff0e\uff11") == "127.0.0.1"
    assert normalize_vhub_host("127.0.\ufeff0.1") == "127.0.0.1"
    assert normalize_vhub_host("[2606:4700:4700::1111]") == "2606:4700:4700::1111"
    assert normalize_vhub_host("::1") == "::1"


@pytest.mark.parametrize(
    "invalid_host",
    [
        "",
        "   ",
        "example..org",
        "example\u3002\u3002org",
        ".example.org",
        "example.org%20evil",
        "fe80::1%eth0",
        "example.org\uff20evil.org",
        "example.org\uff0fevil",
        "127.0.0.1\uff1a8080",
        "2130706433",
        "0x7f000001",
        "0177.0.0.1",
        "127.1",
        "\uff12\uff11\uff13\uff10\uff17\uff10\uff16\uff14\uff13\uff13",
        "a" * 64 + ".example.org",
    ],
)
def test_normalize_vhub_host_rejects_malformed_and_noncanonical_numeric_ipv4(invalid_host: str) -> None:
    with pytest.raises(ValueError):
        normalize_vhub_host(invalid_host)


def test_expand_vhub_host_variants_decodes_roundtrip_and_nonroundtrip_punycode() -> None:
    # Standard IDNA punycode label containing forbidden token ('haijiao中文')
    puny_haijiao = "haijiao\u4e2d\u6587".encode("idna").decode("ascii")
    variants_hj = expand_vhub_host_variants(f"{puny_haijiao}.example.com")
    assert any("haijiao" in v and "\u4e2d\u6587" in v for v in variants_hj)

    # Crafted non-roundtrip punycode ('5¹cg' -> NFKC -> '51cg')
    puny_51cg = "xn--" + "5\u00b9cg".encode("punycode").decode("ascii")
    variants_51 = expand_vhub_host_variants(f"{puny_51cg}.example.com")
    assert "51cg.example.com" in variants_51

    # Crafted non-roundtrip punycode ('inﬆagram' -> NFKC -> 'instagram')
    puny_ig = "xn--" + "in\ufb06agram".encode("punycode").decode("ascii")
    variants_ig = expand_vhub_host_variants(f"{puny_ig}.com")
    assert "instagram.com" in variants_ig

    # Punycode encoding forbidden Chinese keyword ('偷拍')
    puny_kw = "\u5077\u62cd".encode("idna").decode("ascii")
    variants_kw = expand_vhub_host_variants(f"{puny_kw}.example.com")
    assert "\u5077\u62cd.example.com" in variants_kw


# ---------------------------------------------------------------------- 2. Compliance & SSRF checks on obfuscated domains


@pytest.mark.parametrize(
    "obfuscated_compliance_url",
    [
        # Fullwidth ASCII & dot variants of forbidden host suffixes
        "https://\uff49\uff4e\uff53\uff54\uff41\uff47\uff52\uff41\uff4d.com/reel/1",
        "https://\uff49\uff4e\uff53\uff54\uff41\uff47\uff52\uff41\uff4d\u3002\uff43\uff4f\uff4d/reel/1",
        "https://instagram\u3002com/reel/1",
        "https://instagram\uff0ecom/reel/1",
        "https://instagram\uff61com/reel/1",
        "https://www\u3002instagram\u3002com/p/1",
        "https://cdn\u3002cdninstagram\u3002com/v/1.mp4",
        "https://instagr\u3002am/p/1",
        "https://in\ufb06agram.com/reel/1",
        "https://insta\u200bgram.com/reel/1",
        "http://hiddenservice\u3002onion/watch",
        "http://hiddenservice\uff0e\uff4f\uff4e\uff49\uff4f\uff4e/watch",
        # Non-roundtrip punycode homograph of instagram.com
        "https://xn--" + "in\ufb06agram".encode("punycode").decode("ascii") + ".com/reel/1",
        # Forbidden site tokens in fullwidth, dot-variant, ZWSP, and punycode forms
        "https://\uff15\uff11\uff43\uff47\u3002example\u3002com/v/1",
        "https://51\u200bcg.example.com/v/1",
        "https://\uff4c\uff43\uff4c\uff46.example.com/v/1",
        "https://\uff43\uff47\uff15\uff11\u3002example\u3002com/v/1",
        "https://\uff48\uff4a\uff53\uff51.example.com/v/1",
        "https://\uff51\uff59\uff53\uff51.example.com/v/1",
        "https://\uff43\uff47\uff57.example.com/v/1",
        "https://" + "haijiao\u4e2d\u6587".encode("idna").decode("ascii") + ".example.com/v/1",
        "https://xn--" + "5\u00b9cg".encode("punycode").decode("ascii") + ".example.com/v/1",
        # Forbidden compliance keywords in raw Unicode & punycode domain labels
        "https://\u5077\u62cd.example.com/v/1",
        "https://" + "\u5077\u62cd".encode("idna").decode("ascii") + ".example.com/v/1",
        "https://" + "\u6697\u7f51".encode("idna").decode("ascii") + ".example.com/v/1",
    ],
)
def test_validate_vhub_url_blocks_obfuscated_compliance_hosts(obfuscated_compliance_url: str) -> None:
    with pytest.raises(ValueError, match="合规策略"):
        validate_vhub_url(obfuscated_compliance_url)
    # Even with allow_loopback_for_tests=True, compliance rules remain strictly enforced
    with pytest.raises(ValueError, match="合规策略"):
        validate_vhub_url(obfuscated_compliance_url, allow_loopback_for_tests=True)
    # WebEngine compliance interceptor also rejects every variant
    assert _is_forbidden_compliance_url(obfuscated_compliance_url) is True


@pytest.mark.parametrize(
    "obfuscated_ssrf_url",
    [
        # Fullwidth & ideographic-dot IPv4 loopback / private / metadata
        "http://127\u30020\u30020\u30021/live.m3u8",
        "http://\uff11\uff12\uff17\uff0e\uff10\uff0e\uff10\uff0e\uff11:8080/live.m3u8",
        "http://127\uff610\uff610\uff611/live.m3u8",
        "http://127.0.\ufeff0.1/live.m3u8",
        "http://\uff11\uff10\u3002\uff10\u3002\uff10\u3002\uff11/api",
        "http://\uff11\uff19\uff12\uff0e\uff11\uff16\uff18\uff0e\uff11\uff0e\uff15/api",
        "http://\uff11\uff16\uff19\u3002\uff12\uff15\uff14\u3002\uff11\uff16\uff19\u3002\uff12\uff15\uff14/latest/meta-data/",
        # Fullwidth / dot / soft-hyphen / punycode local & internal hosts
        "http://\uff4c\uff4f\uff43\uff41\uff4c\uff48\uff4f\uff53\uff54/live.m3u8",
        "http://localhost\u3002/live.m3u8",
        "http://local\u00adhost/live.m3u8",
        "http://sub\u3002\uff4c\uff4f\uff43\uff41\uff4c\uff48\uff4f\uff53\uff54/live.m3u8",
        "http://svc\u3002local/live.m3u8",
        "http://svc\uff0e\uff4c\uff4f\uff43\uff41\uff4c/live.m3u8",
        "http://api\u3002internal/live.m3u8",
        "http://router\u3002lan/live.m3u8",
        "http://nas\u3002home\u3002arpa/live.m3u8",
        "http://localhost.localdomain/live.m3u8",
        "http://ip6-localhost/live.m3u8",
        "http://xn--" + "localho\ufb06".encode("punycode").decode("ascii") + "/live.m3u8",
        # Non-canonical numeric IPv4 (integer, hex, octal, short dotted, fullwidth integer)
        "http://2130706433/live.m3u8",
        "http://0x7f000001/live.m3u8",
        "http://0177.0.0.1/live.m3u8",
        "http://127.1/live.m3u8",
        "http://\uff12\uff11\uff13\uff10\uff17\uff10\uff16\uff14\uff13\uff13/live.m3u8",
        # IPv6 loopback, mapped IPv4, link-local, ULA, NAT64
        "http://[::1]/live.m3u8",
        "http://[::ffff:127.0.0.1]/live.m3u8",
        "http://[fe80::1]/live.m3u8",
        "http://[fc00::1]/live.m3u8",
        "http://[64:ff9b::10.0.0.1]/live.m3u8",
        # Fullwidth delimiter smuggling in host
        "https://example.org\uff20127.0.0.1/live.m3u8",
        "https://127.0.0.1\uff1a8080/live.m3u8",
        "https://example.org\uff0f127.0.0.1/live.m3u8",
    ],
)
def test_validate_vhub_url_blocks_obfuscated_ssrf_targets(obfuscated_ssrf_url: str) -> None:
    with pytest.raises(ValueError):
        validate_vhub_url(obfuscated_ssrf_url, resolve_dns=False)


def test_validate_vhub_url_allows_and_canonicalizes_benign_idn_and_fullwidth_public_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    benign_puny = "\u4e2d\u56fd".encode("idna").decode("ascii")

    # Benign IDN & fullwidth public domains canonicalize cleanly to ASCII punycode
    out_idn = validate_vhub_url("https://\u4e2d\u56fd\u3002example\u3002com/hls/live.m3u8")
    assert out_idn == f"https://{benign_puny}.example.com/hls/live.m3u8"

    out_puny = validate_vhub_url(f"https://{benign_puny}.example.com/hls/live.m3u8")
    assert out_puny == f"https://{benign_puny}.example.com/hls/live.m3u8"

    out_fw = validate_vhub_url("https://\uff45\uff58\uff41\uff4d\uff50\uff4c\uff45\u3002\uff4f\uff52\uff47:8443/v/1?k=v")
    assert out_fw == "https://example.org:8443/v/1?k=v"

    # Public IPv6 literal preserved
    assert validate_vhub_url("https://[2606:4700:4700::1111]/v/1") == "https://[2606:4700:4700::1111]/v/1"

    # Loopback test mode canonicalizes dot-obfuscated loopback while still blocking private LAN
    assert (
        validate_vhub_url("http://127\u30020\u30020\u30021:9999/test.m3u8", allow_loopback_for_tests=True)
        == "http://127.0.0.1:9999/test.m3u8"
    )
    with pytest.raises(ValueError):
        validate_vhub_url("http://10\u30020\u30020\u30021/api", allow_loopback_for_tests=True)

    # DNS resolution path receives canonical IDNA ASCII host and rejects private DNS answers
    seen_dns_hosts: list[str] = []

    def _public_getaddrinfo(host: str, port: int, *args: Any, **kwargs: Any):
        seen_dns_hosts.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port))]

    monkeypatch.setattr(socket, "getaddrinfo", _public_getaddrinfo)
    assert (
        validate_vhub_url("https://\u4e2d\u56fd\u3002example\u3002com/hls/live.m3u8", resolve_dns=True)
        == f"https://{benign_puny}.example.com/hls/live.m3u8"
    )
    assert seen_dns_hosts == [f"{benign_puny}.example.com"]

    def _private_getaddrinfo(host: str, port: int, *args: Any, **kwargs: Any):
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.5", port))]

    monkeypatch.setattr(socket, "getaddrinfo", _private_getaddrinfo)
    with pytest.raises(ValueError):
        validate_vhub_url("https://\u4e2d\u56fd\u3002example\u3002com/hls/live.m3u8", resolve_dns=True)


def test_obfuscated_ad_and_compliance_blocking_in_resolver_and_registry() -> None:
    # Fullwidth / ideographic-dot ad domains blocked by is_blocked_ad_url
    assert is_blocked_ad_url("https://\uff44\uff4f\uff55\uff42\uff4c\uff45\uff43\uff4c\uff49\uff43\uff4b\u3002\uff4e\uff45\uff54/ad.mp4") is True
    assert is_blocked_ad_url("https://cdn\u3002exoclick\u3002com/video.m3u8") is True
    assert is_blocked_ad_url("https://cdn.example.org/hls/master.m3u8") is False

    # Static extractor rejects obfuscated ad & SSRF/compliance URLs, keeps benign public HLS
    html = (
        '<video>'
        '<source src="https://\uff44\uff4f\uff55\uff42\uff4c\uff45\uff43\uff4c\uff49\uff43\uff4b\u3002\uff4e\uff45\uff54/ad.mp4">'
        '<source src="http://\uff11\uff12\uff17\uff0e\uff10\uff0e\uff10\uff0e\uff11/internal.m3u8">'
        '<source src="https://instagram\u3002com/reel/bad.mp4">'
        '<source src="https://cdn.example.org/hls/clean/playlist.m3u8">'
        '</video>'
    )
    res = extract_static_streams(html, base_url="https://portal.example.org/v/1")
    assert res is not None
    assert res.url == "https://cdn.example.org/hls/clean/playlist.m3u8"
    assert [c.url for c in res.candidates] == ["https://cdn.example.org/hls/clean/playlist.m3u8"]

    # Adaptive header fallback & stream SSRF validator reject obfuscated hosts
    with pytest.raises(ValueError):
        build_adaptive_header_fallbacks("http://127\u30020\u30020\u30021/live.m3u8")
    with pytest.raises(ValueError):
        validate_stream_result_ssrf(
            VhubStreamResult(
                url="https://\uff49\uff4e\uff53\uff54\uff41\uff47\uff52\uff41\uff4d\u3002com/stream.m3u8",
                is_hls=True,
                candidates=(VhubStreamCandidate(url="https://instagram.com/stream.m3u8"),),
            )
        )

    # Custom source registration enforces NFKC/IDNA compliance & SSRF and normalizes benign IDN
    with pytest.raises(ValueError, match="合规策略"):
        vhub_registry.add_custom_source("BadIG", "https://instagram\u3002com/api.php/provide/vod")
    with pytest.raises(ValueError):
        vhub_registry.add_custom_source("BadSSRF", "http://\uff11\uff16\uff19\u3002\uff12\uff15\uff14\u3002\uff11\uff16\uff19\u3002\uff12\uff15\uff14/api")
    entry = vhub_registry.add_custom_source("BenignIDN", "https://\u4e2d\u56fd\u3002example\u3002com/api.php/provide/vod")
    benign_puny = "\u4e2d\u56fd".encode("idna").decode("ascii")
    assert entry.entry_url == f"https://{benign_puny}.example.com/api.php/provide/vod"

    # NFKC text compliance consistency
    assert is_compliant_vhub_text("\u5077\u62cd\u89c6\u9891") is False
    assert is_compliant_vhub_text("\u5c0f\u8bf4", is_category=True) is False
    assert check_vhub_host_compliance("cdn.example.org") == ""


# ---------------------------------------------------------------------- 3. HTTPAdapter pool_connections=96 & pool_maxsize=96


def test_http_adapter_pool_96_across_models_registry_and_resolver() -> None:
    assert VHUB_HTTP_POOL_CONNECTIONS == 96
    assert VHUB_HTTP_POOL_MAXSIZE == 96
    assert REGISTRY_HTTP_POOL_CONNECTIONS == 96
    assert REGISTRY_HTTP_POOL_MAXSIZE == 96
    assert RESOLVER_HTTP_POOL_CONNECTIONS == 96
    assert RESOLVER_HTTP_POOL_MAXSIZE == 96

    sess_models = get_vhub_http_session()
    sess_registry = get_vhub_registry_session()
    sess_resolver = get_vhub_resolver_session()

    # All three layers share the same thread-local pooled Session with trust_env=False
    assert sess_models is sess_registry
    assert sess_models is sess_resolver
    assert sess_models.trust_env is False

    http_adapter = sess_models.get_adapter("http://example.invalid")
    https_adapter = sess_models.get_adapter("https://example.invalid")
    assert http_adapter is not https_adapter
    for adapter in (http_adapter, https_adapter):
        assert adapter._pool_connections == 96
        assert adapter._pool_maxsize == 96
        assert adapter.poolmanager.connection_pool_kw.get("maxsize") == 96
        assert adapter.poolmanager.pools._maxsize == 96

    # ensure_vhub_session_pool upgrades any default 10/10 requests.Session to 96/96
    raw_sess = requests.Session()
    try:
        assert raw_sess.get_adapter("https://example.invalid")._pool_maxsize == 10
        upgraded = ensure_vhub_session_pool(raw_sess)
        assert upgraded is raw_sess
        assert raw_sess.get_adapter("http://example.invalid")._pool_connections == 96
        assert raw_sess.get_adapter("http://example.invalid")._pool_maxsize == 96
        assert raw_sess.get_adapter("https://example.invalid")._pool_connections == 96
        assert raw_sess.get_adapter("https://example.invalid")._pool_maxsize == 96
    finally:
        raw_sess.close()


def test_concurrent_cross_source_workers_get_pool_96_and_prune_on_exit() -> None:
    close_all_vhub_http_sessions()

    def _inspect_worker(_idx: int) -> tuple[int, int, int, int, int]:
        s_reg = get_vhub_registry_session()
        s_res = get_vhub_resolver_session()
        assert s_reg is s_res
        ad_http = s_reg.get_adapter("http://example.invalid")
        ad_https = s_reg.get_adapter("https://example.invalid")
        return (
            id(s_reg),
            ad_http._pool_connections,
            ad_http._pool_maxsize,
            ad_https._pool_connections,
            ad_https._pool_maxsize,
        )

    with ThreadPoolExecutor(max_workers=12) as pool:
        rows = list(pool.map(_inspect_worker, range(12)))

    assert len(rows) == 12
    for _sid, hc, hm, sc, sm in rows:
        assert (hc, hm, sc, sm) == (96, 96, 96, 96)

    # After executor shutdown, acquiring a session on main thread prunes dead worker sessions
    main_sess = get_vhub_http_session()
    assert main_sess.get_adapter("https://example.invalid")._pool_maxsize == 96
    with vhub_models._HTTP_SESSIONS_LOCK:
        assert len(vhub_models._HTTP_SESSIONS) == 1


# ---------------------------------------------------------------------- 4. 70 sources, v1.3.0 helpers & hygiene gates


def test_70_sources_v130_helpers_and_hygiene_gates_preserved() -> None:
    manageable = vhub_registry.all_manageable_sources()
    active_full = vhub_registry.active_sources(lite_mode=False)
    active_lite = vhub_registry.active_sources(lite_mode=True)

    assert len(manageable) == 70
    assert len(active_full) == 60
    assert len(active_lite) == 58

    # Every active built-in source passes the upgraded NFKC/IDNA URL compliance & SSRF guard
    for entry in active_full:
        safe = validate_vhub_url(entry.entry_url)
        assert safe.startswith(("http://", "https://"))

    # v1.3.0 helpers remain intact and callable
    assert callable(find_alternate_vhub_sources)
    ts_pkt = b"\x47\x40\x11\x10" + b"\x00" * 184
    ts_payload = ts_pkt * 3
    disguised = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24 + ts_payload
    assert is_disguised_ts_segment(disguised) is True
    assert strip_disguised_image_ts_header(disguised) == ts_payload
    assert detect_disguised_ts_playlist("#EXTM3U\n#EXTINF:4.0,\nseg01.png\n") is True

    # Pure UTF-8 LF (0 BOM, 0 CRLF) and 0 FORBIDDEN_DISCLOSURE_RE hits
    for path in D13_OWNED_FILES:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {path.name}"
        assert b"\r\n" not in raw, f"CRLF forbidden in {path.name}"
        text = raw.decode("utf-8")
        assert FORBIDDEN_DISCLOSURE_RE.findall(text) == [], f"Disclosure hit in {path.name}"

    assert "PySide6.QtWebEngineCore" not in sys.modules
    assert "PySide6.QtWebEngineWidgets" not in sys.modules
