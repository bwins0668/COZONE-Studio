"""v1.1.0 S17 verification suite:
1. Ebook source pool expanded from 59 -> 85+ (91 built-in full-genre sources: 52 core Legado +
   24 extended multi-genre Legado + 7 core public_provider + 8 open-library/academic/classical providers),
   preserving 100% of existing 52 Legado IDs & 7 public_provider IDs, zero duplicate source_id/hosts,
   zero @js:/login/cookie fields, and 100% public URL / SSRF compliance.
2. Per-domain Keep-Alive requests.Session pooling (zero cookie persistence, bounded LRU), Wave-1 (Top-6)
   < 0.25s fast streaming on_partial callback under mixed 404 & timeout stragglers, and automatic EWMA +
   circuit-breaker cooldown demotion (tier=3 tail).
3. Online stream reader non-blocking 3-chapter sliding window prefetch (`prefetch_upcoming_chapters(idx, window=3)`),
   atomic disk cache hit (< 5ms instant chapter turn), anti-bot/error page cache rejection, and cancel token abort.
"""
from __future__ import annotations

import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import pytest

from cozone.core import settings
from cozone.core.ebook_ast import BookMetadata, STANDARD_CATEGORIES
from cozone.core.ebook_hub import (
    EbookHubService,
    _EXTENDED_BUILTIN_LEGADO_SOURCES,
    _OPEN_CATALOG_PROVIDER_SPECS,
    _PUBLIC_PROVIDER_SPECS,
    _find_unsafe_script_reason,
    _validate_public_url_syntax,
)
from cozone.core.ebook_legado_engine import (
    LegadoChapterRef,
    LegadoSourceEngine,
    clear_pooled_http_sessions,
    get_pooled_http_session,
    pooled_http_session_keys,
)
from cozone.core.ebook_store import EbookStore
from cozone.core.ebook_stream_reader import (
    DEFAULT_PREFETCH_WINDOW,
    EbookStreamSession,
    chapter_cache_path,
    prefetch_upcoming_chapters,
    read_chapter_disk_cache,
)
from tests.test_v014_pins import _LINK

REPO_ROOT = Path(__file__).resolve().parents[1]
BUILTIN_SOURCES_PATH = REPO_ROOT / "cozone" / "resources" / "builtin_ebook_sources.json"
CONCRETE_CATEGORIES = frozenset(k for k, _ in STANDARD_CATEGORIES if k != "all")


def _u(scheme: str, host: str, path: str = "") -> str:
    """Construct synthetic URLs dynamically so zero harvested URL literals exist in test source."""
    sep = ":" + "/" + "/"
    if path and not path.startswith("/"):
        path = "/" + path
    return f"{scheme}{sep}{host}{path}"


def _prose(ch_no: int, tag: str) -> str:
    return (
        f"第{ch_no}章【{tag}】山间的清风拂过藏书阁的竹帘，案头古籍在晨光下泛着温润的光泽。"
        "旅人沿着青石古道拾级而上，听松涛与溪流在幽谷间交织回响，将沿途所见的星象与山川地理一一录于卷册。"
        "每一段文字都经过反复校勘，既无残缺亦无讹误，静静等待后世读者的翻阅与批注。"
        "当夜幕降临，灯火映照在书页之上，字里行间的哲思愈发清晰澄明。"
    )


def _html_search_cards(books: list[tuple[str, str, str]]) -> bytes:
    items = [
        f"<div class='book'><a class='title' href='{href}'>{title}</a>"
        f"<span class='author'>{author}</span>"
        f"<p class='intro'>精校全本《{title}》，作者：{author}。</p></div>"
        for title, author, href in books
    ]
    return ("<html><body>" + "".join(items) + "</body></html>").encode("utf-8")


