"""Comprehensive offline mocked tests for Wave 2 P7 Backend Resource Source Expansion."""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from cozone.core.aggregation_models import CatalogItem
from cozone.core.aggregation_sources import SourceRegistry, builtin_sources
from cozone.core.collection_admission import create_collection_spec
from cozone.core import netdisk_search_adapters as nd_adapters
from cozone.core import netdisk_source_health as health_mod
from cozone.core.media_transport import MediaCancelled
from cozone.core.netdisk_search_adapters import _http_fetch, search_netdisk_sources
from cozone.core.netdisk_search_models import MAX_NETDISK_SOURCES, SOURCE_KINDS, NetdiskSource
from cozone.core.netdisk_search_store import (
    SOURCE_PACK_SCHEMA,
    compute_source_pack_checksum,
    curated_netdisk_source_presets,
    export_source_pack,
    import_source_pack,
    validate_source_pack_entry,
)
from cozone.core.netdisk_source_health import NetdiskSourceCircuitBreaker, NetdiskSourceHealth
from cozone.core.open_books_ext import ArxivBooksProvider, DoabBooksProvider
from cozone.core import opds_provider as O
from cozone.core.podcast_provider import PodcastRssProvider, parse_podcast_rss, validate_podcast_url


# ---------------------------------------------------------------------------
# 1. Netdisk Source Circuit Breaker
# ---------------------------------------------------------------------------
def test_circuit_breaker_trip_cooldown_half_open_and_recovery(tmp_path):
    health = NetdiskSourceHealth(tmp_path, fail_threshold=3, cooldown_seconds=60)
    cb = NetdiskSourceCircuitBreaker(fail_threshold=3, cooldown_seconds=30.0, health=health)
    t0 = 1000.0

    assert cb.status("s1", now=t0) == "healthy"
    assert cb.allow_request("s1", now=t0) is True

    # Two consecutive failures -> degraded, still allowed
    assert cb.record_failure("s1", "HTTP 502", now=t0 + 1) == "degraded"
    assert cb.status("s1", now=t0 + 1) == "degraded"
    assert cb.record_failure("s1", "Read timed out", is_timeout=True, now=t0 + 2) == "degraded"
    assert cb.allow_request("s1", now=t0 + 2) is True

    # Third consecutive failure -> trips open_circuit
    assert cb.record_failure("s1", "HTTP 503", now=t0 + 3) == "open_circuit"
    assert cb.is_open("s1", now=t0 + 5) is True
    assert cb.allow_request("s1", now=t0 + 5) is False
    # Explicit single-source retry is NEVER blocked
    assert cb.allow_request("s1", explicit_retry=True, now=t0 + 5) is True

    snap = cb.snapshot("s1", now=t0 + 10)
    assert snap["status"] == "open_circuit"
    assert snap["timeout_count"] == 1
    assert snap["trip_count"] == 1
    assert snap["cooldown_remaining_s"] > 0

    # After cooldown expires -> automatic half-open (degraded + half_open=True)
    t_after = t0 + 35.0
    assert cb.is_half_open("s1", now=t_after) is True
    assert cb.status("s1", now=t_after) == "degraded"
    assert cb.try_acquire("s1", now=t_after) is True
    # Concurrent second probe is throttled while first half-open probe is in flight
    assert cb.try_acquire("s1", now=t_after) is False

    # Half-open probe failure re-trips immediately
    assert cb.record_failure("s1", "still failing", now=t_after + 1) == "open_circuit"
    assert cb.is_open("s1", now=t_after + 2) is True

    # Advance past second cooldown -> probe succeeds -> recovers to healthy
    t_recover = t_after + 35.0
    assert cb.try_acquire("s1", now=t_recover) is True
    assert cb.record_success("s1", latency_ms=110, now=t_recover + 1) == "healthy"
    assert cb.status("s1", now=t_recover + 1) == "healthy"
    assert cb.is_open("s1", now=t_recover + 1) is False

    exported = cb.export_status(["s1", "s_unseen"], now=t_recover + 1)
    assert exported["s1"]["status"] == "healthy"
    assert exported["s_unseen"]["status"] == "healthy"
    assert cb.status_map(["s1", "s_unseen"], now=t_recover + 1) == {"s1": "healthy", "s_unseen": "healthy"}
    assert "成功率" in health.summary_text("s1", now=t_recover + 1)


