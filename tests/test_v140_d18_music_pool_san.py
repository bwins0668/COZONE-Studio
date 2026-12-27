"""v1.4.0 D18 offline verification suite:
1. HTTPAdapter(pool_connections=96, pool_maxsize=96) across qing_music_provider and free_music_hub sessions.
2. Targeted *.sycdn.kuwo.cn TLS certificate SAN mismatch guard (host matcher, safe URL normalization,
   FLAC/320k recovery, anti-loop/SSRF redirect protection, and attached candidate_tracks failover).
3. Strict non-Kuwo TLS/SSL preservation (NEVER disabling SSL globally or downgrading non-Kuwo hosts).
4. Preservation of v1.2.5/v1.2.6/v1.3.0 album search, >500-track playlist pagination, original-over-cover
   ranking, and candidate_tracks failover contracts, plus UTF-8 LF hygiene.
"""
from __future__ import annotations

import json
from pathlib import Path
import socket
import ssl
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from requests.adapters import HTTPAdapter

from cozone.core import free_music_hub as H
from cozone.core import qing_music_provider as QP
from cozone.core.aggregation_models import CatalogItem
from cozone.core.free_music_hub import (
    HAITANGW_HOST,
    KUWO_SYCDN_SAN_HOST,
    KUWO_SYCDN_SAN_SUFFIX,
    MUSIC_HTTP_POOL_CONNECTIONS,
    MUSIC_HTTP_POOL_MAXSIZE,
    FreeMusicHub,
    FreeMusicTrack,
    FreePlaylistCard,
    ResolvedStream,
    attach_cross_platform_candidates,
    build_music_hub_session,
    close_music_hub_sessions,
    deduplicate_and_rank_tracks,
    get_music_hub_session,
    is_kuwo_sycdn_san_error,
    is_kuwo_sycdn_san_host,
    is_music_node_tripped,
    is_tls_san_mismatch_error,
    kuwo_sycdn_http_fallback_url,
    normalize_kuwo_sycdn_url,
    reset_music_node_breakers,
)
from cozone.core.media_transport import MediaTransportError
from cozone.core.music_lossless_router import clear_extra_lossless_resolvers
from cozone.core.music_playback import PlaybackError
from cozone.core.qing_gateway import QingGateway, reset_gateway_circuit_breaker
from cozone.core.qing_music_provider import (
    QING_HTTP_POOL_CONNECTIONS,
    QING_HTTP_POOL_MAXSIZE,
    QingLineProvider,
    QingMiguProvider,
    build_qing_http_session,
    close_qing_http_sessions,
    extract_track_number,
    fetch_netease_playlist,
    get_qing_http_session,
    reset_qing_circuit_breakers,
)


@pytest.fixture(autouse=True)
def _strict_offline_and_clean_state(monkeypatch: pytest.MonkeyPatch):
    """Forbid all real network/DNS I/O and isolate global sessions & circuit breakers."""

    def _forbid(*args, **kwargs):
        raise AssertionError(f"D18 offline test attempted real socket/DNS I/O: {args!r}")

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
        self.closed = False

    @property
    def content(self) -> bytes:
        return self._body

    def iter_content(self, chunk_size: int = 16384):
        for start in range(0, len(self._body), max(1, int(chunk_size))):
            yield self._body[start : start + chunk_size]

    def close(self) -> None:
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class _EmptyRegistry:
    def providers(self):
        return []


def _assert_session_pool_96(sess: requests.Session) -> None:
    assert isinstance(sess, requests.Session)
    assert sess.verify is True
    assert sess.trust_env is False
    assert str(sess.headers.get("Connection", "")).lower() == "keep-alive"
    for scheme in ("http://", "https://"):
        adapter = sess.get_adapter(scheme)
        assert isinstance(adapter, HTTPAdapter)
        assert adapter._pool_connections == 96
        assert adapter._pool_maxsize == 96
        assert adapter.poolmanager.connection_pool_kw.get("maxsize") == 96
        assert adapter.poolmanager.pools._maxsize == 96


def _mk_track(
    source: str,
    rid: str,
    title: str,
    artist: str,
    *,
    album: str = "叶惠美",
    duration_s: int = 269,
    candidate_tracks: tuple[FreeMusicTrack, ...] = (),
) -> FreeMusicTrack:
    return FreeMusicTrack(
        track_id=f"{source}:{rid}",
        source=source,
        rid=rid,
        title=title,
        artist=artist,
        album=album,
        duration_s=duration_s,
        cover_url="https://img.example.test/cover.jpg",
        source_label=H._source_label(source),
        quality_hint="FLAC",
        candidate_tracks=candidate_tracks,
    )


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
# 1. HTTPAdapter(pool_connections=96, pool_maxsize=96) Across Both Modules
# ============================================================================