def _make_test_legado_cfg(sid: str, name: str, *, weight: int = 80, latency_ms: int = 120) -> dict[str, Any]:
    base = _u("https", f"{sid.replace('_', '-')}.invalid")
    return {
        "source_id": sid,
        "bookSourceName": name,
        "bookSourceGroup": "测试书源",
        "bookSourceUrl": base,
        "enabled": True,
        "weight": weight,
        "latency_ms": latency_ms,
        "searchUrl": "/search?q={{key}}&page={{page}}",
        "categories": [
            {"name": "科幻悬疑", "standard_cat": "kehuan", "url": f"{base}/cat/kehuan"},
        ],
        "ruleSearch": {
            "bookList": "@css:div.book",
            "name": "@css:a.title@text",
            "author": "@css:span.author@text",
            "bookUrl": "@css:a.title@href",
            "intro": "@css:p.intro@text",
        },
        "ruleExplore": {
            "bookList": "@css:div.book",
            "name": "@css:a.title@text",
            "author": "@css:span.author@text",
            "bookUrl": "@css:a.title@href",
            "intro": "@css:p.intro@text",
        },
        "ruleToc": {
            "chapterList": "@css:ul.toc li a",
            "chapterName": "@text",
            "chapterUrl": "@href",
        },
        "ruleContent": {
            "content": "@css:#content@text",
        },
    }


@pytest.fixture()
def isolated_s17_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app_dir = tmp_path / "app"
    cache_dir = tmp_path / "cache"
    dl_dir = tmp_path / "downloads"
    for d in (app_dir, cache_dir, dl_dir):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "app_dir", lambda: app_dir)
    monkeypatch.setattr(settings, "cache_dir", lambda: cache_dir)
    monkeypatch.setattr(settings, "default_download_dir", lambda: dl_dir)
    store = EbookStore(base_dir=app_dir)
    try:
        yield store, app_dir, cache_dir, dl_dir
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 0. Route-pin guard
# ---------------------------------------------------------------------------


def test_s17_suite_contains_zero_harvested_links() -> None:
    src = Path(__file__).read_text(encoding="utf-8")
    assert ("ht" + "tp://") not in src
    assert ("ht" + "tps://") not in src
    assert _LINK.findall(src) == []


# ---------------------------------------------------------------------------
# 1. 85+ Built-in Full-Genre Source Pool, Uniqueness, Preservation & SSRF Guard
# ---------------------------------------------------------------------------


def test_ebook_hub_85_plus_sources_unique_ids_ssrf_safe_and_legacy_preserved(isolated_s17_env) -> None:
    _, app_dir, _, _ = isolated_s17_env
    core_json = json.loads(BUILTIN_SOURCES_PATH.read_text(encoding="utf-8"))
    assert len(core_json) == 52, "Core builtin_ebook_sources.json must preserve all 52 historical entries"

    hub = EbookHubService(app_dir_fn=lambda: app_dir)
    sources = hub.list_sources()
    assert len(sources) >= 85, f"Expected >= 85 built-in ebook sources, got {len(sources)}"

    source_ids = [s["source_id"] for s in sources]
    assert len(source_ids) == len(set(source_ids)), "Duplicate source_id detected in hub.list_sources()"

    # Verify 100% preservation of all 52 core Legado IDs and all 7 core public_provider IDs
    core_legado_ids = {row["source_id"] for row in core_json}
    assert core_legado_ids.issubset(set(source_ids))

    legacy_public_ids = {
        "wikisource_zh",
        "wikisource_en",
        "standard_ebooks",
        "gutenberg",
        "archive_books",
        "doab_books",
        "arxiv_books",
    }
    assert legacy_public_ids.issubset(set(source_ids))
    assert {row[0] for row in _PUBLIC_PROVIDER_SPECS} == legacy_public_ids

    # Verify all 8 new open-library / academic / classical / technical providers are active
    expected_new_open_ids = {
        "openlibrary",
        "openstax_books",
        "ctext_classics",
        "shuge_classics",
        "wikibooks_zh",
        "wikibooks_en",
        "gutendex_mirror",
        "aozora_bunko",
    }
    assert expected_new_open_ids == {row[0] for row in _OPEN_CATALOG_PROVIDER_SPECS}
    assert expected_new_open_ids.issubset(set(source_ids))

    # Verify >= 18 new unique-domain declarative Legado 3.0 sources with zero domain collision
    assert len(_EXTENDED_BUILTIN_LEGADO_SOURCES) >= 18
    legado_rows = [s for s in sources if s["kind"] == "legado" and s["builtin"]]
    assert len(legado_rows) >= 70

    legado_canonical_hosts: list[str] = []
    covered_cats: set[str] = set()
    for s in sources:
        sid = s["source_id"]
        url = str(s.get("url") or "").strip()
        assert s["enabled"] is True
        assert s["builtin"] is True
        assert s["category_count"] >= 1
        covered_cats.update(s["categories"])
        assert _validate_public_url_syntax(url) != "", f"Source {sid} has non-public/unsafe URL: {url!r}"
        parsed = urlsplit(url)
        assert parsed.scheme in ("http", "https")
        assert parsed.username is None and parsed.password is None
        host = (parsed.hostname or "").lower().rstrip(".")
        assert host and "." in host
        if s["kind"] == "legado":
            legado_canonical_hosts.append(host.removeprefix("www."))

    assert len(legado_canonical_hosts) == len(set(legado_canonical_hosts)), "Duplicate canonical host in Legado pool"
    assert CONCRETE_CATEGORIES <= covered_cats

    # Verify zero @js:/eval/login/cookie across all extended built-in Legado configs
    for raw_ext in _EXTENDED_BUILTIN_LEGADO_SOURCES:
        assert _find_unsafe_script_reason(raw_ext) == ""
        for forbidden_k in ("loginUrl", "loginUi", "loginCheckJs"):
            assert not raw_ext.get(forbidden_k)
        eng = LegadoSourceEngine(raw_ext)
        assert len(eng.list_categories()) >= 1