def test_search_netdisk_sources_circuit_breaker_and_explicit_retry():
    now_box = [5000.0]
    cb = NetdiskSourceCircuitBreaker(fail_threshold=2, cooldown_seconds=60.0, clock=lambda: now_box[0])
    s_bad = NetdiskSource(id="bad_ps", name="BadPS", kind="pansou_api", endpoint="https://bad.example/api/search")
    s_good = NetdiskSource(id="good_ps", name="GoodPS", kind="pansou_api", endpoint="https://good.example/api/search")

    calls: list[str] = []
    good_payload = json.dumps({"data": {"merged_by_type": {"lanzou": [{"url": "https://wwa.lanzoum.com/iOk1", "note": "Good Tool"}]}}})
    bad_recovered_payload = json.dumps({"data": {"merged_by_type": {"lanzou": [{"url": "https://wwa.lanzoum.com/iOk2", "note": "Recovered Tool"}]}}})
    bad_up = [False]

    def fake_fetch(url, **_kwargs):
        calls.append(url)
        if "bad.example" in url:
            if not bad_up[0]:
                return 503, "Service Unavailable", url
            return 200, bad_recovered_payload, url
        return 200, good_payload, url

    # Trip bad_ps after 2 failed searches
    for _ in range(2):
        hits, states = search_netdisk_sources([s_bad, s_good], "tool", fetcher=fake_fetch, circuit_breaker=cb)
        assert states["bad_ps"]["state"] == "error"
        assert states["good_ps"]["state"] == "ok"
        assert len(hits) == 1

    assert cb.status("bad_ps") == "open_circuit"
    calls.clear()

    # Subsequent batch search skips bad_ps without calling fetcher for bad.example
    hits, states = search_netdisk_sources([s_bad, s_good], "tool", fetcher=fake_fetch, circuit_breaker=cb)
    assert states["bad_ps"]["state"] == "open_circuit"
    assert states["bad_ps"]["circuit_status"] == "open_circuit"
    assert all("bad.example" not in u for u in calls)
    assert len(hits) == 1

    # Explicit single-source user retry bypasses open circuit and recovers bad_ps when upstream heals
    bad_up[0] = True
    hits_retry, states_retry = search_netdisk_sources(
        [s_bad],
        "tool",
        fetcher=fake_fetch,
        circuit_breaker=cb,
        explicit_retry=True,
    )
    assert states_retry["bad_ps"]["state"] == "ok"
    assert states_retry["bad_ps"]["circuit_status"] == "healthy"
    assert len(hits_retry) == 1
    assert cb.status("bad_ps") == "healthy"


# ---------------------------------------------------------------------------
# 2. Signed / Validated Source Pack Import & Export + Curated Presets
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "bad_entry",
    [
        {"id": "s1", "name": "Bad Scheme", "kind": "wp_json", "endpoint": "http://public.example/wp-json/wp/v2/posts"},
        {"id": "s2", "name": "File Scheme", "kind": "custom_json", "endpoint": "file:///etc/passwd"},
        {"id": "s3", "name": "SSRF Loopback", "kind": "wp_json", "endpoint": "https://127.0.0.1/wp-json"},
        {"id": "s4", "name": "SSRF Localhost", "kind": "rss_atom_web", "endpoint": "https://localhost/feed.xml"},
        {"id": "s5", "name": "SSRF Metadata", "kind": "custom_json", "endpoint": "http://169.254.169.254/latest/meta-data/"},
        {"id": "s6", "name": "SSRF IPv6", "kind": "pansou_api", "endpoint": "http://[::1]:8888/api/search"},
        {"id": "s7", "name": "SSRF Octal", "kind": "custom_json", "endpoint": "https://0177.0.0.1/api"},
        {"id": "s8", "name": "SSRF Comma Hidden", "kind": "pansou_api", "endpoint": "https://ok.example/api,http://127.0.0.1:8888/api"},
        {"id": "s9", "name": "Credentials", "kind": "wp_json", "endpoint": "https://user:pass@public.example/wp-json"},
        {"id": "s10", "name": "Bad Kind", "kind": "exec_script", "endpoint": "https://public.example/api"},
        {"id": "s11", "name": "Smuggled Flag", "kind": "pansou_api", "endpoint": "http://127.0.0.1:8888/api", "allow_private": True},
        {"id": "../escape", "name": "Bad ID", "kind": "wp_json", "endpoint": "https://public.example/wp-json"},
    ],
)
def test_validate_source_pack_entry_rejects_ssrf_bad_scheme_and_invalid_kinds(bad_entry):
    with pytest.raises(ValueError):
        validate_source_pack_entry(bad_entry, allow_private=False)


