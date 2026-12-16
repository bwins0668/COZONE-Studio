"""v1.1.7 R07 unit tests: CnHifiDirectMasterBridge hub decoupling, cooldown skipping & Baidu priority."""
from __future__ import annotations

import inspect
from pathlib import Path
import socket
from types import SimpleNamespace

import pytest

from cozone.core import cnhifi_direct_bridge as CDB
from cozone.core import music_stream_bridge as MSB
from cozone.core.aggregation_models import CatalogItem, DownloadOption, SearchPage
from cozone.core.audio_quality import AudioQuality
from cozone.core.free_music_hub import FreeMusicTrack, ResolvedStream
from cozone.core.hires_site_template import HiResAlbumDetail, HiResNetdiskMirror, HiResTrack
from cozone.core.music_lossless_router import (
    ClusterCandidate,
    HedgedLosslessResolver,
    invoke_resolver_callable,
)


def _sample_mirrors_non_baidu_first() -> tuple[HiResNetdiskMirror, ...]:
    return (
        HiResNetdiskMirror("quark", "夸克网盘", "https://pan.quark.cn/s/sample-qk", "qk11"),
        HiResNetdiskMirror("115", "115网盘", "https://115.com/s/sample-115", "115a"),
        HiResNetdiskMirror("pan123", "123云盘", "https://www.123pan.com/s/sample-123", "1234"),
        HiResNetdiskMirror("baidu", "百度网盘", "https://pan.baidu.com/s/1sample-bd", "bd88"),
    )


def _sample_detail(
    *,
    item_id: str = "7001",
    mirrors: tuple[HiResNetdiskMirror, ...] | None = None,
    audition_url: str = "",
) -> HiResAlbumDetail:
    return HiResAlbumDetail(
        site_id="cnhires",
        item_id=item_id,
        title="渡口 [FLAC 24bit/192kHz]",
        artist="蔡琴",
        spec_badge="FLAC 24bit/192kHz",
        tracks=(HiResTrack(index=1, title="渡口"),),
        audition_url=audition_url,
        mirrors=_sample_mirrors_non_baidu_first() if mirrors is None else mirrors,
    )


class _SpyProvider:
    def __init__(self, detail: HiResAlbumDetail | None = None) -> None:
        self.search_calls: list[str] = []
        self.detail_calls: list[str] = []
        self._detail = detail if detail is not None else _sample_detail()

    def search(self, query: str, **_kw):
        self.search_calls.append(query)
        return SearchPage(
            "cnhifi_music",
            (
                CatalogItem(
                    provider_id="cnhifi_music",
                    item_id=self._detail.item_id,
                    kind="music",
                    title=self._detail.title,
                    creators=(self._detail.artist or "蔡琴",),
                    source_url=f"https://www.cnhifi.com/show/?id={self._detail.item_id}",
                    formats=(self._detail.spec_badge or "FLAC 24bit/192kHz",),
                ),
            ),
        )

    def detail(self, item: CatalogItem, **_kw):
        self.detail_calls.append(item.item_id)
        return self._detail


# ---------------------------------------------------------------------------
# 1. Signature defaults & zero forbidden copy
# ---------------------------------------------------------------------------


def test_default_policy_signatures_and_baidu_order():
    init_params = inspect.signature(CDB.CnHifiDirectMasterBridge.__init__).parameters
    assert "auto_probe_on_hub_play" in init_params
    assert init_params["auto_probe_on_hub_play"].default is False

    resolve_params = inspect.signature(CDB.CnHifiDirectMasterBridge.resolve_master_stream).parameters
    assert "explicit_cnhifi_request" in resolve_params
    assert resolve_params["explicit_cnhifi_request"].default is False

    cb_params = inspect.signature(CDB.CnHifiDirectMasterBridge.as_lossless_resolver).parameters
    assert "explicit_cnhifi_request" in cb_params
    assert cb_params["explicit_cnhifi_request"].default is False

    assert CDB.DEFAULT_CNHIFI_PLATFORM_ORDER[0] == "baidu"

    bridge = CDB.CnHifiDirectMasterBridge()
    assert bridge.auto_probe_on_hub_play is False