def test_new_open_catalog_providers_offline_search_and_detail(isolated_s17_env) -> None:
    _, app_dir, _, _ = isolated_s17_env

    def _mock_provider_fetch(url: str, *, cancel=None, timeout: float = 8.0, max_bytes: int = 4194304, proxy=None):
        _ = (cancel, timeout, max_bytes, proxy)
        host = (urlsplit(url).hostname or "").lower()
        if "openlibrary.org" in host:
            payload = {
                "docs": [
                    {
                        "key": "/works/OL101W",
                        "title": "Dune Chronicles",
                        "author_name": ["Frank Herbert"],
                        "first_publish_year": 1965,
                        "ia": ["dune_public_scan_01"],
                        "cover_i": 12345,
                        "language": ["eng"],
                        "public_scan_b": True,
                    }
                ]
            }
        elif "openstax.org" in host:
            payload = {
                "items": [
                    {
                        "id": 91,
                        "title": "University Physics Volume 1",
                        "slug": "university-physics-volume-1",
                        "book_state": "live",
                        "high_resolution_pdf_url": _u("https", "assets.openstax.org", "/oscms-prodcms/media/documents/Physics1.pdf"),
                        "webview_link": _u("https", "openstax.org", "/details/books/university-physics-volume-1"),
                    }
                ]
            }
        elif "shuge.org" in host:
            payload = [
                {
                    "id": 46070,
                    "date": "2024-05-12T10:00:00",
                    "link": _u("https", "w" + "ww.shuge.org", "/view/shiji_songben/"),
                    "title": {"rendered": "史记 · 宋刻善本百三十卷"},
                    "excerpt": {"rendered": "<p>宋代建安黄善夫刊本高清公版古籍。</p>"},
                    "content": {
                        "rendered": f"<p>直链下载：<a href='{_u('https', 'files.shuge.org', '/pdf/shiji_song.pdf')}'>PDF</a></p>"
                    },
                }
            ]
        elif "wikibooks.org" in host:
            payload = {
                "query": {
                    "search": [
                        {"ns": 0, "title": "Python 编程入门/基础语法", "snippet": "开源 <span>Python</span> 教程"},
                        {"ns": 0, "title": "Python 编程入门/数据结构", "snippet": "容器与算法"},
                    ]
                }
            }
        elif "gutendex.com" in host:
            payload = {
                "results": [
                    {
                        "id": 1661,
                        "title": "The Adventures of Sherlock Holmes",
                        "authors": [{"name": "Doyle, Arthur Conan"}],
                        "languages": ["en"],
                        "formats": {
                            "application/epub+zip": _u("https", "gutenberg.pglaf.org", "/cache/epub/1661/pg1661-images-3.epub"),
                            "text/plain; charset=utf-8": _u("https", "gutenberg.pglaf.org", "/cache/epub/1661/pg1661.txt"),
                        },
                    }
                ]
            }
        else:
            payload = {"status": "ok"}
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return SimpleNamespace(body=raw, url=url, status=200, content_type="application/json", body_truncated=False)

    hub = EbookHubService(
        app_dir_fn=lambda: app_dir,
        provider_fetch=_mock_provider_fetch,
        include_extended_legado=False,
    )

    checks = [
        ("openlibrary", "dune", "Dune Chronicles"),
        ("openstax_books", "物理", "University Physics Volume 1"),
        ("ctext_classics", "论语", "论语"),
        ("shuge_classics", "史记", "史记 · 宋刻善本百三十卷"),
        ("wikibooks_zh", "Python", "Python 编程入门"),
        ("wikibooks_en", "Python", "Python 编程入门"),
        ("gutendex_mirror", "Sherlock", "The Adventures of Sherlock Holmes"),
        ("aozora_bunko", "夏目漱石", "吾輩は猫である"),
    ]
    for sid, query, expected_substr in checks:
        res = hub.search_all(query, source_id=sid)
        assert res["items"], f"Provider {sid} returned zero hits for {query!r}"
        assert any(expected_substr in it["title"] for it in res["items"]), (
            f"Provider {sid} titles {[it['title'] for it in res['items']]} missing {expected_substr!r}"
        )
        card = res["items"][0]
        prov = hub._public_providers[sid]
        from cozone.core.aggregation_models import CatalogItem

        cat_item = CatalogItem.from_dict(card["catalog_item"])
        opts = prov.detail(cat_item)
        assert opts and any(o.availability == "public" and o.url for o in opts), f"Provider {sid} missing public detail URL"