def test_validate_source_pack_entry_allows_private_only_on_manual_local_custom_or_pansou():
    local_ps = {
        "id": "local_ps",
        "name": "Local PanSou",
        "kind": "pansou_api",
        "endpoint": "http://127.0.0.1:8888/api/search",
    }
    local_cj = {
        "id": "local_cj",
        "name": "Local Custom JSON",
        "kind": "custom_json",
        "endpoint": "http://192.168.1.50:9000/search?kw={keyword}",
    }
    local_wp = {
        "id": "local_wp",
        "name": "Local WP",
        "kind": "wp_json",
        "endpoint": "http://127.0.0.1/wp-json/wp/v2/posts",
    }
    assert validate_source_pack_entry(local_ps, allow_private=True).id == "local_ps"
    assert validate_source_pack_entry(local_cj, allow_private=True).id == "local_cj"
    with pytest.raises(ValueError):
        validate_source_pack_entry(local_wp, allow_private=True)
    # External non-HTTPS still rejected even when allow_private=True
    with pytest.raises(ValueError):
        validate_source_pack_entry(
            {"id": "ext_http", "name": "Ext HTTP", "kind": "custom_json", "endpoint": "http://public.example/api"},
            allow_private=True,
        )


def test_source_pack_export_checksum_tamper_detection_and_deterministic_merge():
    s1 = NetdiskSource(
        id="oss_gh",
        name="GitHub Open Software",
        kind="github_lanzou",
        endpoint="https://api.github.com/search/repositories",
        platforms=("lanzou",),
        token="secret-should-be-redacted",
    )
    s2 = NetdiskSource(
        id="oss_rss",
        name="Open Software RSS",
        kind="rss_atom_web",
        endpoint="https://archive.org/services/collection-rss.php?collection=open_source_software",
    )
    pack_text = export_source_pack([s1, s2], pack_name="Open OSS Pack")
    pack_obj = json.loads(pack_text)
    assert pack_obj["schema"] == SOURCE_PACK_SCHEMA
    assert pack_obj["count"] == 2
    assert pack_obj["sources"][0]["token"] == ""
    assert pack_obj["sha256"] == compute_source_pack_checksum(pack_obj["sources"])

    # Merge against existing list containing s1 (by ID) and an alias of s2 (by kind + trailing-slash endpoint)
    existing = (
        NetdiskSource(id="oss_gh", name="User Customized", kind="github_lanzou", endpoint="https://api.github.com/search/repositories"),
        NetdiskSource(id="alias_rss", name="Existing Alias", kind="rss_atom_web", endpoint="https://archive.org/services/collection-rss.php?collection=open_source_software"),
    )
    res_dup = import_source_pack(pack_text, existing=existing, require_checksum=True)
    assert res_dup.added == 0 and res_dup.skipped == 2
    assert res_dup.sources[0].name == "User Customized"

    # Fresh merge adds both deterministically
    res_fresh = import_source_pack(pack_text, existing=(), require_checksum=True)
    assert res_fresh.added == 2 and len(res_fresh.sources) == 2
    assert res_fresh.checksum == pack_obj["sha256"]

    # Tampering breaks SHA-256 verification
    tampered = json.loads(pack_text)
    tampered["sources"][0]["name"] = "Tampered Name"
    with pytest.raises(ValueError, match="SHA-256"):
        import_source_pack(json.dumps(tampered))

    # Max source cap enforced
    too_many = [
        {"id": f"src_{i}", "name": f"Src {i}", "kind": "custom_json", "endpoint": f"https://api{i}.example.org/search?q={{keyword}}"}
        for i in range(MAX_NETDISK_SOURCES + 1)
    ]
    with pytest.raises(ValueError, match="上限"):
        import_source_pack(json.dumps({"sources": too_many}), strict=True)


def test_curated_presets_include_compliant_open_mirror_templates():
    presets = curated_netdisk_source_presets()
    kinds = {p.kind for p in presets}
    assert {"github_lanzou", "custom_json", "rss_atom_web"} <= kinds
    for p in presets:
        assert p.kind in SOURCE_KINDS
        assert p.endpoint.startswith(("https://", "http://127.0.0.1"))


