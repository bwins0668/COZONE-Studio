"""v1.1.7 R22 Verification Gate: CNHiFi Multi-Mirror, Zero Fake Demos, Baidu Anti-Ban & Live Probe.

Gates the complete merged COZONE v1.1.7 CNHiFi & Baidu Netdisk contract:
1. Source-wide zero fake demo links audit across all ``cozone/**/*.py`` files.
2. Official multi-mirror CNHiFi host recognition (``www.cnhifi.com``, ``cnhifi.com``,
   ``hr.cnhifi.net``, ``hires.cnhifi.net``), VIP cookie preservation across redirects,
   and Baidu Netdisk #1 platform ordering (``DEFAULT_CNHIFI_PLATFORM_ORDER[0] == "baidu"``).
3. Anti-ban Baidu Netdisk governance: single-connection sequential streaming
   (``max_workers == 1``), 60-second circuit breaker (``is_netdisk_provider_cooled_down`` /
   ``trip_netdisk_provider_cooldown``), and ``CnHifiDirectMasterBridge`` defaulting
   ``auto_probe_on_hub_play == False`` so normal Music Hall clicks never touch Baidu Netdisk.
4. Opt-in live public CNHiFi catalog probe (``COZONE_LIVE_AUDIT=1``) verifying real
   ``show/?id=...`` album parsing from ``https://www.cnhifi.com/`` / ``https://hr.cnhifi.net/``.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor as _RealThreadPoolExecutor
from email.message import Message
import inspect
import os
from pathlib import Path
import re
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from cozone.core import cnhifi_account as CA
from cozone.core import cnhifi_direct_bridge as CDB
from cozone.core import cnhifi_music_provider as CMP
from cozone.core import music_stream_bridge as MSB
from cozone.core.free_music_hub import FreeMusicTrack
from cozone.core.hires_site_template import HiResAlbumDetail, HiResNetdiskMirror, HiResTrack

_REPO_ROOT = Path(__file__).resolve().parent.parent
_COZONE_SRC_DIR = _REPO_ROOT / "cozone"

_LIVE_AUDIT = os.environ.get("COZONE_LIVE_AUDIT", "").strip().lower() in ("1", "true", "yes", "on")

_FORBIDDEN_DEMO_LITERALS: tuple[str, ...] = (
    "cnhires1001demo",
    "cnhires1002demo",
    "cnhires1003demo",
    "pan.quark.cn/s/cnhires",
    "115.com/s/cnhires",
)
_FORBIDDEN_DEMO_RE = re.compile(
    r"cnhires\d+demo|pan\.quark\.cn/s/cnhires|115\.com/s/cnhires"
    r"|pan\.baidu\.com/s/1cnhires|123pan\.com/s/cnhires",
    re.I,
)

_REQUIRED_CNHIFI_MIRROR_HOSTS: tuple[str, ...] = (
    "www.cnhifi.com",
    "cnhifi.com",
    "hr.cnhifi.net",
    "hires.cnhifi.net",
)


def _reset_cooldowns_if_available() -> None:
    reset_fn = getattr(MSB, "reset_netdisk_cooldowns", None)
    if callable(reset_fn):
        reset_fn()


@pytest.fixture(autouse=True)
def _isolate_netdisk_cooldown_state():
    """Ensure every test starts and finishes with a clean netdisk cooldown table."""
    _reset_cooldowns_if_available()
    try:
        yield
    finally:
        _reset_cooldowns_if_available()


def _make_set_cookie_response(*raw_set_cookies: str) -> SimpleNamespace:
    msg = Message()
    for cookie_line in raw_set_cookies:
        msg.add_header("Set-Cookie", cookie_line)
    return SimpleNamespace(headers=msg)


# ---------------------------------------------------------------------------
# Gate 1: Source-Wide Zero Fake Demo Links Audit
# ---------------------------------------------------------------------------


def test_source_wide_zero_fake_cnhires_demo_links() -> None:
    """Scan ALL cozone/**/*.py source files asserting zero fake CNHiRes demo links."""
    py_files = sorted(_COZONE_SRC_DIR.rglob("*.py"))
    assert len(py_files) >= 20, f"Expected full cozone package under {_COZONE_SRC_DIR}, found {len(py_files)} .py files"

    violations: list[str] = []
    for py_path in py_files:
        rel = py_path.relative_to(_REPO_ROOT).as_posix()
        text = py_path.read_text(encoding="utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), start=1):
            low = line.lower()
            hit_tokens = [tok for tok in _FORBIDDEN_DEMO_LITERALS if tok in low]
            regex_hit = _FORBIDDEN_DEMO_RE.search(line)
            if hit_tokens or regex_hit:
                matched = ", ".join(hit_tokens) if hit_tokens else regex_hit.group(0)
                violations.append(f"{rel}:{lineno}: [{matched}] {line.strip()[:140]}")

    assert not violations, (
        "Fake CNHiRes demo mirror links found in cozone source tree:\n" + "\n".join(violations)
    )


# ---------------------------------------------------------------------------
# Gate 2: Official Multi-Mirror CNHiFi, VIP Cookie Preservation & Baidu #1
# ---------------------------------------------------------------------------


def test_cnhifi_official_multi_mirror_hosts_and_canonicalization() -> None:
    """All official CNHiFi mirrors must be listed in ALIAS_HOSTS and accepted safely."""
    aliases = {str(h).strip().lower() for h in CA.ALIAS_HOSTS}
    missing = [h for h in _REQUIRED_CNHIFI_MIRROR_HOSTS if h not in aliases]
    assert not missing, f"cnhifi_account.ALIAS_HOSTS missing official mirror(s): {missing} (got {sorted(aliases)})"

    official_check = getattr(CA, "is_cnhifi_official_host", None)
    if callable(official_check):
        for host in _REQUIRED_CNHIFI_MIRROR_HOSTS:
            assert official_check(host) is True, f"is_cnhifi_official_host rejected {host}"
            assert official_check(host.upper()) is True, f"is_cnhifi_official_host not case-insensitive for {host}"
        for untrusted in ("", "evil.example.com", "cnhifi.com.evil.net", "fake-cnhifi.net", "pan.baidu.com"):
            assert official_check(untrusted) is False, f"is_cnhifi_official_host accepted untrusted host {untrusted!r}"

    for host in _REQUIRED_CNHIFI_MIRROR_HOSTS:
        raw_url = f"https://{host}/show/?id=mpqFLbtAX5EP1BuiC7uO5gQ"
        canon = CA.canonicalize_cnhires_url(raw_url)
        sp = urlsplit(canon)
        assert sp.scheme == "https", f"Unexpected scheme for {raw_url} -> {canon}"
        assert (sp.hostname or "").lower() in aliases, f"Canonicalized host not official: {raw_url} -> {canon}"
        assert sp.path.rstrip("/") == "/show", f"Canonicalization altered path: {raw_url} -> {canon}"
        assert sp.query == "id=mpqFLbtAX5EP1BuiC7uO5gQ", f"Canonicalization altered query: {raw_url} -> {canon}"

    unrelated = "https://example.org/show/?id=keep_untouched"
    assert CA.canonicalize_cnhires_url(unrelated) == unrelated


def test_cnhifi_cross_host_redirect_preserves_vip_cookies_and_blocks_third_party() -> None:
    """Redirects across hires.cnhifi.net <-> hr.cnhifi.net <-> www.cnhifi.com must preserve VIP cookies."""
    future_ts = time.time() + 3600.0
    vip_state = [
        {"name": "acc", "value": "vip_acc_token_v117", "expires": future_ts},
        {"name": "uid", "value": "987654", "expires": future_ts},
        {"name": "PHPSESSID", "value": "sess_init_v117", "expires": future_ts},
    ]
    policy = {
        "policy": "cnhifi",
        "endpoint": "show",
        "url": f"{CA.ORIGIN}/show/?id=9901",
        "method": "GET",
        "body": None,
        "state": list(vip_state),
    }

    # 1. Outgoing headers across every official mirror hop must carry VIP acc/uid cookies.
    for host in _REQUIRED_CNHIFI_MIRROR_HOSTS:
        hop_url = f"https://{host}/show/?id=9901"
        headers = CA.worker_headers(policy, hop_url)
        assert headers, f"worker_headers dropped headers on official CNHiFi mirror hop {hop_url}"
        cookie_hdr = headers.get("Cookie", "")
        assert "acc=vip_acc_token_v117" in cookie_hdr, f"VIP acc cookie lost on redirect to {hop_url}: {cookie_hdr!r}"
        assert "uid=987654" in cookie_hdr, f"VIP uid cookie lost on redirect to {hop_url}: {cookie_hdr!r}"

    # 2. Untrusted third-party host must NEVER receive CNHiFi VIP cookies.
    assert CA.worker_headers(policy, "https://untrusted.example.com/show/?id=9901") == {}

    # 3. Incoming Set-Cookie responses across cross-host redirects must merge & preserve VIP cookies.
    resp_hr = _make_set_cookie_response(
        "acc=hr_redirect_vip_tok; Path=/; Domain=.cnhifi.net",
        "uid=987654; Path=/",
    )
    CA.worker_response(policy, resp_hr, "https://hr.cnhifi.net/user/?action=login")
    jar_after_hr = {row["name"]: row["value"] for row in policy["state"]}
    assert jar_after_hr.get("acc") == "hr_redirect_vip_tok", f"hr.cnhifi.net Set-Cookie dropped: {jar_after_hr}"
    assert jar_after_hr.get("uid") == "987654", f"uid cookie dropped on hr.cnhifi.net: {jar_after_hr}"

    resp_com = _make_set_cookie_response(
        "PHPSESSID=www_com_sess_42; Path=/",
    )
    CA.worker_response(policy, resp_com, "https://www.cnhifi.com/show/?id=9901")
    jar_after_com = {row["name"]: row["value"] for row in policy["state"]}
    assert jar_after_com.get("acc") == "hr_redirect_vip_tok", f"VIP acc lost after www.cnhifi.com hop: {jar_after_com}"
    assert jar_after_com.get("uid") == "987654", f"VIP uid lost after www.cnhifi.com hop: {jar_after_com}"
    assert jar_after_com.get("PHPSESSID") == "www_com_sess_42", f"www.cnhifi.com cookie dropped: {jar_after_com}"

    # 4. Third-party Set-Cookie must be ignored and must not overwrite existing VIP session state.
    resp_evil = _make_set_cookie_response(
        "acc=hijacked_cookie; Path=/",
        "evil_tracker=1; Path=/",
    )
    CA.worker_response(policy, resp_evil, "https://evil.example.com/show/?id=9901")
    jar_after_evil = {row["name"]: row["value"] for row in policy["state"]}
    assert jar_after_evil.get("acc") == "hr_redirect_vip_tok"
    assert "evil_tracker" not in jar_after_evil


def test_cnhifi_default_platform_order_baidu_first_and_relative_show_parsing() -> None:
    """DEFAULT_CNHIFI_PLATFORM_ORDER must prioritize 'baidu' first and parse real ./show/?id=... cards."""
    assert hasattr(CMP, "DEFAULT_CNHIFI_PLATFORM_ORDER"), (
        "cozone.core.cnhifi_music_provider must export DEFAULT_CNHIFI_PLATFORM_ORDER"
    )
    order = tuple(CMP.DEFAULT_CNHIFI_PLATFORM_ORDER)
    assert len(order) >= 1 and order[0] == "baidu", (
        f"Expected DEFAULT_CNHIFI_PLATFORM_ORDER[0] == 'baidu', got {order!r}"
    )

    sample_html = (
        "<html><body><div class='list'>"
        "<div class='item'><a href='./show/?id=alb001'>"
        "<img src='/uploads/cover1.jpg'>蔡琴《渡口》FLAC 24bit/192kHz</a></div>"
        "<div class='item'><a href='./show/?id=alb002'>"
        "<img src='/uploads/cover2.jpg'>Miles Davis - Kind of Blue SACD DSD64</a></div>"
        "</div></body></html>"
    ).encode("utf-8")
    parsed = CMP.parse_search_html(sample_html, origin="https://www.cnhifi.com")
    assert len(parsed) == 2
    assert [it.item_id for it in parsed] == ["alb001", "alb002"]
    for item in parsed:
        assert "show/?id=" in item.source_url
        assert (urlsplit(item.source_url).hostname or "").lower() in {
            str(h).strip().lower() for h in CA.ALIAS_HOSTS
        }


# ---------------------------------------------------------------------------
# Gate 3: Anti-Ban Baidu Netdisk Governance
# ---------------------------------------------------------------------------


def test_music_stream_bridge_enforces_single_connection_sequential_for_baidu(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Baidu Netdisk downloads must enforce max_workers == 1 (strictly sequential, zero parallel bursts)."""
    # 5 MiB synthetic FLAC payload (> 256 KB probe and > 4 MB segment, guaranteeing multi-segment fetch).
    target_size = 5 * 1024 * 1024
    payload = (b"fLaC" + (bytes(range(256)) * (target_size // 256)))[:target_size]
    assert len(payload) == target_size

    conc_lock = threading.Lock()
    state = {"in_flight": 0, "max_in_flight": 0, "requests": 0}
    observed_pool_workers: list[int | None] = []

    class _FakeStreamResponse:
        def __init__(self, chunk_bytes: bytes, start: int, end: int, total: int) -> None:
            self._data = chunk_bytes
            self.status_code = 206
            self.headers = {
                "Content-Range": f"bytes {start}-{end}/{total}",
                "Content-Length": str(len(chunk_bytes)),
            }

        def __enter__(self) -> "_FakeStreamResponse":
            with conc_lock:
                state["in_flight"] += 1
                state["requests"] += 1
                if state["in_flight"] > state["max_in_flight"]:
                    state["max_in_flight"] = state["in_flight"]
            return self

        def __exit__(self, exc_type, exc, tb) -> None:
            with conc_lock:
                state["in_flight"] -= 1

        def iter_content(self, chunk_size: int = 32768):
            step = max(65536, int(chunk_size or 65536))
            for pos in range(0, len(self._data), step):
                if pos == 0:
                    # Brief pause amplifies any accidental multi-worker concurrency.
                    time.sleep(0.015)
                yield self._data[pos : pos + step]

        def close(self) -> None:
            pass

    class _FakeSession:
        def get(self, url: str, *, headers=None, stream=True, timeout=None):
            _ = (url, stream, timeout)
            range_hdr = str((headers or {}).get("Range") or "")
            assert range_hdr.startswith("bytes="), f"Expected HTTP Range request, got {range_hdr!r}"
            spec = range_hdr[6:]
            s_txt, e_txt = spec.split("-", 1)
            s_off = int(s_txt)
            e_off = min(int(e_txt) if e_txt else len(payload) - 1, len(payload) - 1)
            return _FakeStreamResponse(payload[s_off : e_off + 1], s_off, e_off, len(payload))

        def close(self) -> None:
            pass

    def _spy_executor(*args, **kwargs):
        mw = kwargs.get("max_workers", args[0] if args else None)
        observed_pool_workers.append(mw)
        return _RealThreadPoolExecutor(*args, **kwargs)

    monkeypatch.setattr(MSB, "_make_http_session", lambda _proxy=None: _FakeSession())
    monkeypatch.setattr(MSB, "ThreadPoolExecutor", _spy_executor)

    out_file = tmp_path / "baidu_master.flac"
    written = MSB._download_range_parallel(
        ["https://d.pcs.baidu.com/file/cnhifi_master_24bit_192k.flac"],
        0,
        len(payload),
        out_file,
        max_workers=8,
        timeout=10.0,
    )

    assert written == len(payload)
    assert out_file.read_bytes() == payload
    assert state["requests"] >= 2, f"Expected multi-chunk sequential download, got {state['requests']} request(s)"
    assert state["max_in_flight"] == 1, (
        f"Baidu Netdisk download spawned {state['max_in_flight']} concurrent connections (expected 1)"
    )
    assert all(w == 1 for w in observed_pool_workers), (
        f"Baidu Netdisk ThreadPoolExecutor used max_workers={observed_pool_workers!r}, expected all == 1"
    )


def test_music_stream_bridge_netdisk_60s_circuit_breaker_and_no_retry_storm(tmp_path: Path) -> None:
    """music_stream_bridge must expose a 60s circuit breaker that blocks Baidu requests immediately."""
    assert callable(getattr(MSB, "is_netdisk_provider_cooled_down", None)), (
        "music_stream_bridge missing is_netdisk_provider_cooled_down"
    )
    assert callable(getattr(MSB, "trip_netdisk_provider_cooldown", None)), (
        "music_stream_bridge missing trip_netdisk_provider_cooldown"
    )

    # 1. Verify default cooldown duration is 60s and provider isolation works.
    sig = inspect.signature(MSB.trip_netdisk_provider_cooldown)
    if "seconds" in sig.parameters:
        assert float(sig.parameters["seconds"].default) == pytest.approx(60.0), (
            f"Expected default cooldown seconds == 60.0, got {sig.parameters['seconds'].default!r}"
        )

    cooled0, rem0 = MSB.is_netdisk_provider_cooled_down("baidu")
    assert cooled0 is False and rem0 <= 0.0

    MSB.trip_netdisk_provider_cooldown("baidu", reason="HTTP 429 rate limit")
    cooled1, rem1 = MSB.is_netdisk_provider_cooled_down("baidu")
    assert cooled1 is True, "Baidu cooldown did not activate after trip_netdisk_provider_cooldown"
    assert 50.0 <= rem1 <= 61.0, f"Expected ~60s cooldown remaining, got {rem1:.2f}s"

    cooled_other, rem_other = MSB.is_netdisk_provider_cooled_down("quark")
    assert cooled_other is False and rem_other <= 0.0, "Baidu cooldown leaked into unrelated provider 'quark'"

    # 2. Verify resolve_direct_hires_stream makes ZERO Baidu API calls while cooled down.
    detail = HiResAlbumDetail(
        site_id="cnhires",
        item_id="gate-9001",
        title="CNHiFi Anti-Ban Gate Album",
        artist="Test Artist",
        tracks=(HiResTrack(index=1, title="Gate Track", duration_sec=240, spec="FLAC 24bit/96kHz"),),
        mirrors=(
            HiResNetdiskMirror(
                platform="baidu",
                platform_label="百度网盘",
                url="https://pan.baidu.com/s/1gate9001realshare?pwd=abcd",
                access_code="abcd",
                unzip_password="cnhifi",
            ),
        ),
    )
    fake_settings = SimpleNamespace(
        cookie_spec=lambda plat: {"mode": "raw", "cookie": "BDUSS=fake; STOKEN=fake"} if plat == "baidu" else {},
        proxy_for=lambda _k: None,
    )

    calls = {"list": 0, "resolver": 0}

    def _forbid_list(*_args, **_kwargs):
        calls["list"] += 1
        raise AssertionError("list_files_fn must not be called while Baidu is in 60s cooldown")

    def _forbid_resolver(*_args, **_kwargs):
        calls["resolver"] += 1
        raise AssertionError("resolver_factory must not be called while Baidu is in 60s cooldown")

    res_cooled = MSB.resolve_direct_hires_stream(
        detail,
        track_index=0,
        allow_audition_fallback=False,
        settings=fake_settings,
        staging_dir=tmp_path / "cache_cooled",
        list_files_fn=_forbid_list,
        resolver_factory=_forbid_resolver,
    )
    assert calls["list"] == 0 and calls["resolver"] == 0
    assert res_cooled.get("mode") != "direct_lossless"
    assert res_cooled.get("rate_limited") is True or any(
        kw in str(res_cooled) for kw in ("频率", "冷却", "受限", "60")
    ), f"Cooldown result did not surface rate-limit metadata: {res_cooled!r}"

    # 3. Verify a 429 / 频繁 error automatically trips the 60s breaker with zero retry storm.
    _reset_cooldowns_if_available()
    err_calls = {"count": 0}

    def _rate_limited_list(*_args, **_kwargs):
        err_calls["count"] += 1
        raise RuntimeError("HTTP 429 百度网盘请求过于频繁，访问受限 (errno=31326)")

    res_err = MSB.resolve_direct_hires_stream(
        detail,
        track_index=0,
        allow_audition_fallback=False,
        settings=fake_settings,
        staging_dir=tmp_path / "cache_err",
        list_files_fn=_rate_limited_list,
        resolver_factory=_forbid_resolver,
    )
    assert err_calls["count"] == 1, f"Expected zero retry storm (1 attempt), got {err_calls['count']}"
    assert res_err.get("mode") != "direct_lossless"
    tripped, rem_tripped = MSB.is_netdisk_provider_cooled_down("baidu")
    assert tripped is True and rem_tripped > 45.0, (
        f"Rate-limit error did not trip 60s Baidu circuit breaker (tripped={tripped}, rem={rem_tripped:.2f}s)"
    )


def test_cnhifi_direct_master_bridge_defaults_auto_probe_off_for_music_hall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CnHifiDirectMasterBridge must default auto_probe_on_hub_play == False so Music Hall never touches Baidu."""
    init_sig = inspect.signature(CDB.CnHifiDirectMasterBridge.__init__)
    assert "auto_probe_on_hub_play" in init_sig.parameters, (
        "CnHifiDirectMasterBridge.__init__ must declare auto_probe_on_hub_play parameter"
    )
    assert init_sig.parameters["auto_probe_on_hub_play"].default is False, (
        f"Expected auto_probe_on_hub_play default False, got {init_sig.parameters['auto_probe_on_hub_play'].default!r}"
    )

    touched = {"cnhifi_fetch": 0, "netdisk_bridge": 0}

    class _LoggedInSpyAccount:
        logged_in = True
        cooldown_remaining = 0.0

        def fetch(self, *args, **kwargs):
            touched["cnhifi_fetch"] += 1
            raise AssertionError(f"Normal Music Hall click must NEVER query CNHiFi: {args!r} {kwargs!r}")

    def _forbid_netdisk(*args, **kwargs):
        touched["netdisk_bridge"] += 1
        raise AssertionError(f"Normal Music Hall click must NEVER touch Baidu Netdisk: {args!r} {kwargs!r}")

    monkeypatch.setattr(CMP, "active_account", lambda: _LoggedInSpyAccount())
    monkeypatch.setattr(MSB, "resolve_direct_hires_stream", _forbid_netdisk)

    bridge = CDB.CnHifiDirectMasterBridge()
    auto_flag = getattr(bridge, "auto_probe_on_hub_play", getattr(bridge, "_auto_probe_on_hub_play", None))
    assert auto_flag is False, f"Default CnHifiDirectMasterBridge auto_probe_on_hub_play was {auto_flag!r}, expected False"

    hub_callback = bridge.as_lossless_resolver()
    normal_tracks = (
        FreeMusicTrack(track_id="wy:413812448", source="wy", rid="413812448", title="大鱼", artist="周深"),
        FreeMusicTrack(track_id="qq:003OUlho2HcRHC", source="qq", rid="003OUlho2HcRHC", title="Ditto", artist="NewJeans"),
        FreeMusicTrack(track_id="seed_001", source="recommender", rid="seed_001", title="红豆", artist="王菲"),
    )
    for tr in normal_tracks:
        assert hub_callback(tr, "hires") is None
        assert bridge.resolve_master_stream(tr, "hires") is None

    assert touched["cnhifi_fetch"] == 0, f"CNHiFi account fetch was called {touched['cnhifi_fetch']} time(s)"
    assert touched["netdisk_bridge"] == 0, f"Baidu Netdisk bridge was called {touched['netdisk_bridge']} time(s)"


# ---------------------------------------------------------------------------
# Gate 4: Opt-In Live CNHiFi Public Site Probe (COZONE_LIVE_AUDIT=1)
# ---------------------------------------------------------------------------


@pytest.mark.network
@pytest.mark.skipif(
    not _LIVE_AUDIT,
    reason="Live CNHiFi public site probe is opt-in; set COZONE_LIVE_AUDIT=1 --network to run.",
)
def test_live_cnhifi_public_catalog_probe() -> None:
    """Fetch live public catalog from www.cnhifi.com / hr.cnhifi.net via CnHifiMusicProvider."""
    if callable(getattr(CA, "invalidate_active", None)):
        CA.invalidate_active()
    if callable(getattr(CA, "reset_mirror_cache", None)):
        CA.reset_mirror_cache()
    provider_cls = getattr(CMP, "CnHifiMusicProvider", None) or getattr(CMP, "CnhifiMusicProvider")
    provider = provider_cls()
    page = provider.browse(category="latest", page=1, limit=25, timeout=20)

    assert len(page.items) >= 5, (
        f"Expected >= 5 live CNHiFi public albums, got {len(page.items)} (warnings={page.warnings!r})"
    )

    aliases = {str(h).strip().lower() for h in CA.ALIAS_HOSTS}
    seen_ids: set[str] = set()
    for item in page.items:
        assert item.item_id and item.item_id.strip(), f"Empty item_id in live CNHiFi item: {item!r}"
        assert item.title and item.title.strip(), f"Empty title in live CNHiFi item: {item!r}"
        assert "show/?id=" in item.source_url, f"Expected real show/?id=... URL, got {item.source_url!r}"
        host = (urlsplit(item.source_url).hostname or "").lower()
        assert host in aliases, f"Live CNHiFi item host {host!r} not in official ALIAS_HOSTS {sorted(aliases)}"
        assert not _FORBIDDEN_DEMO_RE.search(item.source_url), f"Demo URL in live result: {item.source_url!r}"
        seen_ids.add(item.item_id.strip())

    assert len(seen_ids) >= 5, f"Expected >= 5 distinct live CNHiFi album IDs, got {len(seen_ids)}"