def test_no_legacy_demo_or_hardware_model_strings_in_bridge_source():
    src = Path(CDB.__file__).read_text(encoding="utf-8")
    for forbidden in ("cnhires1001demo", "HD 490 PRO", "HD 490", "HD490", "TA-22", "xDuoo"):
        assert forbidden.lower() not in src.lower(), f"Forbidden legacy string found: {forbidden}"


# ---------------------------------------------------------------------------
# 2. Zero network / netdisk calls during normal Music Hall / Hub playback
# ---------------------------------------------------------------------------


def test_normal_hub_playback_triggers_zero_network_or_netdisk_calls(monkeypatch):
    def _forbid_network(*args, **kwargs):
        raise AssertionError(f"Network I/O must not happen during normal hub playback: {args!r}")

    def _forbid_msb(*args, **kwargs):
        raise AssertionError(f"music_stream_bridge must not be invoked during normal hub playback: {args!r}")

    monkeypatch.setattr(socket, "create_connection", _forbid_network)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid_network)
    monkeypatch.setattr(MSB, "resolve_direct_hires_stream", _forbid_msb)

    spy_provider = _SpyProvider()
    resolver_calls: list[HiResAlbumDetail] = []

    def _spy_resolver(detail: HiResAlbumDetail, **_kw):
        resolver_calls.append(detail)
        return {
            "mode": "direct_lossless",
            "stream_url": "http://127.0.0.1:50001/audio/ok.flac",
            "mime": "audio/flac",
            "platform": "baidu",
        }

    bridge = CDB.CnHifiDirectMasterBridge(provider=spy_provider, stream_resolver=_spy_resolver)
    assert bridge.auto_probe_on_hub_play is False
    hub_cb = bridge.as_lossless_resolver()

    normal_tracks = (
        FreeMusicTrack("qq:101", "qq", "101", "渡口", "蔡琴"),  # Music Hall QQ
        FreeMusicTrack("wy:202", "wy", "202", "大鱼", "周深"),  # Music Hall NetEase
        FreeMusicTrack("kw:303", "kw", "303", "晴天", "周杰伦"),  # Search Kuwo
        FreeMusicTrack("for_you:seed_1", "for_you", "seed_1", "渡口", "蔡琴"),  # 猜你喜欢
        FreeMusicTrack("radio:rad_1", "radio", "rad_1", "渡口", "蔡琴"),  # Smart Radio
        FreeMusicTrack("cnhifi:7001", "cnhifi", "7001", "渡口", "蔡琴"),  # Generic hub cb w/o explicit flag
    )

    for tr in normal_tracks:
        for tier in ("lossless", "hires", "dsd_master"):
            assert hub_cb(tr, tier) is None

    # Direct resolve_master_stream on non-CNHiFi tracks without explicit_cnhifi_request also returns None fast
    assert bridge.resolve_master_stream(normal_tracks[0], "hires") is None
    assert bridge.resolve_master_stream({"title": "渡口", "artist": "蔡琴", "source": "wy"}, "hires") is None

    assert spy_provider.search_calls == []
    assert spy_provider.detail_calls == []
    assert resolver_calls == []
    assert bridge.stats()["hub_probe_skips"] == len(normal_tracks) * 3 + 2