# ---------------------------------------------------------------------------
# 3. DOAB & arXiv Open Academic Book Providers
# ---------------------------------------------------------------------------
def test_doab_books_provider_search_detail_and_bounds():
    search_payload = [
        {
            "uuid": "doab-book-1",
            "name": "Open Cryptography Handbook",
            "handle": "20.500.12854/99001",
            "metadata": [
                {"key": "dc.contributor.author", "value": "Alice Researcher"},
                {"key": "dc.date.issued", "value": "2025-04-01"},
                {"key": "dc.language.iso", "value": "en"},
                {"key": "dc.identifier.isbn", "value": "9781234567890"},
                {"key": "dc.rights", "value": "CC BY 4.0"},
                {"key": "dc.description.abstract", "value": "Peer-reviewed monograph."},
            ],
            "bitstreams": [
                {"name": "thumb.jpg", "bundleName": "THUMBNAIL", "mimeType": "image/jpeg", "retrieveLink": "/rest/bitstreams/1/retrieve"},
                {"name": "cryptography.pdf", "bundleName": "ORIGINAL", "mimeType": "application/pdf", "sizeBytes": 2048000, "retrieveLink": "/rest/bitstreams/101/retrieve"},
                {"name": "cryptography.epub", "bundleName": "ORIGINAL", "mimeType": "application/epub+zip", "sizeBytes": 512000, "retrieveLink": "/rest/bitstreams/102/retrieve"},
            ],
        },
        {
            "uuid": "doab-book-2",
            "name": "Unsafe Bitstream Only",
            "metadata": [],
            "bitstreams": [
                {"name": "evil.pdf", "bundleName": "ORIGINAL", "mimeType": "application/pdf", "url": "http://127.0.0.1/evil.pdf"},
            ],
        },
    ]
    detail_payload = {
        "id": 777,
        "name": "Uncached Monograph",
        "handle": "20.500.12854/777",
        "metadata": [{"key": "dc.rights", "value": "CC0"}],
        "bitstreams": [
            {"name": "mono.pdf", "bundleName": "ORIGINAL", "mimeType": "application/pdf", "sizeBytes": 1000000, "retrieveLink": "/rest/bitstreams/777/retrieve"},
        ],
    }

    calls: list[str] = []

    def fake_fetch(url, **kwargs):
        calls.append(url)
        if "/rest/search" in url:
            return SimpleNamespace(url=url, status=200, body=json.dumps(search_payload).encode("utf-8"), content_type="application/json", body_truncated=False)
        if "/rest/items/777" in url:
            return SimpleNamespace(url=url, status=200, body=json.dumps(detail_payload).encode("utf-8"), content_type="application/json", body_truncated=False)
        raise AssertionError(f"Unexpected URL: {url}")

    provider = DoabBooksProvider(fetch=fake_fetch)
    assert calls == []

    page = provider.search("cryptography", limit=2)
    assert len(calls) == 1
    assert len(page.items) == 2
    first = page.items[0]
    assert first.provider_id == "doab_books"
    assert first.creators == ("Alice Researcher",)
    assert first.year == "2025" and first.isbn == "9781234567890"
    assert first.formats == ("PDF", "EPUB")
    assert page.items[1].formats == ()  # SSRF http://127.0.0.1 bitstream was rejected

    # Cached detail does not re-fetch
    opts = provider.detail(first)
    assert len(calls) == 1
    assert len(opts) == 2
    assert opts[0].format == "pdf" and opts[0].downloadable
    assert opts[0].url == "https://directory.doabooks.org/rest/bitstreams/101/retrieve"
    assert opts[1].format == "epub" and opts[1].downloadable

    # Verify admission compatibility
    spec = create_collection_spec(first, opts[0], "F:/downloads", selected=True)
    assert spec.options.media["collection"]["format"] == "pdf"

    # Uncached item triggers /rest/items/777 fetch
    uncached = CatalogItem("doab_books", "777", "ebooks", "Uncached Monograph")
    opts_uncached = provider.detail(uncached)
    assert len(calls) == 2
    assert opts_uncached[0].url == "https://directory.doabooks.org/rest/bitstreams/777/retrieve"

    # Cancellation & downgrade rejection
    with pytest.raises(MediaCancelled):
        provider.search("crypto", cancel=lambda: True)
    downgrade_provider = DoabBooksProvider(
        fetch=lambda u, **kw: SimpleNamespace(url="http://directory.doabooks.org/rest/search", status=200, body=b"[]", body_truncated=False)
    )
    with pytest.raises(ValueError, match="非预期来源"):
        downgrade_provider.search("crypto")