def test_qing_and_hub_session_factories_mount_96_slot_adapters_with_strict_tls() -> None:
    assert QING_HTTP_POOL_CONNECTIONS == 96
    assert QING_HTTP_POOL_MAXSIZE == 96
    assert MUSIC_HTTP_POOL_CONNECTIONS == 96
    assert MUSIC_HTTP_POOL_MAXSIZE == 96

    # Direct builders
    q_direct = build_qing_http_session()
    h_direct = build_music_hub_session()
    _assert_session_pool_96(q_direct)
    _assert_session_pool_96(h_direct)
    q_direct.close()
    h_direct.close()

    # Shared cached sessions reuse across calls & separate cleanly by proxy
    q_shared_a = get_qing_http_session()
    q_shared_b = get_qing_http_session()
    assert q_shared_a is q_shared_b
    _assert_session_pool_96(q_shared_a)

    q_proxied = get_qing_http_session("http://127.0.0.1:7890")
    assert q_proxied is not q_shared_a
    assert q_proxied.proxies == {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"}
    _assert_session_pool_96(q_proxied)

    h_shared_a = get_music_hub_session()
    h_shared_b = get_music_hub_session()
    assert h_shared_a is h_shared_b
    _assert_session_pool_96(h_shared_a)

    h_proxied = get_music_hub_session("http://127.0.0.1:7891")
    assert h_proxied is not h_shared_a
    assert h_proxied.proxies == {"http": "http://127.0.0.1:7891", "https": "http://127.0.0.1:7891"}
    _assert_session_pool_96(h_proxied)

    # Providers & FreeMusicHub expose the 96-slot pooled sessions directly
    wy_prov = QingLineProvider(source_id="wy", provider_id="qing_wy", name="小云源")
    mg_prov = QingMiguProvider()
    hub = FreeMusicHub(registry=_EmptyRegistry(), hydrate_covers=False)
    _assert_session_pool_96(wy_prov.session)
    _assert_session_pool_96(mg_prov.session)
    _assert_session_pool_96(hub.http_session)
    assert wy_prov.session is q_shared_a
    assert mg_prov.session is q_shared_a
    assert hub.http_session is h_shared_a

    # Draining clears pools cleanly
    assert close_qing_http_sessions() == 2
    assert close_music_hub_sessions() == 2
    assert get_qing_http_session() is not q_shared_a
    assert get_music_hub_session() is not h_shared_a


def test_qing_provider_pooled_96_session_hydrates_520_track_playlist(monkeypatch: pytest.MonkeyPatch) -> None:
    """Large >500-track NetEase playlist hydration runs over the shared 96-slot requests.Session."""
    pooled = build_qing_http_session()
    _assert_session_pool_96(pooled)

    total_tracks = 520
    all_ids = [30000 + i for i in range(1, total_tracks + 1)]
    id_to_idx = {sid: idx for idx, sid in enumerate(all_ids, start=1)}
    session_calls: list[str] = []

    def _mk_song(sid: int, idx: int) -> dict:
        return {
            "id": sid,
            "name": f"池化曲目 {idx:03d}",
            "ar": [{"name": f"歌手{idx % 5}"}],
            "al": {"name": "大歌单专辑", "picUrl": f"http://p1.music.126.net/{sid}.jpg"},
            "dt": 205_000,
        }

    def _fake_get(url: str, *, headers=None, timeout=None, allow_redirects=False, stream=True):
        assert allow_redirects is False
        assert pooled.verify is True
        session_calls.append(url)
        parsed = urlsplit(url)
        qs = parse_qs(parsed.query)
        if parsed.path == "/api/v6/playlist/detail":
            payload = {
                "code": 200,
                "playlist": {
                    "name": "520首池化大歌单",
                    "trackCount": total_tracks,
                    "tracks": [_mk_song(sid, i) for i, sid in enumerate(all_ids[:20], start=1)],
                    "trackIds": [{"id": sid} for sid in all_ids],
                },
            }
            return _FakeRequestsResponse(
                json.dumps(payload).encode("utf-8"),
                status_code=200,
                headers={"Content-Type": "application/json"},
                url=url,
            )
        if parsed.path == "/api/song/detail":
            req_ids = json.loads(qs["ids"][0])
            songs = [_mk_song(sid, id_to_idx[sid]) for sid in req_ids]
            return _FakeRequestsResponse(
                json.dumps({"code": 200, "songs": songs}).encode("utf-8"),
                status_code=200,
                headers={"Content-Type": "application/json"},
                url=url,
            )
        raise AssertionError(f"Unexpected pooled playlist URL: {url}")

    monkeypatch.setattr(pooled, "get", _fake_get)
    prov = QingLineProvider(source_id="wy", provider_id="qing_wy", name="小云源", session=pooled)
    result = fetch_netease_playlist("520001", provider=prov, batch_size=100)

    assert result.track_count == 520
    assert result.total == 520
    assert result.truncated is False
    assert result.batches_fetched == 6  # 1 detail + 5 batches of 100
    assert len(session_calls) == 6
    assert extract_track_number(result.tracks[0]) == 1
    assert extract_track_number(result.tracks[519]) == 520
    pooled.close()


def test_hub_pooled_96_session_powers_raw_get_toplist_meting_and_podcast(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pooled = build_music_hub_session()
    _assert_session_pool_96(pooled)
    seen_urls: list[str] = []

    def _fake_get(url: str, *, headers=None, timeout=None, allow_redirects=True, stream=True):
        assert pooled.verify is True
        seen_urls.append(url)
        if "u.y.qq.com/cgi-bin/musicu.fcg" in url:
            body = json.dumps({
                "req_0": {
                    "data": {
                        "songInfoList": [{
                            "mid": "0039MnYb0qxYhV",
                            "name": "晴天",
                            "singer": [{"name": "周杰伦"}],
                            "album": {"name": "叶惠美", "mid": "000MkMni19ClKG"},
                            "interval": 269,
                        }]
                    }
                }
            }).encode("utf-8")
            return _FakeRequestsResponse(body, status_code=200, headers={"Content-Type": "application/json"}, url=url)
        if "meting" in url:
            return _FakeRequestsResponse(
                b"",
                status_code=302,
                headers={"Location": "https://m801.music.126.net/meting_pooled.flac"},
                url=url,
            )
        if "feeds.storyfm.cn" in url:
            rss = (
                '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>故事FM</title>'
                '<item><title>Pooled Ep</title><enclosure url="https://cdn.storyfm.example/ep1.mp3" type="audio/mpeg"/></item>'
                "</channel></rss>"
            ).encode("utf-8")
            return _FakeRequestsResponse(rss, status_code=200, headers={"Content-Type": "application/xml"}, url=url)
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(pooled, "get", _fake_get)
    hub = FreeMusicHub(
        registry=_EmptyRegistry(),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
        verify_streams=False,
        http_session=pooled,
    )
    assert hub.http_session is pooled

    top_tracks = hub._load_qq_toplist(26, limit=5)
    assert len(top_tracks) == 1 and top_tracks[0].title == "晴天"

    meting_stream = hub._try_resolve_via_meting("wy", "186016", verify_streams=False)
    assert meting_stream is not None
    assert meting_stream.url == "https://m801.music.126.net/meting_pooled.flac"

    pod_card = FreePlaylistCard(
        card_id="pod-test",
        source="podcast",
        title="故事FM",
        subtitle="纪实",
        category="podcast",
        rss_url="https://feeds.storyfm.cn/storyfm.xml",
    )
    episodes = hub.load_card_tracks(pod_card, limit=5)
    assert len(episodes) == 1 and episodes[0].title == "Pooled Ep"
    assert len(seen_urls) == 3
    pooled.close()


# ============================================================================
# 2. Targeted *.sycdn.kuwo.cn Host Matcher & Safe URL Normalization
# ============================================================================


def test_kuwo_sycdn_san_host_matcher_and_safe_url_normalization() -> None:
    assert KUWO_SYCDN_SAN_HOST == "sycdn.kuwo.cn"
    assert KUWO_SYCDN_SAN_SUFFIX == ".sycdn.kuwo.cn"

    # Strict positive matches (apex + single-label + multi-level CDN hosts)
    for valid_target in (
        "sycdn.kuwo.cn",
        "em.sycdn.kuwo.cn",
        "er.sycdn.kuwo.cn",
        "cu.sycdn.kuwo.cn",
        "other.web.nf01.sycdn.kuwo.cn",
        "OTHER.WEB.RA01.SYCDN.KUWO.CN.",
        "https://em.sycdn.kuwo.cn/abc/resource/s2/song.flac",
        "https://other.web.nf01.sycdn.kuwo.cn/a/b/song.flac?k=1",
        "http://sycdn.kuwo.cn/resource/n1/320.mp3",
    ):
        assert is_kuwo_sycdn_san_host(valid_target) is True, f"Expected Kuwo SAN host: {valid_target!r}"

    # Strict negative matches (spoofing, non-sycdn Kuwo hosts, other CDNs, credentials, non-HTTP)
    for rejected_target in (
        None,
        "",
        "   ",
        ".sycdn.kuwo.cn",
        "..sycdn.kuwo.cn",
        "-bad.sycdn.kuwo.cn",
        "https://sycdn.kuwo.cn.evil.com/song.flac",
        "https://evil-sycdn.kuwo.cn/song.flac",
        "https://fakesycdn.kuwo.cn/song.flac",
        "https://search.kuwo.cn/r.s?all=jay",
        "https://img1.kuwo.cn/star/albumcover/500/a.jpg",
        "https://www.kuwo.cn/play_detail/778899",
        "https://m801.music.126.net/song.flac",
        "https://dl.stream.qqmusic.qq.com/song.flac",
        "https://user:pass@em.sycdn.kuwo.cn/song.flac",
        "ftp://em.sycdn.kuwo.cn/song.flac",
        "http://127.0.0.1/sycdn.kuwo.cn/song.flac",
    ):
        assert is_kuwo_sycdn_san_host(rejected_target) is False, f"False positive on: {rejected_target!r}"

    # Normalization preserves HTTPS by default and downgrades ONLY Kuwo *.sycdn.kuwo.cn on explicit fallback
    raw_kuwo = "https://OTHER.WEB.NF01.SYCDN.KUWO.CN:443/abc/song.flac?token=ok"
    assert normalize_kuwo_sycdn_url(raw_kuwo) == "https://other.web.nf01.sycdn.kuwo.cn/abc/song.flac?token=ok"
    assert (
        normalize_kuwo_sycdn_url(raw_kuwo, force_http_fallback=True)
        == "http://other.web.nf01.sycdn.kuwo.cn/abc/song.flac?token=ok"
    )
    assert kuwo_sycdn_http_fallback_url(raw_kuwo) == "http://other.web.nf01.sycdn.kuwo.cn/abc/song.flac?token=ok"

    # Non-Kuwo URLs are NEVER downgraded even when force_http_fallback=True
    for non_kuwo in (
        "https://m801.music.126.net/full.flac",
        "https://dl.stream.qqmusic.qq.com/full.flac",
        "https://sycdn.kuwo.cn.evil.com/fake.flac",
        "https://search.kuwo.cn/r.s?all=test",
    ):
        assert kuwo_sycdn_http_fallback_url(non_kuwo) == ""
        assert normalize_kuwo_sycdn_url(non_kuwo, force_http_fallback=True) == non_kuwo

    # Non-standard ports and fragments rejected
    assert kuwo_sycdn_http_fallback_url("https://em.sycdn.kuwo.cn:8443/song.flac") == ""
    assert kuwo_sycdn_http_fallback_url("https://em.sycdn.kuwo.cn/song.flac#frag") == ""

    # Error matcher strictly pairs host + TLS/SAN error
    ssl_err = _san_ssl_error("other.web.nf01.sycdn.kuwo.cn")
    assert is_tls_san_mismatch_error(ssl_err) is True
    assert is_kuwo_sycdn_san_error("https://other.web.nf01.sycdn.kuwo.cn/song.flac", ssl_err) is True
    assert is_kuwo_sycdn_san_error("https://m801.music.126.net/song.flac", ssl_err) is False
    assert is_kuwo_sycdn_san_error("https://sycdn.kuwo.cn.evil.com/song.flac", ssl_err) is False
    assert is_kuwo_sycdn_san_error("https://em.sycdn.kuwo.cn/song.flac", TimeoutError("timed out")) is False


# ============================================================================
# 3. Kuwo *.sycdn.kuwo.cn SAN Guard Recovery & Attached Candidate Failover
# ============================================================================


@pytest.mark.parametrize(
    ("quality", "kuwo_https_url", "expected_http_url", "magic_bytes", "content_type", "total_bytes", "expected_codec"),
    [
        (
            "lossless",
            "https://other.web.nf01.sycdn.kuwo.cn/a1b2/resource/s2/778899.flac",
            "http://other.web.nf01.sycdn.kuwo.cn/a1b2/resource/s2/778899.flac",
            b"fLaC\x00\x00\x00\x22" + b"\x00" * 56,
            "audio/flac",
            34_560_000,
            "flac",
        ),
        (
            "exhigh",
            "https://em.sycdn.kuwo.cn/c3d4/resource/n1/778899.mp3",
            "http://em.sycdn.kuwo.cn/c3d4/resource/n1/778899.mp3",
            b"ID3\x03\x00" + b"\x00" * 59,
            "audio/mpeg",
            9_840_000,
            "mp3",
        ),
    ],
)
def test_hub_kuwo_sycdn_flac_and_320k_san_mismatch_recovers_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    quality: str,
    kuwo_https_url: str,
    expected_http_url: str,
    magic_bytes: bytes,
    content_type: str,
    total_bytes: int,
    expected_codec: str,
) -> None:
    pooled = build_music_hub_session()
    _assert_session_pool_96(pooled)
    probed_urls: list[str] = []

    def _fake_get(url: str, *, headers=None, timeout=None, allow_redirects=False, stream=True):
        assert pooled.verify is True, "Session TLS verification must NEVER be disabled globally"
        probed_urls.append(url)
        if url == kuwo_https_url:
            raise _san_ssl_error(urlsplit(url).hostname or "")
        if url == expected_http_url:
            return _FakeRequestsResponse(
                magic_bytes,
                status_code=206,
                headers={
                    "Content-Type": content_type,
                    "Content-Range": f"bytes 0-63/{total_bytes}",
                },
                url=url,
            )
        raise AssertionError(f"Unexpected probe URL: {url}")

    monkeypatch.setattr(pooled, "get", _fake_get)

    class _KuwoGateway:
        def resolve(self, source: str, rid: str, tier: str, **_kw):
            if source == "kw" and rid == "778899" and tier == quality:
                return {"url": kuwo_https_url}
            return {}

    hub = FreeMusicHub(
        registry=_EmptyRegistry(),
        gateway=_KuwoGateway(),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
        verify_streams=True,
        enable_live_clusters=False,
        enable_universal_fallback=False,
        http_session=pooled,
    )

    wy_backup = _mk_track("wy", "186016", "晴天", "周杰伦")
    kw_primary = _mk_track("kw", "778899", "晴天", "周杰伦", candidate_tracks=(wy_backup,))

    stream = hub.resolve_stream(kw_primary, quality=quality, verify_streams=True)
    assert stream.url == expected_http_url
    assert stream.source == "kw"
    assert stream.codec == expected_codec
    assert probed_urls == [kuwo_https_url, expected_http_url]
    assert pooled.verify is True
    pooled.close()


def test_hub_kuwo_sycdn_san_unrecoverable_fails_over_to_attached_candidate_with_zero_search(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When Kuwo *.sycdn.kuwo.cn fails TLS SAN AND HTTP fallback also fails, failover hits attached candidate."""
    pooled = build_music_hub_session()
    probed_urls: list[str] = []
    search_calls: list[str] = []

    class _NoSearchRegistry:
        def providers(self):
            def _forbid_search(q: str, *_a, **_kw):
                search_calls.append(q)
                return SimpleNamespace(items=[])

            return [SimpleNamespace(info=SimpleNamespace(id="qing_wy"), search=_forbid_search)]

    kuwo_https = "https://er.sycdn.kuwo.cn/bad/resource/s2/778899.flac"
    kuwo_http = "http://er.sycdn.kuwo.cn/bad/resource/s2/778899.flac"
    wy_https = "https://m801.music.126.net/186016_lossless.flac"

    def _fake_get(url: str, *, headers=None, timeout=None, allow_redirects=False, stream=True):
        assert pooled.verify is True
        probed_urls.append(url)
        if url == kuwo_https:
            raise _san_ssl_error("er.sycdn.kuwo.cn")
        if url == kuwo_http:
            return _FakeRequestsResponse(b"Not Found", status_code=404, headers={"Content-Type": "text/plain"}, url=url)
        if url == wy_https:
            return _FakeRequestsResponse(
                b"fLaC\x00\x00\x00\x22" + b"\x00" * 56,
                status_code=206,
                headers={"Content-Type": "audio/flac", "Content-Range": "bytes 0-63/31457280"},
                url=url,
            )
        raise AssertionError(f"Unexpected probe URL: {url}")

    monkeypatch.setattr(pooled, "get", _fake_get)

    gw_attempts: list[tuple[str, str, str]] = []

    class _FailoverGateway:
        def resolve(self, source: str, rid: str, tier: str, **_kw):
            gw_attempts.append((source, rid, tier))
            if source == "kw" and tier == "lossless":
                return {"url": kuwo_https}
            if source == "wy" and tier == "lossless":
                return {"url": wy_https}
            return {}

    hub = FreeMusicHub(
        registry=_NoSearchRegistry(),
        gateway=_FailoverGateway(),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
        verify_streams=True,
        enable_live_clusters=False,
        enable_universal_fallback=False,
        http_session=pooled,
    )

    wy_cand = _mk_track("wy", "186016", "晴天", "周杰伦")
    qq_cand = _mk_track("qq", "0039MnYb0qxYhV", "晴天", "周杰伦")
    kw_primary = _mk_track("kw", "778899", "晴天", "周杰伦", candidate_tracks=(wy_cand, qq_cand))

    stream = hub.resolve_stream(kw_primary, quality="lossless", verify_streams=True)
    assert stream.url == wy_https
    assert stream.source == "wy"
    assert stream.codec == "flac"
    assert stream.fallback_used is True
    assert search_calls == []
    assert probed_urls == [kuwo_https, kuwo_http, wy_https]
    assert gw_attempts == [("kw", "778899", "lossless"), ("wy", "186016", "lossless")]
    assert is_music_node_tripped(HAITANGW_HOST) is False
    pooled.close()


def test_real_qing_gateway_kuwo_san_error_does_not_trip_haitangw_and_fails_over(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If Kuwo resolver surfaces a TLS SAN mismatch on real QingGateway, HAITANGW_HOST stays healthy."""
    pooled = build_music_hub_session()
    wy_https = "https://m801.music.126.net/wy_rescue.flac"

    def _fake_get(url: str, *, headers=None, timeout=None, allow_redirects=False, stream=True):
        assert pooled.verify is True
        if url == wy_https:
            return _FakeRequestsResponse(
                b"fLaC\x00\x00\x00\x22" + b"\x00" * 56,
                status_code=206,
                headers={"Content-Type": "audio/flac", "Content-Range": "bytes 0-63/30000000"},
                url=url,
            )
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(pooled, "get", _fake_get)

    class _KuwoSslQing(QingGateway):
        def __init__(self):
            super().__init__(opener=SimpleNamespace(open=lambda *_a, **_kw: None))

        def resolve(self, source: str, rid: str, level: str, *, cancel=None, timeout=12.0, fresh=False):
            _ = (cancel, timeout, fresh)
            if source == "kw":
                raise _san_ssl_error("other.web.nf01.sycdn.kuwo.cn")
            if source == "wy" and level == "lossless":
                return {"url": wy_https}
            return {}

    hub = FreeMusicHub(
        registry=_EmptyRegistry(),
        gateway=_KuwoSslQing(),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
        verify_streams=True,
        enable_live_clusters=False,
        enable_universal_fallback=False,
        http_session=pooled,
    )
    hub._http_json_get = lambda *_a, **_kw: {}  # type: ignore[method-assign]

    wy_cand = _mk_track("wy", "186016", "晴天", "周杰伦")
    kw_primary = _mk_track("kw", "778899", "晴天", "周杰伦", candidate_tracks=(wy_cand,))

    stream = hub.resolve_stream(kw_primary, quality="lossless", verify_streams=True)
    assert stream.url == wy_https
    assert stream.source == "wy"
    assert stream.fallback_used is True
    assert is_music_node_tripped(HAITANGW_HOST) is False
    pooled.close()


def test_qing_line_provider_kuwo_san_guard_recovers_flac_and_320k_and_drops_dead_fallback() -> None:
    """QingLineProvider.detail() recovers Kuwo *.sycdn.kuwo.cn FLAC/320k and drops unrecoverable SSL failures."""
    probe_calls: list[str] = []

    def _probe(url: str, *, cancel=None, timeout=10.0):
        _ = (cancel, timeout)
        probe_calls.append(url)
        if url.startswith("https://other.web.nf01.sycdn.kuwo.cn/"):
            raise _san_ssl_error("other.web.nf01.sycdn.kuwo.cn")
        if url == "http://other.web.nf01.sycdn.kuwo.cn/track.flac":
            return SimpleNamespace(prefix=b"fLaC\x00\x00\x00\x22", total_bytes=36_000_000, url=url)
        if url.startswith("https://em.sycdn.kuwo.cn/"):
            raise _san_ssl_error("em.sycdn.kuwo.cn")
        if url == "http://em.sycdn.kuwo.cn/track-320.mp3":
            return SimpleNamespace(prefix=b"ID3\x03\x00", total_bytes=9_600_000, url=url)
        if url.startswith("https://dead.sycdn.kuwo.cn/"):
            raise _san_ssl_error("dead.sycdn.kuwo.cn")
        if url.startswith("http://dead.sycdn.kuwo.cn/"):
            raise OSError("connection refused")
        raise AssertionError(f"Unexpected probe URL: {url}")

    class _FakeGw:
        def resolve(self, source: str, rid: str, level: str, *, cancel=None, timeout=10.0):
            _ = (source, rid, cancel, timeout)
            urls = {
                "lossless": "https://other.web.nf01.sycdn.kuwo.cn/track.flac",
                "exhigh": "https://em.sycdn.kuwo.cn/track-320.mp3",
                "standard": "https://dead.sycdn.kuwo.cn/track-128.mp3",
            }
            return {"url": urls[level], "level": level}

    def _fetch(url: str, **_kw):
        return QP.MetadataResponse(url, json.dumps({"data": {"qualities": []}}).encode("utf-8"), "application/json")

    provider = QingLineProvider(
        source_id="kw",
        provider_id="qing_kw",
        name="小窝源",
        fetch=_fetch,
        gateway=_FakeGw(),
        probe=_probe,
    )
    item = CatalogItem("qing_kw", "778899", "music", "晴天", creators=("周杰伦",), duration=269)
    options = provider.detail(item)

    # FLAC & 320k recovered cleanly to normalized http://*.sycdn.kuwo.cn with evidence; dead fallback dropped!
    assert [opt.url for opt in options] == [
        "http://other.web.nf01.sycdn.kuwo.cn/track.flac",
        "http://em.sycdn.kuwo.cn/track-320.mp3",
    ]
    assert [opt.format for opt in options] == ["FLAC", "MP3"]
    assert all("kuwo:sycdn_san_fallback" in opt.evidence for opt in options)
    assert probe_calls == [
        "https://other.web.nf01.sycdn.kuwo.cn/track.flac",
        "http://other.web.nf01.sycdn.kuwo.cn/track.flac",
        "https://em.sycdn.kuwo.cn/track-320.mp3",
        "http://em.sycdn.kuwo.cn/track-320.mp3",
        "https://dead.sycdn.kuwo.cn/track-128.mp3",
        "http://dead.sycdn.kuwo.cn/track-128.mp3",
    ]


def test_kuwo_san_fallback_guards_against_redirect_loops_and_ssrf(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pooled = build_music_hub_session()
    seen: list[str] = []

    def _fake_get(url: str, *, headers=None, timeout=None, allow_redirects=False, stream=True):
        seen.append(url)
        # Case 1: HTTPS SAN error -> HTTP redirects back to HTTPS -> must NOT infinite loop!
        if url == "https://em.sycdn.kuwo.cn/loop.flac":
            raise _san_ssl_error("em.sycdn.kuwo.cn")
        if url == "http://em.sycdn.kuwo.cn/loop.flac":
            return _FakeRequestsResponse(
                b"",
                status_code=302,
                headers={"Location": "https://em.sycdn.kuwo.cn/loop.flac"},
                url=url,
            )
        # Case 2: HTTPS SAN error -> HTTP redirects to loopback SSRF target -> strictly blocked!
        if url == "https://em.sycdn.kuwo.cn/ssrf.flac":
            raise _san_ssl_error("em.sycdn.kuwo.cn")
        if url == "http://em.sycdn.kuwo.cn/ssrf.flac":
            return _FakeRequestsResponse(
                b"",
                status_code=302,
                headers={"Location": "http://127.0.0.1:8080/internal.flac"},
                url=url,
            )
        raise AssertionError(f"Unexpected URL reached transport: {url}")

    monkeypatch.setattr(pooled, "get", _fake_get)
    hub = FreeMusicHub(
        registry=_EmptyRegistry(),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
        verify_streams=True,
        http_session=pooled,
    )

    ok_loop, meta_loop = hub._probe_audio_url("https://em.sycdn.kuwo.cn/loop.flac")
    assert ok_loop is False
    assert meta_loop.get("reason") == "kuwo_sycdn_san_fallback_failed"
    assert seen == [
        "https://em.sycdn.kuwo.cn/loop.flac",
        "http://em.sycdn.kuwo.cn/loop.flac",
        "https://em.sycdn.kuwo.cn/loop.flac",
    ]

    seen.clear()
    ok_ssrf, _ = hub._probe_audio_url("https://em.sycdn.kuwo.cn/ssrf.flac")
    assert ok_ssrf is False
    assert not any("127.0.0.1" in u for u in seen)
    pooled.close()


# ============================================================================
# 4. Strict Non-Kuwo SSL Preservation (NEVER Disable SSL Globally!)
# ============================================================================


@pytest.mark.parametrize(
    "non_kuwo_https_url",
    [
        "https://m801.music.126.net/bad_cert.flac",
        "https://dl.stream.qqmusic.qq.com/bad_cert.flac",
        "https://sycdn.kuwo.cn.evil.com/spoofed.flac",
        "https://evil-sycdn.kuwo.cn/spoofed.flac",
        "https://search.kuwo.cn/bad_cert.flac",
    ],
)
def test_non_kuwo_hosts_preserve_strict_ssl_with_zero_http_downgrade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    non_kuwo_https_url: str,
) -> None:
    pooled = build_music_hub_session()
    probe_requests: list[str] = []

    def _fake_get(url: str, *, headers=None, timeout=None, allow_redirects=False, stream=True):
        assert pooled.verify is True
        probe_requests.append(url)
        if url.startswith("http://"):
            raise AssertionError(f"SECURITY VIOLATION: non-Kuwo host downgraded to HTTP: {url}")
        raise _san_ssl_error(urlsplit(url).hostname or "")

    monkeypatch.setattr(pooled, "get", _fake_get)
    hub = FreeMusicHub(
        registry=_EmptyRegistry(),
        gateway=SimpleNamespace(resolve=lambda *_a, **_kw: {"url": non_kuwo_https_url}),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
        verify_streams=True,
        enable_live_clusters=False,
        enable_universal_fallback=False,
        http_session=pooled,
    )

    # 1. Direct stream probe fails closed with reason == "ssl_error" and ZERO HTTP attempts
    ok, meta = hub._probe_audio_url(non_kuwo_https_url)
    assert ok is False
    assert meta.get("reason") == "ssl_error"
    assert probe_requests == [non_kuwo_https_url]

    # 2. _http_raw_get fails closed by raising SSLError with ZERO HTTP attempts
    probe_requests.clear()
    with pytest.raises(requests.exceptions.SSLError):
        hub._http_raw_get(non_kuwo_https_url, timeout=1.0)
    assert probe_requests == [non_kuwo_https_url]

    # 3. resolve_stream fails closed (PlaybackError) when non-Kuwo HTTPS cert is invalid
    probe_requests.clear()
    tr = _mk_track("wy", "186016", "晴天", "周杰伦")
    with pytest.raises(PlaybackError):
        hub.resolve_stream(tr, quality="lossless", verify_streams=True)
    assert all(u.startswith("https://") for u in probe_requests)
    assert pooled.verify is True
    pooled.close()


def test_qing_provider_non_kuwo_strict_ssl_in_pooled_fetch_and_gateway_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Pooled metadata fetch fails closed on non-Kuwo SSLError with zero HTTP downgrade
    pooled = build_qing_http_session()
    seen_urls: list[str] = []

    def _ssl_fail_get(url: str, *, headers=None, timeout=None, allow_redirects=False, stream=True):
        assert pooled.verify is True
        seen_urls.append(url)
        if url.startswith("http://"):
            raise AssertionError(f"Non-Kuwo metadata URL downgraded to HTTP: {url}")
        raise _san_ssl_error(urlsplit(url).hostname or "")

    monkeypatch.setattr(pooled, "get", _ssl_fail_get)
    wy_prov = QingLineProvider(source_id="wy", provider_id="qing_wy", name="小云源", session=pooled)
    with pytest.raises(MediaTransportError) as exc_info:
        wy_prov.search("周杰伦", limit=5)
    assert is_tls_san_mismatch_error(exc_info.value) is True
    assert len(seen_urls) == 1 and seen_urls[0].startswith("https://music.163.com/")
    assert pooled.verify is True
    pooled.close()

    # 2. Gateway probe rejects non-Kuwo SSLError strictly (never returns broken option, never tries HTTP)
    probe_urls: list[str] = []

    def _strict_probe(url: str, *, cancel=None, timeout=10.0):
        _ = (cancel, timeout)
        probe_urls.append(url)
        if url.startswith("http://"):
            raise AssertionError(f"Non-Kuwo gateway media downgraded to HTTP: {url}")
        raise _san_ssl_error(urlsplit(url).hostname or "")

    class _BadCertWyGw:
        def resolve(self, source: str, rid: str, level: str, *, cancel=None, timeout=10.0):
            _ = (source, rid, cancel, timeout)
            if level == "lossless":
                return {"url": "https://m801.music.126.net/bad_cert.flac"}
            return {}

    def _empty_fetch(url: str, **_kw):
        return QP.MetadataResponse(url, json.dumps({"data": {"qualities": []}}).encode("utf-8"), "application/json")

    prov = QingLineProvider(
        source_id="wy",
        provider_id="qing_wy",
        name="小云源",
        fetch=_empty_fetch,
        gateway=_BadCertWyGw(),
        probe=_strict_probe,
        meting_fallback=False,
    )
    item = CatalogItem("qing_wy", "186016", "music", "晴天", creators=("周杰伦",), duration=269)
    opts = prov.detail(item)
    assert len(opts) == 1 and opts[0].availability == "unavailable"
    assert probe_urls == ["https://m801.music.126.net/bad_cert.flac"]

    # 3. Global Python SSL defaults remain strictly CERT_REQUIRED + check_hostname=True
    default_ctx = ssl.create_default_context()
    assert default_ctx.verify_mode == ssl.CERT_REQUIRED
    assert default_ctx.check_hostname is True


# ============================================================================
# 5. Contract Preservation (Original-Over-Cover, Candidates & UTF-8 LF Hygiene)
# ============================================================================


def test_original_over_cover_ranking_candidate_attachment_and_utf8_lf_hygiene() -> None:
    official_qq = _mk_track("qq", "0039MnYb0qxYhV", "晴天", "周杰伦", album="叶惠美", duration_s=269)
    official_wy = _mk_track("wy", "186016", "晴天", "周杰伦", album="叶惠美", duration_s=269)
    official_kw = _mk_track("kw", "778899", "晴天", "周杰伦", album="叶惠美", duration_s=269)
    cover = _mk_track("wy", "999999", "晴天 (翻唱)", "路人甲", album="翻唱集", duration_s=269)

    ranked = deduplicate_and_rank_tracks([cover, official_kw, official_wy, official_qq], query="周杰伦 晴天")
    assert [t.source for t in ranked[:3]] == ["qq", "wy", "kw"]
    assert [c.source for c in ranked[0].candidate_tracks] == ["wy", "kw"]
    assert all(c.track_id != cover.track_id for c in ranked[0].candidate_tracks)

    # Idempotence of candidate attachment
    assert attach_cross_platform_candidates(ranked) == ranked

    # Strict UTF-8 (no BOM) + LF-only line endings across all D18-owned repo files
    for fp in (Path(QP.__file__).resolve(), Path(H.__file__).resolve(), Path(__file__).resolve()):
        raw = fp.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM found in {fp.name}"
        assert b"\r\n" not in raw, f"CRLF line endings found in {fp.name}"
        raw.decode("utf-8")


def test_qing_provider_meting_kuwo_san_recovery_and_pooled_fetch_kuwo_san_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. _resolve_meting recovers Kuwo *.sycdn.kuwo.cn FLAC when HTTPS probe hits TLS SAN mismatch
    probe_seen: list[str] = []

    def _meting_probe(url: str, *, cancel=None, timeout=10.0):
        _ = (cancel, timeout)
        probe_seen.append(url)
        if url == "https://other.web.ra01.sycdn.kuwo.cn/resource/s1/999.flac":
            raise _san_ssl_error("other.web.ra01.sycdn.kuwo.cn")
        if url == "http://other.web.ra01.sycdn.kuwo.cn/resource/s1/999.flac":
            return SimpleNamespace(prefix=b"fLaC\x00\x00\x00\x22", total_bytes=28_000_000, url=url)
        raise AssertionError(f"Unexpected meting probe URL: {url}")

    def _meting_fetch(url: str, **_kw):
        if "meting" in url:
            payload = [{"url": "https://other.web.ra01.sycdn.kuwo.cn/resource/s1/999.flac"}]
            return QP.MetadataResponse(url, json.dumps(payload).encode("utf-8"), "application/json")
        return QP.MetadataResponse(url, json.dumps({"result": {"songCount": 0}, "code": 200}).encode("utf-8"), "application/json")

    prov = QingLineProvider(
        source_id="kw",
        provider_id="qing_kw",
        name="小窝源",
        fetch=_meting_fetch,
        probe=_meting_probe,
        meting_fallback=True,
    )
    item = CatalogItem("qing_kw", "999", "music", "晴天", creators=("周杰伦",), duration=269)
    opts = prov.detail(item)
    assert len(opts) == 1
    assert opts[0].url == "http://other.web.ra01.sycdn.kuwo.cn/resource/s1/999.flac"
    assert opts[0].format == "FLAC"
    assert "kuwo:sycdn_san_fallback" in opts[0].evidence
    assert probe_seen == [
        "https://other.web.ra01.sycdn.kuwo.cn/resource/s1/999.flac",
        "http://other.web.ra01.sycdn.kuwo.cn/resource/s1/999.flac",
    ]

    # 2. _fetch_via_pooled_session recovers *.sycdn.kuwo.cn on SSLError (once) while preserving strict TLS
    pooled = build_qing_http_session()
    pooled_urls: list[str] = []

    def _pooled_get(url: str, *, headers=None, timeout=None, allow_redirects=False, stream=True):
        assert pooled.verify is True
        pooled_urls.append(url)
        if url == "https://em.sycdn.kuwo.cn/meta/info.json":
            raise _san_ssl_error("em.sycdn.kuwo.cn")
        if url == "http://em.sycdn.kuwo.cn/meta/info.json":
            return _FakeRequestsResponse(
                b'{"ok":true}',
                status_code=200,
                headers={"Content-Type": "application/json"},
                url=url,
            )
        raise AssertionError(f"Unexpected pooled URL: {url}")

    monkeypatch.setattr(pooled, "get", _pooled_get)
    meta_resp = QP._fetch_via_pooled_session("https://em.sycdn.kuwo.cn/meta/info.json", session=pooled, timeout=5.0)
    assert meta_resp.status == 200
    assert meta_resp.url == "http://em.sycdn.kuwo.cn/meta/info.json"
    assert json.loads(meta_resp.body.decode("utf-8")) == {"ok": True}
    assert pooled_urls == [
        "https://em.sycdn.kuwo.cn/meta/info.json",
        "http://em.sycdn.kuwo.cn/meta/info.json",
    ]
    pooled.close()


def test_d18_owned_files_pass_privacy_gate_zero_hits(tmp_path: Path) -> None:
    from tools import privacy_gate

    needles = privacy_gate.words() or [b"localownercheck"]
    staged = tmp_path / "d18_stage"
    staged.mkdir()
    for fp in (Path(QP.__file__).resolve(), Path(H.__file__).resolve(), Path(__file__).resolve()):
        raw = fp.read_bytes()
        assert not privacy_gate.hit(fp.name.encode("utf-8") + b"\n" + raw, needles), f"privacy hit in {fp.name}"
        (staged / fp.name).write_bytes(raw)
    assert privacy_gate.scan_tree(staged, needles) == []