def test_hedged_lossless_router_with_default_bridge_never_probes_netdisk(monkeypatch):
    monkeypatch.setattr(
        MSB,
        "resolve_direct_hires_stream",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Netdisk probe fired inside router")),
    )
    spy_provider = _SpyProvider()
    bridge = CDB.CnHifiDirectMasterBridge(provider=spy_provider)
    router = HedgedLosslessResolver()
    router.register_extra_lossless_resolver("cnhifi_direct_master", bridge.as_lossless_resolver(), priority=50)

    qq_track = FreeMusicTrack("qq:55", "qq", "55", "渡口", "蔡琴")
    candidates = [
        ClusterCandidate(
            cluster=f"extra:{spec.name}",
            fn=lambda stop=None, _fn=spec.fn: invoke_resolver_callable(
                _fn,
                track=qq_track,
                quality="hires",
                stop=stop,
            ),
        )
        for spec in router.get_extra_resolvers()
    ]
    winner = router.resolve_lossless(candidates, requested_tier="hires")
    assert winner is None
    assert spy_provider.search_calls == []
    assert spy_provider.detail_calls == []
    assert bridge.stats()["hub_probe_skips"] == 1


# ---------------------------------------------------------------------------
# 3. Explicit CNHiFi requests & Baidu Netdisk priority
# ---------------------------------------------------------------------------


def test_explicit_cnhifi_request_prioritizes_baidu_first_in_detail_and_prefs():
    spy_provider = _SpyProvider()
    captured: list[tuple[tuple[str, ...], tuple[str, ...]]] = []

    def _spy_resolver(detail: HiResAlbumDetail, *, preferred_platforms=(), **_kw):
        mirror_plats = tuple(m.platform for m in detail.mirrors)
        pref_plats = tuple(preferred_platforms)
        captured.append((mirror_plats, pref_plats))
        chosen = mirror_plats[0] if mirror_plats else ""
        return {
            "mode": "direct_lossless",
            "stream_url": f"http://127.0.0.1:50123/audio/{chosen}.flac",
            "mime": "audio/flac",
            "headers": {},
            "track": {"index": 1, "title": "渡口", "name": "01. 渡口.flac", "ext": "flac"},
            "quality": AudioQuality(codec="flac", container="flac", sample_rate=192000, bit_depth=24, lossless=True, verified=False),
            "platform": chosen,
        }

    bridge = CDB.CnHifiDirectMasterBridge(provider=spy_provider, stream_resolver=_spy_resolver)
    qq_track = FreeMusicTrack("qq:101", "qq", "101", "渡口", "蔡琴")

    # 1) Explicit direct call with explicit_cnhifi_request=True
    res1 = bridge.resolve_master_stream(qq_track, "hires", explicit_cnhifi_request=True)
    assert res1 is not None
    assert isinstance(res1, ResolvedStream)
    assert res1.platform == "baidu"
    assert captured[-1][0][0] == "baidu"
    assert captured[-1][1][0] == "baidu"

    # 2) Callback explicitly bound for CNHiFi
    explicit_cb = bridge.as_lossless_resolver(explicit_cnhifi_request=True)
    res2 = explicit_cb(qq_track, "hires")
    assert res2 is not None and res2.platform == "baidu"

    # 3) Generic callback with explicit_cnhifi_request=True kwarg
    generic_cb = bridge.as_lossless_resolver()
    assert generic_cb(qq_track, "hires") is None  # still blocked without flag
    res3 = generic_cb(qq_track, "hires", explicit_cnhifi_request=True)
    assert res3 is not None and res3.platform == "baidu"

    # 4) Explicit opt-in auto_probe_on_hub_play=True enables hub callback and still prefers Baidu
    bridge.auto_probe_on_hub_play = True
    res4 = generic_cb(qq_track, "hires")
    assert res4 is not None and res4.platform == "baidu"
    bridge.auto_probe_on_hub_play = False
    assert generic_cb(qq_track, "hires") is None