def test_arxiv_books_provider_search_detail_and_xml_safety():
    arxiv_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom"
          xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/"
          xmlns:arxiv="http://arxiv.org/schemas/atom">
      <title>ArXiv Query</title>
      <opensearch:totalResults>42</opensearch:totalResults>
      <opensearch:startIndex>0</opensearch:startIndex>
      <opensearch:itemsPerPage>1</opensearch:itemsPerPage>
      <entry>
        <id>http://arxiv.org/abs/2401.12345v1</id>
        <published>2024-01-22T18:00:00Z</published>
        <title>Structured   Preprint
          Survey</title>
        <summary>Open access survey paper.</summary>
        <author><name>Bob Scholar</name></author>
        <arxiv:doi>10.48550/arXiv.2401.12345</arxiv:doi>
        <link href="http://arxiv.org/abs/2401.12345v1" rel="alternate" type="text/html"/>
        <link title="pdf" href="http://arxiv.org/pdf/2401.12345v1" rel="related" type="application/pdf"/>
      </entry>
    </feed>"""

    calls: list[str] = []

    def fake_fetch(url, **kwargs):
        calls.append(url)
        return SimpleNamespace(url=url, status=200, body=arxiv_xml, content_type="application/atom+xml", body_truncated=False)

    provider = ArxivBooksProvider(fetch=fake_fetch)
    assert calls == []
    page = provider.search("survey", limit=1)
    assert len(calls) == 1
    assert "search_query=all%3Asurvey" in calls[0]
    assert page.next_cursor == "1"
    item = page.items[0]
    assert item.item_id == "2401.12345v1"
    assert item.title == "Structured Preprint Survey"
    assert item.creators == ("Bob Scholar",)
    assert item.year == "2024"
    assert item.source_url == "https://arxiv.org/abs/2401.12345v1"
    assert item.formats == ("PDF",)

    opts = provider.detail(item)
    assert len(calls) == 1  # cached from search
    assert opts[0].url == "https://arxiv.org/pdf/2401.12345v1"
    assert opts[0].downloadable is True

    # Fresh provider detail fetches id_list
    fresh_calls: list[str] = []
    fresh_provider = ArxivBooksProvider(
        fetch=lambda u, **kw: (fresh_calls.append(u), SimpleNamespace(url=u, status=200, body=arxiv_xml, body_truncated=False))[1]
    )
    fresh_opts = fresh_provider.detail(item)
    assert len(fresh_calls) == 1 and "id_list=2401.12345v1" in fresh_calls[0]
    assert fresh_opts[0].url == "https://arxiv.org/pdf/2401.12345v1"

    # Rejects DOCTYPE/ENTITY XML injection
    evil_xml = b'<?xml version="1.0"?><!DOCTYPE feed [<!ENTITY xxe "boom">]><feed xmlns="http://www.w3.org/2005/Atom"/>'
    evil_provider = ArxivBooksProvider(fetch=lambda u, **kw: SimpleNamespace(url=u, status=200, body=evil_xml, body_truncated=False))
    with pytest.raises(ValueError, match="DOCTYPE"):
        evil_provider.search("test")


# ---------------------------------------------------------------------------
# 4. Podcast RSS Provider & SSRF Guards
# ---------------------------------------------------------------------------
def test_podcast_rss_parser_enclosure_and_ssrf_bounds():
    for bad in ("http://127.0.0.1/pod.xml", "https://localhost/rss", "http://169.254.169.254/latest", "file:///etc/passwd", "https://u:p@pod.example/rss"):
        with pytest.raises(ValueError):
            validate_podcast_url(bad)

    rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
      <channel>
        <title>Open Science Podcast</title>
        <link>https://pod.example.org/</link>
        <copyright>CC BY 4.0</copyright>
        <itunes:image href="https://cdn.pod.example.org/cover.jpg"/>
        <item>
          <title>Ep 1: Quantum Basics</title>
          <guid>ep-1</guid>
          <pubDate>Mon, 20 Oct 2025 10:00:00 GMT</pubDate>
          <itunes:duration>1845</itunes:duration>
          <enclosure url="https://cdn.pod.example.org/ep1.mp3" type="audio/mpeg" length="15728640"/>
        </item>
        <item>
          <title>Ep 2: M4A Edition</title>
          <guid>ep-2</guid>
          <itunes:duration>45:10</itunes:duration>
          <enclosure url="https://cdn.pod.example.org/ep2.m4a" type="audio/mp4" length="22000000"/>
        </item>
        <item>
          <title>Ep 3: SSRF Attempt</title>
          <guid>ep-3</guid>
          <enclosure url="http://127.0.0.1:8080/internal.mp3" type="audio/mpeg" length="1024"/>
        </item>
      </channel>
    </rss>"""

    meta, opts = parse_podcast_rss(rss_xml, "https://pod.example.org/feed.xml", item_id="999")
    assert meta["title"] == "Open Science Podcast"
    assert meta["artwork_url"] == "https://cdn.pod.example.org/cover.jpg"
    assert len(opts) == 2  # SSRF episode skipped
    assert opts[0].format == "mp3" and opts[0].mime == "audio/mpeg" and opts[0].size_bytes == 15728640
    assert opts[0].downloadable and "30:45" in opts[0].note
    assert opts[1].format == "m4a" and opts[1].mime == "audio/mp4" and "45:10" in opts[1].note
    assert opts[0].recording_id != opts[1].recording_id

    # iTunes Search API -> RSS resolution + admission
    itunes_payload = {
        "resultCount": 2,
        "results": [
            {
                "collectionId": 1001,
                "collectionName": "Open Science Podcast",
                "artistName": "Science Org",
                "feedUrl": "https://pod.example.org/feed.xml",
                "collectionViewUrl": "https://podcasts.apple.com/podcast/id1001",
                "artworkUrl600": "https://cdn.pod.example.org/art.jpg",
                "primaryGenreName": "Science",
                "trackCount": 12,
                "releaseDate": "2025-10-20T00:00:00Z",
            },
            {
                "collectionId": 1002,
                "collectionName": "Malicious SSRF Feed",
                "feedUrl": "http://192.168.1.1/admin.xml",
            },
        ],
    }

    calls: list[str] = []

    def fake_fetch(url, **kwargs):
        calls.append(url)
        if "itunes.apple.com/search" in url:
            assert parse_qs(urlsplit(url).query)["media"] == ["podcast"]
            return SimpleNamespace(url=url, status=200, body=json.dumps(itunes_payload).encode("utf-8"), body_truncated=False)
        if url == "https://pod.example.org/feed.xml":
            return SimpleNamespace(url=url, status=200, body=rss_xml, body_truncated=False)
        raise AssertionError(f"Unexpected podcast URL: {url}")

    provider = PodcastRssProvider(fetch=fake_fetch)
    assert calls == []
    page = provider.search("science")
    assert len(page.items) == 1  # SSRF feed filtered out
    show = page.items[0]
    assert show.item_id == "1001" and show.creators == ("Science Org",)
    episodes = provider.detail(show)
    assert len(episodes) == 2
    spec = create_collection_spec(show, episodes[0], "F:/downloads", selected=True)
    assert spec.options.media["collection"]["format"] == "mp3"


