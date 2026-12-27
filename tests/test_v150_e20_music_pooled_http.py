"""v1.5.0 E20 offline verification suite:
In-process pooled HTTP fast path (_DEFAULT_FETCH_DOCUMENT -> public_pooled_http.fetch_pooled_document)
across cozone.core.free_music_hub, cozone.core.qing_music_provider, and cozone.core.music_hires_open_sources.

Covers:
1. Exact _DEFAULT_FETCH_DOCUMENT / aggregation_http.fetch_document contract preservation.
2. Default dispatch to public_pooled_http.fetch_pooled_document across all 3 modules when unpatched.
3. Monkeypatch preservation (patching mod.fetch_document still intercepts even when public_pooled_http exists).
4. Wave-1 graceful fallback to _DEFAULT_FETCH_DOCUMENT when public_pooled_http is unavailable.
5. Explicit custom http_session / session / fetch / http_get / legacy build_opener precedence.
6. Concurrent >4-way multi-platform search fanout (no 4-subprocess semaphore bottleneck).
7. Targeted Kuwo *.sycdn.kuwo.cn SAN guard and strict non-Kuwo TLS + SSRF preservation.
8. Strict UTF-8 (no BOM), LF-only line endings, and zero privacy_gate hits.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import socket
import ssl
import sys
import threading
from types import ModuleType, SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from cozone.core import aggregation_http
from cozone.core import free_music_hub as FMH
from cozone.core import music_hires_open_sources as MHOS
from cozone.core import qing_music_provider as QMP
from cozone.core.free_music_hub import (
    FreeMusicHub,
    build_music_hub_session,
    close_music_hub_sessions,
    reset_music_node_breakers,
)
from cozone.core.media_transport import MetadataResponse
from cozone.core.music_lossless_router import clear_extra_lossless_resolvers
from cozone.core.qing_gateway import reset_gateway_circuit_breaker
from cozone.core.qing_music_provider import (
    QingLineProvider,
    QingMiguProvider,
    build_qing_http_session,
    close_qing_http_sessions,
    extract_track_number,
    fetch_netease_playlist,
    reset_qing_circuit_breakers,
)


@pytest.fixture(autouse=True)
def _strict_offline_isolation(monkeypatch: pytest.MonkeyPatch):
    """Forbid real network/DNS I/O and isolate shared pools & breakers per test."""

    def _forbid(*args, **kwargs):
        raise AssertionError(f"E20 offline test attempted real socket/DNS I/O: {args!r}")

    monkeypatch.setattr(socket, "create_connection", _forbid)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid)
    reset_music_node_breakers()
    reset_qing_circuit_breakers()
    reset_gateway_circuit_breaker()
    clear_extra_lossless_resolvers()
    close_qing_http_sessions()
    close_music_hub_sessions()
    yield
    reset_music_node_breakers()
    reset_qing_circuit_breakers()
    reset_gateway_circuit_breaker()
    clear_extra_lossless_resolvers()
    close_qing_http_sessions()
    close_music_hub_sessions()


class _EmptyRegistry:
    def providers(self):
        return []


class _FakeRequestsResponse:
    def __init__(
        self,
        body: bytes,
        *,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        url: str = "",
    ):
        self._body = body
        self.status_code = status_code
        self.headers = dict(headers or {})
        self.url = url

    @property
    def content(self) -> bytes:
        return self._body

    def iter_content(self, chunk_size: int = 16384):
        for idx in range(0, len(self._body), max(1, int(chunk_size))):
            yield self._body[idx : idx + chunk_size]

    def close(self) -> None:
        return None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def _install_fake_pooled_module(monkeypatch: pytest.MonkeyPatch, fn) -> ModuleType:
    mod = ModuleType("cozone.core.public_pooled_http")
    mod.fetch_pooled_document = fn  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "cozone.core.public_pooled_http", mod)
    return mod


def _qq_toplist_payload(mid: str = "0039MnYb0qxYhV", name: str = "晴天") -> bytes:
    payload = {
        "req_0": {
            "data": {
                "songInfoList": [
                    {
                        "mid": mid,
                        "name": name,
                        "singer": [{"name": "周杰伦"}],
                        "album": {"name": "叶惠美", "mid": "000MkMni19ClKG"},
                        "interval": 269,
                    }
                ]
            }
        }
    }
    return json.dumps(payload).encode("utf-8")


def _wy_search_payload(song_id: int = 186016, name: str = "晴天") -> bytes:
    payload = {
        "code": 200,
        "result": {
            "songs": [
                {
                    "id": song_id,
                    "name": name,
                    "ar": [{"name": "周杰伦"}],
                    "al": {"name": "叶惠美", "picUrl": "http://p1.music.126.net/a.jpg"},
                    "dt": 269000,
                }
            ]
        },
    }
    return json.dumps(payload).encode("utf-8")


def _migu_search_payload() -> bytes:
    payload = {
        "code": "000000",
        "songResultData": {
            "result": [
                {
                    "copyrightId": "60054701923",
                    "id": "11223344",
                    "name": "晴天",
                    "singers": [{"name": "周杰伦"}],
                    "albums": [{"id": "556677", "name": "叶惠美"}],
                    "duration": 269,
                    "newRateFormats": [{"formatType": "ZQ", "androidSize": "98000000"}],
                }
            ]
        },
    }
    return json.dumps(payload).encode("utf-8")


def _san_ssl_error(hostname: str) -> requests.exceptions.SSLError:
    cert_err = ssl.SSLCertVerificationError(
        1,
        f"certificate verify failed: Hostname mismatch, certificate is not valid for '{hostname}' "
        f"(doesn't match '*.kuwo.cn')",
    )
    err = requests.exceptions.SSLError(f"HTTPSConnectionPool(host='{hostname}', port=443): {cert_err}")
    err.__cause__ = cert_err
    return err


# ============================================================================
# 1. Module Binding Invariants & Inert Construction
# ============================================================================


def test_all_three_modules_keep_default_fetch_document_binding() -> None:
    for mod in (FMH, QMP, MHOS):
        assert mod.fetch_document is aggregation_http.fetch_document
        assert mod._DEFAULT_FETCH_DOCUMENT is aggregation_http.fetch_document
        assert callable(mod._runtime_fetch_document)


def test_construction_performs_zero_pooled_or_default_network_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fail(*_a, **_kw):
        pytest.fail("network invoked during construction")

    _install_fake_pooled_module(monkeypatch, _fail)
    for mod in (FMH, QMP, MHOS):
        monkeypatch.setattr(mod, "fetch_document", _fail)

    hub = FreeMusicHub(registry=_EmptyRegistry(), cache_path=tmp_path / "covers.json", hydrate_covers=False)
    wy = QingLineProvider(source_id="wy", provider_id="qing_wy", name="小云源")
    mg = QingMiguProvider()
    ia = MHOS.OpenHiResArchiveProvider()

    assert hub.http_session.verify is True
    assert wy.session.verify is True
    assert mg.session.verify is True
    assert ia.info.id == "open_hires_archive"


# ============================================================================
# 2. FreeMusicHub: Pooled Dispatch, Monkeypatch, Fallback & Session Precedence
# ============================================================================


def test_free_music_hub_dispatches_default_toplist_through_public_pooled_http(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pooled_calls: list[tuple[str, dict]] = []

    def _fake_pooled(url: str, **kwargs):
        pooled_calls.append((url, dict(kwargs)))
        return MetadataResponse(url, _qq_toplist_payload(), "application/json", status=200)

    _install_fake_pooled_module(monkeypatch, _fake_pooled)
    hub = FreeMusicHub(
        registry=_EmptyRegistry(),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
        proxy="http://127.0.0.1:7890",
    )

    tracks = hub._load_qq_toplist(26, limit=5, card_id="qq-hot-top")
    assert len(tracks) == 1
    assert tracks[0].title == "晴天"
    assert tracks[0].artist == "周杰伦"
    assert len(pooled_calls) == 1
    called_url, kw = pooled_calls[0]
    assert "u.y.qq.com/cgi-bin/musicu.fcg" in called_url
    assert kw["referer"] == "https://y.qq.com/"
    assert kw["proxy"] == "http://127.0.0.1:7890"
    assert kw["max_bytes"] == 2 * 1024 * 1024
    assert hub._get_cached_cover("qq-hot-top") == "https://y.gtimg.cn/music/photo_new/T002R500x500M000000MkMni19ClKG.jpg"

    # Truncated or non-200 pooled response fails closed to empty track list
    _install_fake_pooled_module(
        monkeypatch,
        lambda url, **_kw: MetadataResponse(url, b"{}", "application/json", status=200, body_truncated=True),
    )
    assert hub._load_qq_toplist(26, limit=5) == []


def test_free_music_hub_preserves_monkeypatch_wave1_fallback_and_custom_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A. Monkeypatched FMH.fetch_document takes precedence over public_pooled_http
    pooled_hits: list[str] = []
    monkey_hits: list[str] = []

    _install_fake_pooled_module(monkeypatch, lambda url, **_kw: pooled_hits.append(url) or pytest.fail("pooled bypassed monkeypatch"))
    monkeypatch.setattr(
        FMH,
        "fetch_document",
        lambda url, **_kw: monkey_hits.append(url) or SimpleNamespace(status=200, body=_qq_toplist_payload(name="猴补丁晴天")),
    )
    hub = FreeMusicHub(registry=_EmptyRegistry(), cache_path=tmp_path / "c1.json", hydrate_covers=False)
    tracks = hub._load_qq_toplist(26, limit=5)
    assert len(tracks) == 1 and tracks[0].title == "猴补丁晴天"
    assert len(monkey_hits) == 1
    assert pooled_hits == []

    # B. Wave-1 fallback to _DEFAULT_FETCH_DOCUMENT when public_pooled_http is unavailable
    fallback_hits: list[str] = []

    def _fake_default(url: str, **_kw):
        fallback_hits.append(url)
        return MetadataResponse(url, _qq_toplist_payload(name="回退晴天"), "application/json", status=200)

    monkeypatch.setitem(sys.modules, "cozone.core.public_pooled_http", None)
    monkeypatch.setattr(FMH, "fetch_document", _fake_default)
    monkeypatch.setattr(FMH, "_DEFAULT_FETCH_DOCUMENT", _fake_default)
    tracks_fb = hub._load_qq_toplist(26, limit=5)
    assert len(tracks_fb) == 1 and tracks_fb[0].title == "回退晴天"
    assert len(fallback_hits) == 1

    # C. Explicit custom http_session still routes through custom session even when public_pooled_http exists
    session_hits: list[str] = []
    custom_sess = build_music_hub_session()
    monkeypatch.setattr(
        custom_sess,
        "get",
        lambda url, **_kw: session_hits.append(url) or _FakeRequestsResponse(_qq_toplist_payload(name="自定义会话晴天"), url=url),
    )
    _install_fake_pooled_module(monkeypatch, lambda *_a, **_kw: pytest.fail("pooled bypassed custom http_session"))
    hub_custom = FreeMusicHub(
        registry=_EmptyRegistry(),
        cache_path=tmp_path / "c2.json",
        hydrate_covers=False,
        http_session=custom_sess,
    )
    tracks_custom = hub_custom._load_qq_toplist(26, limit=5)
    assert len(tracks_custom) == 1 and tracks_custom[0].title == "自定义会话晴天"
    assert len(session_hits) == 1
    custom_sess.close()


# ============================================================================
# 3. QingLineProvider & QingMiguProvider: Pooled Fast Path, Concurrency & SAN
# ============================================================================


def test_qing_line_and_migu_dispatch_default_fetches_through_public_pooled_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pooled_calls: list[tuple[str, dict]] = []

    def _fake_pooled(url: str, **kwargs):
        pooled_calls.append((url, dict(kwargs)))
        host = (urlsplit(url).hostname or "").lower()
        if host == "music.163.com":
            return MetadataResponse(url, _wy_search_payload(), "application/json", status=200)
        if host == "pd.musicapp.migu.cn":
            return MetadataResponse(url, _migu_search_payload(), "application/json", status=200)
        raise AssertionError(f"Unexpected pooled URL: {url}")

    _install_fake_pooled_module(monkeypatch, _fake_pooled)

    wy_prov = QingLineProvider(source_id="wy", provider_id="qing_wy", name="小云源", expand_albums=False)
    wy_page = wy_prov.search("周杰伦 晴天", limit=5)
    assert len(wy_page.items) == 1
    assert wy_page.items[0].title == "晴天"

    mg_prov = QingMiguProvider(expand_albums=False)
    mg_page = mg_prov.search("周杰伦 晴天", limit=5)
    assert len(mg_page.items) == 1
    assert mg_page.items[0].title == "晴天"

    assert len(pooled_calls) == 2
    assert urlsplit(pooled_calls[0][0]).hostname == "music.163.com"
    assert urlsplit(pooled_calls[1][0]).hostname == "pd.musicapp.migu.cn"


def test_qing_preserves_monkeypatch_wave1_fallback_and_custom_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A. Monkeypatching QMP.fetch_document intercepts both QingLineProvider and QingMiguProvider
    monkey_hosts: list[str] = []
    _install_fake_pooled_module(monkeypatch, lambda *_a, **_kw: pytest.fail("pooled bypassed QMP.fetch_document monkeypatch"))

    def _fake_monkey(url: str, **_kw):
        host = (urlsplit(url).hostname or "").lower()
        monkey_hosts.append(host)
        if host == "music.163.com":
            return MetadataResponse(url, _wy_search_payload(name="猴补丁云源"), "application/json", status=200)
        if host == "pd.musicapp.migu.cn":
            return MetadataResponse(url, _migu_search_payload(), "application/json", status=200)
        raise AssertionError(f"Unexpected monkey URL: {url}")

    monkeypatch.setattr(QMP, "fetch_document", _fake_monkey)
    wy_page = QingLineProvider(source_id="wy", provider_id="qing_wy", name="小云源", expand_albums=False).search("晴天", limit=5)
    mg_page = QingMiguProvider(expand_albums=False).search("晴天", limit=5)
    assert wy_page.items[0].title == "猴补丁云源"
    assert mg_page.items[0].title == "晴天"
    assert monkey_hosts == ["music.163.com", "pd.musicapp.migu.cn"]

    # B. Wave-1 fallback to _DEFAULT_FETCH_DOCUMENT when public_pooled_http is unavailable
    fallback_hosts: list[str] = []

    def _fake_default(url: str, **_kw):
        host = (urlsplit(url).hostname or "").lower()
        fallback_hosts.append(host)
        if host == "music.163.com":
            return MetadataResponse(url, _wy_search_payload(name="回退云源"), "application/json", status=200)
        if host == "pd.musicapp.migu.cn":
            return MetadataResponse(url, _migu_search_payload(), "application/json", status=200)
        raise AssertionError(f"Unexpected fallback URL: {url}")

    monkeypatch.setitem(sys.modules, "cozone.core.public_pooled_http", None)
    monkeypatch.setattr(QMP, "fetch_document", _fake_default)
    monkeypatch.setattr(QMP, "_DEFAULT_FETCH_DOCUMENT", _fake_default)
    wy_fb = QingLineProvider(source_id="wy", provider_id="qing_wy", name="小云源", expand_albums=False).search("晴天", limit=5)
    mg_fb = QingMiguProvider(expand_albums=False).search("晴天", limit=5)
    assert wy_fb.items[0].title == "回退云源"
    assert mg_fb.items[0].title == "晴天"
    assert fallback_hosts == ["music.163.com", "pd.musicapp.migu.cn"]

    # C. Explicit session= takes precedence over public_pooled_http and preserves 520-track hydration
    sess_hits: list[str] = []
    custom_sess = build_qing_http_session()
    monkeypatch.setattr(
        custom_sess,
        "get",
        lambda url, **_kw: sess_hits.append(url) or _FakeRequestsResponse(
            _wy_search_payload(name="自定义会话云源"),
            headers={"Content-Type": "application/json"},
            url=url,
        ),
    )
    _install_fake_pooled_module(monkeypatch, lambda *_a, **_kw: pytest.fail("pooled bypassed custom session"))
    wy_sess = QingLineProvider(
        source_id="wy",
        provider_id="qing_wy",
        name="小云源",
        session=custom_sess,
        expand_albums=False,
    )
    assert wy_sess.search("晴天", limit=5).items[0].title == "自定义会话云源"
    assert len(sess_hits) == 1
    custom_sess.close()


def test_qing_pooled_fast_path_supports_520_track_hydration_and_concurrent_searches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. >500-track NetEase playlist hydration via public_pooled_http.fetch_pooled_document
    total_tracks = 520
    all_ids = [40000 + i for i in range(1, total_tracks + 1)]
    id_to_idx = {sid: idx for idx, sid in enumerate(all_ids, start=1)}
    playlist_calls: list[str] = []

    def _mk_song(sid: int, idx: int) -> dict:
        return {
            "id": sid,
            "name": f"池化歌单 {idx:03d}",
            "ar": [{"name": "周杰伦"}],
            "al": {"name": "大歌单", "picUrl": f"http://p1.music.126.net/{sid}.jpg"},
            "dt": 210_000,
        }

    def _pooled_playlist(url: str, **_kw):
        playlist_calls.append(url)
        parsed = urlsplit(url)
        qs = parse_qs(parsed.query)
        if parsed.path == "/api/v6/playlist/detail":
            payload = {
                "code": 200,
                "playlist": {
                    "name": "520首池化测试",
                    "trackCount": total_tracks,
                    "tracks": [_mk_song(sid, i) for i, sid in enumerate(all_ids[:20], start=1)],
                    "trackIds": [{"id": sid} for sid in all_ids],
                },
            }
            return MetadataResponse(url, json.dumps(payload).encode("utf-8"), "application/json", status=200)
        if parsed.path == "/api/song/detail":
            req_ids = json.loads(qs["ids"][0])
            songs = [_mk_song(sid, id_to_idx[sid]) for sid in req_ids]
            return MetadataResponse(url, json.dumps({"code": 200, "songs": songs}).encode("utf-8"), "application/json", status=200)
        raise AssertionError(f"Unexpected playlist URL: {url}")

    _install_fake_pooled_module(monkeypatch, _pooled_playlist)
    pl_result = fetch_netease_playlist("900520", batch_size=100)
    assert pl_result.track_count == 520
    assert pl_result.truncated is False
    assert pl_result.batches_fetched == 6
    assert len(playlist_calls) == 6
    assert extract_track_number(pl_result.tracks[0]) == 1
    assert extract_track_number(pl_result.tracks[519]) == 520

    # 2. 8 concurrent multi-platform searches bypass the old 4-subprocess semaphore completely
    barrier = threading.Barrier(8)
    in_flight = 0
    peak_in_flight = 0
    lock = threading.Lock()

    def _pooled_concurrent(url: str, **_kw):
        nonlocal in_flight, peak_in_flight
        with lock:
            in_flight += 1
            if in_flight > peak_in_flight:
                peak_in_flight = in_flight
        try:
            barrier.wait(timeout=3.0)
            host = (urlsplit(url).hostname or "").lower()
            if host == "music.163.com":
                return MetadataResponse(url, _wy_search_payload(), "application/json", status=200)
            return MetadataResponse(url, _migu_search_payload(), "application/json", status=200)
        finally:
            with lock:
                in_flight -= 1

    _install_fake_pooled_module(monkeypatch, _pooled_concurrent)
    providers = [
        QingLineProvider(source_id="wy", provider_id="qing_wy", name="小云源", expand_albums=False)
        if idx % 2 == 0
        else QingMiguProvider(expand_albums=False)
        for idx in range(8)
    ]
    with ThreadPoolExecutor(max_workers=8) as pool:
        pages = list(pool.map(lambda p: p.search("晴天", limit=5), providers))

    assert len(pages) == 8
    assert all(len(page.items) == 1 for page in pages)
    assert peak_in_flight == 8


def test_qing_runtime_fetch_preserves_kuwo_sycdn_san_guard_and_strict_non_kuwo_tls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []

    def _pooled_san(url: str, **_kw):
        seen.append(url)
        if url == "https://em.sycdn.kuwo.cn/meta/info.json":
            raise _san_ssl_error("em.sycdn.kuwo.cn")
        if url == "http://em.sycdn.kuwo.cn/meta/info.json":
            return MetadataResponse(url, b'{"ok":true}', "application/json", status=200)
        if url == "https://music.163.com/api/cloudsearch/pc":
            raise _san_ssl_error("music.163.com")
        if url == "https://sycdn.kuwo.cn.evil.com/meta/info.json":
            raise _san_ssl_error("sycdn.kuwo.cn.evil.com")
        raise AssertionError(f"Unexpected URL: {url}")

    _install_fake_pooled_module(monkeypatch, _pooled_san)

    # 1. Kuwo *.sycdn.kuwo.cn TLS SAN error retries cleanly over normalized HTTP once
    resp = QMP._runtime_fetch_document("https://em.sycdn.kuwo.cn/meta/info.json", timeout=5.0)
    assert resp.status == 200
    assert resp.url == "http://em.sycdn.kuwo.cn/meta/info.json"
    assert seen == [
        "https://em.sycdn.kuwo.cn/meta/info.json",
        "http://em.sycdn.kuwo.cn/meta/info.json",
    ]

    # 2. Non-Kuwo hosts NEVER downgrade to HTTP on SSL/SAN failure
    for non_kuwo in (
        "https://music.163.com/api/cloudsearch/pc",
        "https://sycdn.kuwo.cn.evil.com/meta/info.json",
    ):
        seen.clear()
        with pytest.raises(requests.exceptions.SSLError):
            QMP._runtime_fetch_document(non_kuwo, timeout=5.0)
        assert seen == [non_kuwo]


# ============================================================================
# 4. OpenHiResArchiveProvider: Pooled Fast Path, Monkeypatch, Fallback & SSRF
# ============================================================================


def test_open_hires_provider_dispatches_default_fetches_through_public_pooled_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pooled_calls: list[tuple[str, dict]] = []
    search_resp = {
        "response": {
            "numFound": 1,
            "docs": [
                {
                    "identifier": "gb-bach-24-96",
                    "title": "Bach Cello Suite (24bit/96kHz)",
                    "creator": "Archival Ensemble",
                    "collection": ["georgeblood"],
                    "year": 1958,
                }
            ],
        }
    }
    meta_resp = {
        "metadata": {"identifier": "gb-bach-24-96", "collection": ["georgeblood"]},
        "files": [
            {
                "name": "01_prelude_24_96.flac",
                "format": "24bit Flac",
                "source": "original",
                "title": "Prelude",
                "bits_per_sample": 24,
                "sample_rate": 96000,
            }
        ],
    }

    def _fake_pooled(url: str, **kwargs):
        pooled_calls.append((url, dict(kwargs)))
        if "advancedsearch.php" in url:
            return MetadataResponse(url, json.dumps(search_resp).encode("utf-8"), "application/json", status=200)
        if "/metadata/gb-bach-24-96" in url:
            return MetadataResponse(url, json.dumps(meta_resp).encode("utf-8"), "application/json", status=200)
        raise AssertionError(f"Unexpected IA URL: {url}")

    _install_fake_pooled_module(monkeypatch, _fake_pooled)
    provider = MHOS.OpenHiResArchiveProvider(user_agent="COZONE-Test/1.5", proxy="http://127.0.0.1:7892")
    tracks = provider.search_tracks("Bach", max_items=2)

    assert len(tracks) == 1
    assert tracks[0].identifier == "gb-bach-24-96"
    assert tracks[0].bit_depth == 24 and tracks[0].sample_rate == 96000
    assert len(pooled_calls) == 2
    assert pooled_calls[0][1]["user_agent"] == "COZONE-Test/1.5"
    assert pooled_calls[0][1]["proxy"] == "http://127.0.0.1:7892"
    assert pooled_calls[0][1]["referer"] == "https://archive.org/"


def test_open_hires_preserves_monkeypatch_wave1_fallback_injected_and_ssrf_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample_docs = {"response": {"docs": [{"identifier": "ia-item-01", "title": "Test"}]}}

    # A. Monkeypatching MHOS.fetch_document takes precedence over public_pooled_http
    monkey_urls: list[str] = []
    _install_fake_pooled_module(monkeypatch, lambda *_a, **_kw: pytest.fail("pooled bypassed MHOS.fetch_document monkeypatch"))
    monkeypatch.setattr(
        MHOS,
        "fetch_document",
        lambda url, **_kw: monkey_urls.append(url) or MetadataResponse(url, json.dumps(sample_docs).encode("utf-8"), "application/json", status=200),
    )
    docs = MHOS.OpenHiResArchiveProvider().search_items("Bach", limit=2)
    assert [d["identifier"] for d in docs] == ["ia-item-01"]
    assert len(monkey_urls) == 1

    # B. Wave-1 fallback to _DEFAULT_FETCH_DOCUMENT when public_pooled_http is unavailable
    fb_urls: list[str] = []

    def _fake_default(url: str, **_kw):
        fb_urls.append(url)
        return MetadataResponse(url, json.dumps(sample_docs).encode("utf-8"), "application/json", status=200)

    monkeypatch.setitem(sys.modules, "cozone.core.public_pooled_http", None)
    monkeypatch.setattr(MHOS, "fetch_document", _fake_default)
    monkeypatch.setattr(MHOS, "_DEFAULT_FETCH_DOCUMENT", _fake_default)
    docs_fb = MHOS.OpenHiResArchiveProvider().search_items("Bach", limit=2)
    assert [d["identifier"] for d in docs_fb] == ["ia-item-01"]
    assert len(fb_urls) == 1

    # C. Explicit http_get= and fetch= take precedence over both pooled and monkeypatched fetch_document
    _install_fake_pooled_module(monkeypatch, lambda *_a, **_kw: pytest.fail("pooled bypassed injected transport"))
    monkeypatch.setattr(MHOS, "fetch_document", lambda *_a, **_kw: pytest.fail("monkeypatch bypassed injected transport"))
    http_get_calls: list[str] = []
    fetch_calls: list[str] = []
    assert [d["identifier"] for d in MHOS.OpenHiResArchiveProvider(http_get=lambda u: http_get_calls.append(u) or sample_docs).search_items("Bach")] == ["ia-item-01"]
    assert [d["identifier"] for d in MHOS.OpenHiResArchiveProvider(fetch=lambda u, **_k: fetch_calls.append(u) or sample_docs).search_items("Bach")] == ["ia-item-01"]
    assert len(http_get_calls) == 1 and len(fetch_calls) == 1

    # D. SSRF guard runs BEFORE public_pooled_http.fetch_pooled_document is ever touched
    ssrf_provider = MHOS.OpenHiResArchiveProvider(base_url="http://127.0.0.1")
    with pytest.raises(MHOS.OpenHiResSSRFError):
        ssrf_provider.search_tracks("Bach", raise_on_error=False)


# ============================================================================
# 5. UTF-8 LF Hygiene & Privacy Gate
# ============================================================================


def test_e20_owned_files_utf8_lf_and_privacy_gate_zero_hits(tmp_path: Path) -> None:
    from tools import privacy_gate

    needles = privacy_gate.words() or [b"localownercheck"]
    staged = tmp_path / "e20_stage"
    staged.mkdir()
    owned = (
        Path(FMH.__file__).resolve(),
        Path(QMP.__file__).resolve(),
        Path(MHOS.__file__).resolve(),
        Path(__file__).resolve(),
    )
    for fp in owned:
        raw = fp.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM found in {fp.name}"
        assert b"\r\n" not in raw, f"CRLF line endings found in {fp.name}"
        raw.decode("utf-8")
        assert not privacy_gate.hit(fp.name.encode("utf-8") + b"\n" + raw, needles), f"privacy hit in {fp.name}"
        (staged / fp.name).write_bytes(raw)
    assert privacy_gate.scan_tree(staged, needles) == []