def test_explicit_cnhifi_real_msb_calls_baidu_before_pan123_and_quark(monkeypatch):
    """End-to-end with real music_stream_bridge._rank_mirrors: Baidu wins over pan123/quark."""
    monkeypatch.setattr(MSB, "is_netdisk_provider_cooled_down", lambda _p: (False, 0.0), raising=False)
    monkeypatch.setattr(
        MSB,
        "_resolve_cdn_link",
        lambda *_a, **_kw: ("https://pcs.baidu.com/file/ferry.flac", {"Referer": "https://pan.baidu.com/"}),
    )

    touched_urls: list[str] = []

    def _list_files(url: str, _pwd: str = "", **_kw):
        touched_urls.append(url)
        return SimpleNamespace(
            files=[SimpleNamespace(name="01. 渡口.flac", size=64_000_000, fid="f_bd", is_dir=False)]
        )

    class _OptionsProvider:
        def detail(self, item: CatalogItem, **_kw):
            return (
                DownloadOption(
                    provider_id="cnhifi_music",
                    item_id=item.item_id,
                    option_id="nd-pan123",
                    title="123云盘 · FLAC",
                    url="https://www.123pan.com/s/order-123",
                    format="netdisk",
                    availability="public",
                    evidence=("netdisk_platform:pan123", "netdisk_pwd:1234"),
                ),
                DownloadOption(
                    provider_id="cnhifi_music",
                    item_id=item.item_id,
                    option_id="nd-quark",
                    title="夸克网盘 · FLAC",
                    url="https://pan.quark.cn/s/order-qk",
                    format="netdisk",
                    availability="public",
                    evidence=("netdisk_platform:quark", "netdisk_pwd:qk11"),
                ),
                DownloadOption(
                    provider_id="cnhifi_music",
                    item_id=item.item_id,
                    option_id="nd-baidu",
                    title="百度网盘 · FLAC",
                    url="https://pan.baidu.com/s/1order-bd",
                    format="netdisk",
                    availability="public",
                    evidence=("netdisk_platform:baidu", "netdisk_pwd:bd88"),
                ),
            )

    bridge = CDB.CnHifiDirectMasterBridge(
        provider=_OptionsProvider(),
        list_files_fn=_list_files,
    )
    entry = CDB.BUILTIN_MASTER_SHOWCASE[0]
    res = bridge.resolve_master_stream(entry, explicit_cnhifi_request=True)
    assert res is not None
    assert res.platform == "baidu"
    assert touched_urls == ["https://pan.baidu.com/s/1order-bd"]


# ---------------------------------------------------------------------------
# 4. Netdisk provider cooldown skipping (lazy music_stream_bridge check)
# ---------------------------------------------------------------------------


def test_cooled_down_baidu_provider_is_skipped_immediately_for_next_healthy_mirror(monkeypatch):
    checked: list[str] = []

    def _cooldown(provider: str) -> tuple[bool, float]:
        checked.append(provider)
        if provider == "baidu":
            return (True, 48.5)
        return (False, 0.0)

    monkeypatch.setattr(MSB, "is_netdisk_provider_cooled_down", _cooldown, raising=False)
    monkeypatch.setattr(
        MSB,
        "_resolve_cdn_link",
        lambda *_a, **_kw: ("https://cdn.quark.example/ferry.flac", {}),
    )

    touched_urls: list[str] = []

    def _list_files(url: str, _pwd: str = "", **_kw):
        touched_urls.append(url)
        if "baidu" in url:
            raise AssertionError("Cooled-down Baidu mirror must never be probed!")
        return SimpleNamespace(
            files=[SimpleNamespace(name="01. 渡口.flac", size=60_000_000, fid="f_qk", is_dir=False)]
        )

    bridge = CDB.CnHifiDirectMasterBridge(list_files_fn=_list_files)
    detail = _sample_detail()
    res = bridge.resolve_master_stream(detail, explicit_cnhifi_request=True)
    assert res is not None
    assert res.platform == "quark"
    assert touched_urls == ["https://pan.quark.cn/s/sample-qk"]
    assert "baidu" in checked
    assert bridge.stats()["cooldown_skips"] >= 1