# ---------------------------------------------------------------------------
# 5. OPDS 2.0 JSON Upgrade
# ---------------------------------------------------------------------------
def test_opds2_json_parsing_and_provider_backwards_compat():
    opds2_feed = json.dumps(
        {
            "metadata": {"title": "OPDS 2.0 Catalog"},
            "links": [
                {"rel": "self", "href": "/opds2.json", "type": "application/opds+json"},
                {"rel": "next", "href": "/opds2.json?page=2", "type": "application/opds+json"},
            ],
            "publications": [
                {
                    "metadata": {
                        "identifier": "urn:uuid:opds2-book-1",
                        "title": {"en": "Modern Distributed Systems"},
                        "author": [{"name": {"en": "Grace Hopper"}}],
                        "issued": "2026-01-15",
                        "language": "en",
                        "subtitle": "Open monograph edition",
                        "license": "CC BY 4.0",
                    },
                    "images": [{"href": "/covers/mds.jpg", "type": "image/jpeg"}],
                    "links": [
                        {
                            "rel": "http://opds-spec.org/acquisition/open-access",
                            "href": "/books/mds.epub",
                            "type": "application/epub+zip",
                            "properties": {"numberOfBytes": 1234567},
                        }
                    ],
                }
            ],
        }
    )
    page_url = "https://library.example.org/opds2.json"
    page = O.parse_opds2_json(opds2_feed, page_url, provider_id="opds2_test")
    assert len(page.items) == 1
    assert page.next_cursor == "https://library.example.org/opds2.json?page=2"
    item = page.items[0]
    assert item.title == "Modern Distributed Systems"
    assert item.creators == ("Grace Hopper",)
    assert item.year == "2026"
    assert item.description == "Open monograph edition"
    assert item.artwork_url == "https://library.example.org/covers/mds.jpg"

    opts = O.parse_opds_options(opds2_feed, page_url, provider_id="opds2_test", item_id=item.item_id)
    assert len(opts) == 1
    assert opts[0].format == "EPUB" and opts[0].size_bytes == 1234567 and opts[0].downloadable

    # OpdsProvider consumes OPDS 2.0 JSON directly
    provider = O.OpdsProvider(
        fetch=lambda u, **kw: SimpleNamespace(url=u, status=200, body=opds2_feed.encode("utf-8"), content_type="application/opds+json"),
        feed_url=page_url,
        provider_id="opds2_test",
    )
    sp = provider.search("")
    assert len(sp.items) == 1 and provider.detail(sp.items[0])[0].downloadable