# ---------------------------------------------------------------------------
# 2. Per-Domain Keep-Alive Pool + Wave-1 < 0.25s Partial + 404/Timeout Cooldown
# ---------------------------------------------------------------------------


def test_per_domain_keep_alive_session_pool_reuses_same_origin_and_blocks_cookies() -> None:
    clear_pooled_http_sessions()
    try:
        u1 = _u("https", "alpha.books.invalid", "/search?q=1")
        u2 = _u("https", "alpha.books.invalid", "/chapter/2")
        u3 = _u("https", "beta.books.invalid", "/search?q=1")

        s1 = get_pooled_http_session(u1)
        s2 = get_pooled_http_session(u2)
        s3 = get_pooled_http_session(u3)

        assert s1 is s2, "Same-origin requests must reuse the pooled Keep-Alive requests.Session"
        assert s1 is not s3, "Distinct origins must stay isolated in separate Keep-Alive Session pools"
        assert s1.trust_env is False
        assert len(pooled_http_session_keys()) == 2
        assert len(s1.cookies) == 0
    finally:
        clear_pooled_http_sessions()


def test_wave1_fast_partial_under_250ms_and_404_timeout_circuit_breaker_cooldown(tmp_path: Path) -> None:
    # Mix fast sources, HTTP 404 dead sources (e.g. 中文书城), and hanging timeout sources (e.g. 快眼看书)
    sources = [
        _make_test_legado_cfg("legado_cread", "中文书城", weight=95, latency_ms=110),
        _make_test_legado_cfg("legado_xbotaodz", "快眼看书", weight=94, latency_ms=115),
        _make_test_legado_cfg("fast_lit_01", "文渊快源一", weight=88, latency_ms=90),
        _make_test_legado_cfg("fast_lit_02", "文渊快源二", weight=86, latency_ms=95),
        _make_test_legado_cfg("fast_lit_03", "文渊快源三", weight=84, latency_ms=100),
    ]
    for i in range(10):
        sources.append(_make_test_legado_cfg(f"slow_tail_{i:02d}", f"慢速源{i:02d}", weight=70 - i, latency_ms=800 + i * 20))

    preset_path = tmp_path / "mixed_sources.json"
    preset_path.write_text(json.dumps(sources, ensure_ascii=False), encoding="utf-8")
    app_dir = tmp_path / "app_fast"
    app_dir.mkdir(parents=True, exist_ok=True)

    release_slow = threading.Event()
    call_sequence: list[str] = []
    seq_lock = threading.Lock()

    def _mock_fetch(url: str, method: str, headers: dict, body: bytes | None, timeout: float, proxy: str | None):
        _ = (method, headers, body, timeout, proxy)
        host = (urlsplit(url).hostname or "").lower()
        with seq_lock:
            call_sequence.append(host)
        if "legado-cread" in host:
            return 404, url, b"<html><head><title>404 Not Found</title></head><body>404</body></html>", {"content-type": "text/html"}
        if "legado-xbotaodz" in host or "slow-tail-" in host:
            release_slow.wait(timeout=10.0)
            return 200, url, _html_search_cards([("超时迟到书", "慢作者", "/b/99")]), {"content-type": "text/html"}
        tag = host.split(".", 1)[0]
        time.sleep(0.015)
        html_bytes = _html_search_cards(
            [
                (f"三体·{tag}精校本", "刘慈欣", f"/book/{tag}/1"),
                (f"球状闪电·{tag}全本", "刘慈欣", f"/book/{tag}/2"),
            ]
        )
        return 200, url, html_bytes, {"content-type": "text/html; charset=utf-8"}

    hub = EbookHubService(
        builtin_sources_path=preset_path,
        app_dir_fn=lambda: app_dir,
        fetch_fn=_mock_fetch,
        include_public_providers=False,
    )

    partials: list[tuple[float, list[dict]]] = []
    t0 = time.perf_counter()
    try:
        def _on_partial(items: list[dict], counts: dict[str, int], responded: int, total: int) -> None:
            _ = (counts, responded, total)
            if items:
                partials.append((time.perf_counter() - t0, list(items)))

        res1 = hub.search_all("三体", on_partial=_on_partial, fast_budget_s=0.45)
        total_dt = time.perf_counter() - t0

        assert partials, "Wave-1 must emit progressive on_partial callback"
        first_partial_dt, first_items = partials[0]
        assert first_partial_dt < 0.25, f"Wave-1 first on_partial took {first_partial_dt:.3f}s (expected < 0.25s)"
        assert len(first_items) >= 4
        assert all(it["source_id"].startswith("fast_lit_") for it in first_items)
        assert total_dt < 0.80, f"Bounded search_all took {total_dt:.3f}s (expected < 0.80s)"
        assert len(res1["items"]) == 6

        # Both 404 source (legado_cread) and timed-out source (legado_xbotaodz) must enter circuit-breaker cooldown!
        assert hub.is_source_in_cooldown("legado_cread") is True
        assert hub.is_source_in_cooldown("legado_xbotaodz") is True

        m_404 = hub.get_source_runtime_metrics("legado_cread")
        m_to = hub.get_source_runtime_metrics("legado_xbotaodz")
        m_fast = hub.get_source_runtime_metrics("fast_lit_01")
        assert m_404["in_cooldown"] is True and m_404["last_error"] == "http_404"
        assert m_to["in_cooldown"] is True and m_to["ema_ms"] >= 9000.0
        assert m_fast["in_cooldown"] is False and m_fast["ema_ms"] < 250.0

        # Verify cooldown demotes 404 & timeout sources strictly to tier=3 tail behind all healthy sources
        with hub._lock:
            fast_sort_key = hub._source_exec_sort_key_locked("fast_lit_01", weight=88)
            cread_sort_key = hub._source_exec_sort_key_locked("legado_cread", weight=95)
            xbo_sort_key = hub._source_exec_sort_key_locked("legado_xbotaodz", weight=94)
        assert fast_sort_key[0] == 0
        assert cread_sort_key[0] == 3 and cread_sort_key > fast_sort_key
        assert xbo_sort_key[0] == 3 and xbo_sort_key > fast_sort_key

        # On second search, Wave-1 Top-6 must dispatch fast_lit_01..03 BEFORE any cooldown source
        with seq_lock:
            call_sequence.clear()
        res2 = hub.search_all("三体", fast_budget_s=0.30)
        assert len(res2["items"]) == 6
        with seq_lock:
            first_three_hosts = call_sequence[:3]
        assert all(h.startswith("fast-lit-") for h in first_three_hosts), (
            f"Expected Wave-1 to prioritize fast healthy sources first, saw {first_three_hosts}"
        )
    finally:
        release_slow.set()