def test_all_mirrors_cooled_down_returns_none_with_zero_netdisk_calls(monkeypatch):
    # Plain bool return style (compat with both bool and (bool, float))
    monkeypatch.setattr(MSB, "is_netdisk_provider_cooled_down", lambda _p: True, raising=False)
    monkeypatch.setattr(
        MSB,
        "resolve_direct_hires_stream",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Must not invoke bridge when all mirrors cooled down")),
    )

    resolver_calls = {"count": 0}

    def _spy_resolver(_detail, **_kw):
        resolver_calls["count"] += 1
        return None

    bridge = CDB.CnHifiDirectMasterBridge(stream_resolver=_spy_resolver)
    detail = _sample_detail(
        mirrors=(
            HiResNetdiskMirror("baidu", "百度网盘", "https://pan.baidu.com/s/1cool", "bd88"),
            HiResNetdiskMirror("netdisk", "网盘", "https://pan.quark.cn/s/cool-qk", "qk11"),
        )
    )
    assert bridge.resolve_master_stream(detail, explicit_cnhifi_request=True) is None
    assert resolver_calls["count"] == 0
    assert bridge.stats()["cooldown_skips"] == 2


def test_all_mirrors_cooled_down_allows_audition_fallback_with_zero_netdisk_mirrors(monkeypatch):
    monkeypatch.setattr(MSB, "is_netdisk_provider_cooled_down", lambda _p: (True, 30.0), raising=False)

    seen_mirrors: list[tuple[HiResNetdiskMirror, ...]] = []

    def _spy_resolver(detail: HiResAlbumDetail, **_kw):
        seen_mirrors.append(detail.mirrors)
        return {
            "mode": "audition_fallback",
            "stream_url": detail.audition_url,
            "mime": "audio/mpeg",
        }

    bridge = CDB.CnHifiDirectMasterBridge(
        stream_resolver=_spy_resolver,
        allow_audition_fallback=True,
    )
    detail = _sample_detail(audition_url="https://cdn.cnhifi.com/audition/7001.mp3")
    res = bridge.resolve_master_stream(detail, explicit_cnhifi_request=True)
    assert res is not None
    assert res.fallback_used is True
    assert res.url == "https://cdn.cnhifi.com/audition/7001.mp3"
    assert seen_mirrors == [()]


def test_cooldown_reevaluated_dynamically_across_cached_detail_and_safe_when_missing(monkeypatch):
    cooled_state = {"baidu": True}
    monkeypatch.setattr(
        MSB,
        "is_netdisk_provider_cooled_down",
        lambda p: (bool(cooled_state.get(p, False)), 55.0 if cooled_state.get(p, False) else 0.0),
        raising=False,
    )

    seen_first_platform: list[str] = []

    def _spy_resolver(detail: HiResAlbumDetail, **_kw):
        first = detail.mirrors[0].platform
        seen_first_platform.append(first)
        return {
            "mode": "direct_lossless",
            "stream_url": f"http://127.0.0.1:50555/audio/{first}.flac",
            "mime": "audio/flac",
            "platform": first,
        }

    prov = _SpyProvider()
    bridge = CDB.CnHifiDirectMasterBridge(provider=prov, stream_resolver=_spy_resolver)
    entry = CDB.BUILTIN_MASTER_SHOWCASE[0]

    # Call 1: Baidu cooled down -> skips Baidu, picks Quark; detail cached unfiltered
    r1 = bridge.resolve_master_stream(entry, explicit_cnhifi_request=True)
    assert r1 is not None and r1.platform == "quark"
    assert len(prov.detail_calls) == 1

    # Call 2: Baidu cooldown expires -> cached detail restores Baidu as #1 without refetching
    cooled_state["baidu"] = False
    r2 = bridge.resolve_master_stream(entry, explicit_cnhifi_request=True)
    assert r2 is not None and r2.platform == "baidu"
    assert len(prov.detail_calls) == 1
    assert seen_first_platform == ["quark", "baidu"]

    # Safe fallback when cooldown checker raises or is absent
    monkeypatch.setattr(
        MSB,
        "is_netdisk_provider_cooled_down",
        lambda _p: (_ for _ in ()).throw(RuntimeError("boom")),
        raising=False,
    )
    r3 = bridge.resolve_master_stream(entry, explicit_cnhifi_request=True)
    assert r3 is not None and r3.platform == "baidu"