# ---------------------------------------------------------------------------
# 6. SourceRegistry & Builtin Registration
# ---------------------------------------------------------------------------
def test_builtin_sources_and_registry_construct_new_providers_without_network():
    def forbidden(*_args, **_kwargs):
        pytest.fail("SourceRegistry construction must not access network")

    ebook_rows = {row["id"]: row for row in builtin_sources("ebooks")}
    assert {"doab_books", "arxiv_books"} <= set(ebook_rows)
    assert ebook_rows["doab_books"]["enabled"] and ebook_rows["doab_books"]["status"] == "ready"
    assert ebook_rows["arxiv_books"]["enabled"] and ebook_rows["arxiv_books"]["status"] == "ready"

    music_list = list(builtin_sources("music"))
    music_ids = [row["id"] for row in music_list]
    assert "podcast_rss" in music_ids
    # Preserve first 8 music slot ordering expected by existing UI/dialog checks
    assert "podcast_rss" not in music_ids[:8]

    eb_reg = SourceRegistry("ebooks", fetch=forbidden)
    eb_ids = {p.info.id: p for p in eb_reg.providers()}
    assert {"doab_books", "arxiv_books"} <= set(eb_ids)
    assert isinstance(eb_ids["doab_books"], DoabBooksProvider)
    assert isinstance(eb_ids["arxiv_books"], ArxivBooksProvider)
    assert eb_reg.diagnostics() == ()

    mu_reg = SourceRegistry("music", fetch=forbidden)
    mu_ids = {p.info.id: p for p in mu_reg.providers()}
    assert "podcast_rss" in mu_ids
    assert isinstance(mu_ids["podcast_rss"], PodcastRssProvider)
    assert mu_reg.diagnostics() == ()


# ---------------------------------------------------------------------------
# 6. Netdisk source health concurrency / damaged-file tolerance (v0.66 hardening)
# ---------------------------------------------------------------------------
def test_netdisk_health_concurrent_records_and_reads_are_consistent(tmp_path):
    health = NetdiskSourceHealth(tmp_path, fail_threshold=3, cooldown_seconds=60)
    errors: list[BaseException] = []
    stop = threading.Event()
    source_ids = [f"src_{i}" for i in range(6)]

    def _worker(sid: str) -> None:
        try:
            for i in range(20):
                health.record_ok(sid, latency_ms=100 + i, now=1000.0 + i)
                if i % 4 == 0:
                    health.record_error(sid, "HTTP 502", now=1000.0 + i)
        except BaseException as exc:  # noqa: BLE001 - the failure itself is the assertion
            errors.append(exc)

    def _reader() -> None:
        while not stop.is_set():
            try:
                assert isinstance(health.source_scores(), dict)
                health.summary_text("src_0", now=1000.0)
                health.circuit_status("src_1", now=1000.0)
                health.is_cooled_down("src_2", now=1000.0)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
                return

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()
    workers = [threading.Thread(target=_worker, args=(sid,)) for sid in source_ids]
    for w in workers:
        w.start()
    for w in workers:
        w.join(timeout=60)
    stop.set()
    reader.join(timeout=10)
    assert not errors, errors
    assert all(not w.is_alive() for w in workers)
    persisted = json.loads(health.path.read_text(encoding="utf-8"))
    for sid in source_ids:
        assert persisted[sid]["ok"] == 20
        assert persisted[sid]["fail"] == 5
        assert health.source_scores()[sid] >= 0