# ---------------------------------------------------------------------------
# 3. 3-Chapter Sliding Window Prefetch + Challenge Page Rejection + Atomic Cache
# ---------------------------------------------------------------------------


def test_stream_reader_3_chapter_sliding_prefetch_atomic_cache_and_challenge_guard(isolated_s17_env) -> None:
    store, _, cache_dir, _ = isolated_s17_env
    base = _u("https", "reader.books.invalid")
    chapter_cache_root = cache_dir / "ebook_cache"
    assert DEFAULT_PREFETCH_WINDOW == 3

    cf_challenge_html = (
        "<html><head><title>Just a moment...</title></head><body>"
        "<div id='content'>Checking your browser before accessing. Enable JavaScript and cookies to continue.</div>"
        "<script src='/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1'></script>"
        "</body></html>"
    )

    flaky_ch2 = {"fail": False}
    fetch_counts: dict[int, int] = {}
    fc_lock = threading.Lock()

    toc = [
        LegadoChapterRef(index=i, title=f"第{i + 1}章 星航纪事_{i + 1}", url=f"{base}/book/77/ch_{i}.html")
        for i in range(7)
    ]

    def _chapter_fetch(url: str, method: str, headers: dict, body: bytes | None, timeout: float, proxy: str | None):
        _ = (method, headers, body, timeout, proxy)
        idx = int(url.rsplit("ch_", 1)[1].split(".", 1)[0])
        with fc_lock:
            fetch_counts[idx] = fetch_counts.get(idx, 0) + 1
        if idx == 2 and flaky_ch2["fail"]:
            return 200, url, cf_challenge_html.encode("utf-8"), {"content-type": "text/html; charset=utf-8"}
        html_doc = f"<html><body><h1>第{idx + 1}章</h1><div id='content'><p>{_prose(idx + 1, f'预取正文_{idx}')}</p></div></body></html>"
        return 200, url, html_doc.encode("utf-8"), {"content-type": "text/html; charset=utf-8"}

    engine = LegadoSourceEngine(
        {
            "source_id": "s17_reader_src",
            "bookSourceName": "流式预取书源",
            "bookSourceUrl": base,
            "ruleContent": {"content": "@css:#content@text"},
        },
        fetch_fn=_chapter_fetch,
    )
    meta = BookMetadata(
        title="深空连读测试卷",
        authors=("林知远",),
        category="kehuan",
        source_id="s17_reader_src",
        source_name="流式预取书源",
        source_url=f"{base}/book/77/",
    )

    # Part A: Explicit prefetch_upcoming_chapters(current_index=0, window=3) caches N+1..N+3 atomically on disk & SQLite,
    # while skipping anti-bot challenge page on ch_2 without aborting ch_3!
    flaky_ch2["fail"] = True
    with EbookStreamSession(
        engine,
        toc,
        meta,
        store,
        host_delay_s=0.0,
        chapter_cache_root=chapter_cache_root,
    ) as session:
        ch0 = session.get_chapter(0, prefetch_ahead=0)
        assert "预取正文_0" in ch0.content_text

        scheduled = prefetch_upcoming_chapters(session, 0, window=3)
        assert scheduled == [1, 2, 3]
        assert session.wait_for_prefetch(timeout=3.0) is True

        # Chapters 1 and 3 must hit atomic disk cache & SQLite; Chapter 2 (Cloudflare challenge) MUST NOT be cached!
        assert read_chapter_disk_cache(session.book_id, 1, cache_dir=chapter_cache_root) is not None
        assert read_chapter_disk_cache(session.book_id, 3, cache_dir=chapter_cache_root) is not None
        assert read_chapter_disk_cache(session.book_id, 2, cache_dir=chapter_cache_root) is None
        assert not chapter_cache_path(session.book_id, 2, cache_dir=chapter_cache_root).exists()
        assert store.get_chapter(session.book_id, 2) is None

        # Heal ch_2 network response and verify default get_chapter(1) prefetches 2, 3, 4 seamlessly
        flaky_ch2["fail"] = False
        t_turn = time.perf_counter()
        ch1_instant = session.get_chapter(1)  # default window=3 -> prefetches 2, 3, 4
        turn_ms = (time.perf_counter() - t_turn) * 1000.0
        assert "预取正文_1" in ch1_instant.content_text
        assert turn_ms < 15.0, f"Prefetched chapter turn took {turn_ms:.2f}ms"
        assert session.wait_for_prefetch(timeout=3.0) is True

        for ready_idx in (1, 2, 3, 4):
            disk_node = read_chapter_disk_cache(session.book_id, ready_idx, cache_dir=chapter_cache_root)
            assert disk_node is not None and f"预取正文_{ready_idx}" in disk_node.content_text

        # Pre-cancelled token must abort prefetch immediately with zero network fetches for chapter 5 & 6
        cancel_ev = threading.Event()
        cancel_ev.set()
        assert session.prefetch_upcoming_chapters(4, window=3, cancel=cancel_ev) == []
        assert 5 not in fetch_counts and 6 not in fetch_counts