def test_netdisk_health_tolerates_corrupted_fields_and_save_failure(tmp_path, monkeypatch):
    health_path = tmp_path / "netdisk_source_health.json"
    health_path.write_text(
        json.dumps(
            {
                "s1": {"cool_until": "not-a-number", "ok": "x", "fail": None, "avg_ms": [1], "last_error": 123},
                "s2": "not-a-dict",
                "s3": {"ok": "7", "fail": -5, "cool_until": 1e60, "verified_hits": "nan", "expired_hits": 3},
                "s4": {"cool_until": float("nan")},
            }
        ),
        encoding="utf-8",
    )
    health = NetdiskSourceHealth(tmp_path)
    assert health.is_cooled_down("s1", now=2000.0) is False
    assert health.summary_text("s1", now=2000.0) == "未统计"
    assert health.circuit_status("s1", now=2000.0) == "healthy"
    scores = health.source_scores()
    assert "s2" not in scores and scores["s3"] == 2.0
    assert health.is_cooled_down("s3", now=2000.0) is True
    assert "熔断冷却中" in health.summary_text("s3", now=2000.0)
    assert health.circuit_status("s3", now=2000.0) == "open_circuit"
    assert health.summary_text("s4", now=2000.0) == "未统计"
    health.record_ok("s1", latency_ms=50, now=2000.0)
    assert "成功率 100%" in health.summary_text("s1", now=2000.0)

    def _boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(health_mod, "atomic_write_text", _boom)
    health.record_ok("s5", latency_ms=10, now=2000.0)  # must not raise at the caller
    assert health.save() is False
    monkeypatch.undo()
    assert health.save() is True
    assert health.source_scores()["s5"] == 2.0


# ---------------------------------------------------------------------------
# 7. Redirect SSRF guard (v0.66 hardening)
# ---------------------------------------------------------------------------
class _FakeHttpResponse:
    def __init__(self, status: int, headers: dict, body: bytes, url: str):
        self.status_code = status
        self.headers = headers
        self._body = body
        self.url = url
        self.encoding = "utf-8"

    def iter_content(self, chunk_size: int = 16384):
        if self._body:
            yield self._body

    def close(self) -> None:
        pass


class _FakeHttpSession:
    def __init__(self, routes: dict):
        self.routes = routes
        self.calls: list[tuple[str, str, bool]] = []
        self.trust_env = True

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, bool(kwargs.get("allow_redirects"))))
        status, headers, body = self.routes[url]
        return _FakeHttpResponse(status, headers, body, url)


def _install_fake_http(monkeypatch, routes: dict) -> list[_FakeHttpSession]:
    sessions: list[_FakeHttpSession] = []

    def _factory():
        sess = _FakeHttpSession(routes)
        sessions.append(sess)
        return sess

    monkeypatch.setattr(nd_adapters.requests, "Session", _factory)
    return sessions


def test_http_fetch_rejects_redirect_into_loopback_from_public_origin(monkeypatch):
    routes = {
        "https://public.example/start": (302, {"Location": "http://127.0.0.1:8080/admin"}, b""),
    }
    sessions = _install_fake_http(monkeypatch, routes)
    for allow_private in (False, True):
        with pytest.raises(ValueError, match="内网"):
            _http_fetch("https://public.example/start", allow_private=allow_private)
    assert all(call[1] == "https://public.example/start" for call in sessions[0].calls)
    assert all(call[2] is False for call in sessions[0].calls)


def test_http_fetch_follows_public_redirects_and_allows_private_self_hosted(monkeypatch):
    routes = {
        "https://public.example/a": (301, {"Location": "/b"}, b""),
        "https://public.example/b": (200, {"Content-Type": "text/html; charset=utf-8"}, b"<html>ok</html>"),
        "http://127.0.0.1:9000/api": (302, {"Location": "http://127.0.0.1:9001/search"}, b""),
        "http://127.0.0.1:9001/search": (200, {"Content-Type": "application/json"}, b'{"ok": 1}'),
    }
    sessions = _install_fake_http(monkeypatch, routes)
    status, text, final_url = _http_fetch("https://public.example/a")
    assert status == 200 and "ok" in text and final_url == "https://public.example/b"
    assert [call[2] for call in sessions[0].calls] == [False, False]
    # Self-hosted LAN/loopback sources keep working when allow_private=True...
    status, text, final_url = _http_fetch("http://127.0.0.1:9000/api", allow_private=True)
    assert status == 200 and final_url == "http://127.0.0.1:9001/search"
    # ...but are still refused when the caller did not opt in.
    with pytest.raises(ValueError, match="内网"):
        _http_fetch("http://127.0.0.1:9000/api")


def test_http_fetch_rejects_non_http_redirect_and_redirect_loops(monkeypatch):
    routes = {"https://public.example/x": (302, {"Location": "file:///etc/passwd"}, b"")}
    _install_fake_http(monkeypatch, routes)
    with pytest.raises(ValueError, match="HTTP"):
        _http_fetch("https://public.example/x")

    loop_routes: dict = {}
    for i in range(8):
        loop_routes[f"https://public.example/r{i}"] = (302, {"Location": f"/r{i + 1}"}, b"")
    _install_fake_http(monkeypatch, loop_routes)
    with pytest.raises(ValueError, match="重定向"):
        _http_fetch("https://public.example/r0")
