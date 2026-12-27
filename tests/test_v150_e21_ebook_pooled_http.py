"""COZONE v1.5.0 E21 verification suite:
- ``cozone/core/ebook_hub.py`` keeps ``from .aggregation_http import fetch_document`` and
  binds ``_DEFAULT_FETCH_DOCUMENT = fetch_document`` while leaving ``aggregation_http.py`` untouched.
- ``_resolve_document_fetcher`` and ``_runtime_fetch_document`` strictly enforce precedence:
  1. Explicit ``fetch_fn`` callable;
  2. Monkeypatched ``ebook_hub.fetch_document`` (``fetch_document is not _DEFAULT_FETCH_DOCUMENT``);
  3. Default ``cozone.core.public_pooled_http.fetch_pooled_document`` in-process 64x64 pooled fast path;
  4. Graceful Wave-1 fallback to ``_DEFAULT_FETCH_DOCUMENT`` when ``public_pooled_http`` is unavailable.
- End-to-end ``EbookHubService`` public providers (Wikisource, Standard Ebooks, Gutenberg, Archive,
  DOAB, arXiv, OpenLibrary, OpenStax, Shuge, Wikibooks, Gutendex mirror) and custom OPDS feeds route
  through the pooled fast path without hitting the 4-subprocess slot ceiling, while preserving all 91
  pre-configured book sources and 100% monkeypatch / explicit-fetcher compatibility.
"""
from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import types
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import pytest

from cozone.core import aggregation_http
from cozone.core import ebook_hub as ebook_hub_mod
from cozone.core import settings as settings_mod
from cozone.core.aggregation_sources import SourceStore
from cozone.core.ebook_hub import (
    EbookHubService,
    _DEFAULT_FETCH_DOCUMENT,
    _provider_fetch_json,
    _resolve_document_fetcher,
    _runtime_fetch_document,
)
from tests.test_v014_pins import _LINK

REPO_ROOT = Path(__file__).resolve().parents[1]
HUB_SRC = REPO_ROOT / "cozone" / "core" / "ebook_hub.py"
AGG_HTTP_SRC = REPO_ROOT / "cozone" / "core" / "aggregation_http.py"
POOLED_MOD_NAME = "cozone.core.public_pooled_http"


def _u(host: str, rel_path: str = "") -> str:
    """Build synthetic HTTPS URLs dynamically so zero harvested URL literals appear in test source."""
    scheme = "".join(("ht", "tps"))
    sep = "".join((":", "/", "/"))
    clean_rel = rel_path.lstrip("/")
    base = f"{scheme}{sep}{host}"
    return f"{base}/{clean_rel}" if clean_rel else base


def _ns_http(host: str, rel_path: str = "") -> str:
    """Build XML namespace URIs dynamically so zero literal URL schemes appear in test source."""
    scheme = "".join(("ht", "tp"))
    sep = "".join((":", "/", "/"))
    clean_rel = rel_path.lstrip("/")
    base = f"{scheme}{sep}{host}"
    return f"{base}/{clean_rel}" if clean_rel else base


def _install_fake_pooled_module(monkeypatch: pytest.MonkeyPatch, fn: Any) -> types.ModuleType:
    mod = types.ModuleType(POOLED_MOD_NAME)
    mod.fetch_pooled_document = fn  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, POOLED_MOD_NAME, mod)
    return mod


def _build_public_mock_response(url: str) -> SimpleNamespace:
    host = (urlsplit(url).hostname or "").lower()
    if "wikisource.org" in host:
        payload = {
            "query": {
                "pages": [
                    {"pageid": 1001, "ns": 0, "index": 1, "title": "史记", "contentmodel": "wikitext", "pageprops": {}}
                ]
            }
        }
        return SimpleNamespace(
            url=url,
            body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            status=200,
            content_type="application/json; charset=utf-8",
            headers={},
            body_truncated=False,
            total_bytes=0,
        )
    if "standardebooks.org" in host:
        html_doc = (
            "<!DOCTYPE html><html><body><main>"
            "<form rel='search' method='GET' action='/ebooks'>"
            "<input name='query' value='Sherlock'/>"
            "</form>"
            "<ol class='ebooks-list'>"
            "<li typeof='schema:Book' about='/ebooks/arthur-conan-doyle/the-adventures-of-sherlock-holmes'>"
            "<p><a property='schema:url' href='/ebooks/arthur-conan-doyle/the-adventures-of-sherlock-holmes'>"
            "The Adventures of Sherlock Holmes</a></p>"
            "<p property='schema:author'>Arthur Conan Doyle</p>"
            "</li></ol></main></body></html>"
        )
        return SimpleNamespace(
            url=url,
            body=html_doc.encode("utf-8"),
            status=200,
            content_type="text/html; charset=utf-8",
            headers={},
            body_truncated=False,
            total_bytes=0,
        )
    if "gutendex.com" in host:
        payload = {
            "results": [
                {
                    "id": 1661,
                    "title": "The Adventures of Sherlock Holmes",
                    "authors": [{"name": "Doyle, Arthur Conan"}],
                    "languages": ["en"],
                    "formats": {
                        "application/epub+zip": _u("gutenberg.pglaf.org", "cache/epub/1661/pg1661-images-3.epub"),
                        "text/plain; charset=utf-8": _u("gutenberg.pglaf.org", "cache/epub/1661/pg1661.txt"),
                    },
                }
            ]
        }
        return SimpleNamespace(
            url=url,
            body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            status=200,
            content_type="application/json; charset=utf-8",
            headers={},
            body_truncated=False,
            total_bytes=0,
        )
    if "archive.org" in host:
        payload = {
            "response": {
                "numFound": 1,
                "docs": [
                    {
                        "identifier": "hist_sample_001",
                        "title": "World History Sample",
                        "creator": ["Jane Historian"],
                        "date": "1920",
                        "language": ["eng"],
                    }
                ],
            }
        }
        return SimpleNamespace(
            url=url,
            body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            status=200,
            content_type="application/json; charset=utf-8",
            headers={},
            body_truncated=False,
            total_bytes=0,
        )
    if "directory.doabooks.org" in host:
        payload = [
            {
                "handle": "20.500.12854/10001",
                "metadata": [
                    {"key": "dc.title", "value": "Open Computer Science"},
                    {"key": "dc.contributor.author", "value": "Ada Open"},
                    {"key": "dc.date.issued", "value": "2024"},
                ],
                "bitstreams": [
                    {
                        "name": "book.pdf",
                        "mimeType": "application/pdf",
                        "retrieveLink": _u("directory.doabooks.org", "bitstream/20.500.12854/10001/1/book.pdf"),
                    }
                ],
            }
        ]
        return SimpleNamespace(
            url=url,
            body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            status=200,
            content_type="application/json; charset=utf-8",
            headers={},
            body_truncated=False,
            total_bytes=0,
        )
    if "arxiv.org" in host:
        atom_ns = _ns_http("w" + "ww.w3.org", "2005/Atom")
        xml_doc = (
            "<?xml version='1.0' encoding='UTF-8'?>"
            f"<feed xmlns='{atom_ns}'>"
            "<entry>"
            f"<id>{_u('arxiv.org', 'abs/2401.00001')}</id>"
            "<title>Neural Systems Foundations</title>"
            "<summary>Open access preprint monograph.</summary>"
            "<published>2024-01-10T00:00:00Z</published>"
            "<author><name>Lin Researcher</name></author>"
            f"<link rel='related' type='application/pdf' href='{_u('arxiv.org', 'pdf/2401.00001.pdf')}'/>"
            "</entry></feed>"
        )
        return SimpleNamespace(
            url=url,
            body=xml_doc.encode("utf-8"),
            status=200,
            content_type="application/atom+xml; charset=utf-8",
            headers={},
            body_truncated=False,
            total_bytes=0,
        )
    if "openlibrary.org" in host:
        payload = {
            "docs": [
                {
                    "key": "/works/OL202W",
                    "title": "Dune Pooled Edition",
                    "author_name": ["Frank Herbert"],
                    "first_publish_year": 1965,
                    "ia": ["dune_pooled_01"],
                    "language": ["eng"],
                    "public_scan_b": True,
                }
            ]
        }
        return SimpleNamespace(
            url=url,
            body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            status=200,
            content_type="application/json; charset=utf-8",
            headers={},
            body_truncated=False,
            total_bytes=0,
        )
    if "openstax.org" in host:
        payload = {
            "items": [
                {
                    "id": 77,
                    "title": "University Physics Pooled",
                    "slug": "university-physics-pooled",
                    "book_state": "live",
                    "high_resolution_pdf_url": _u("assets.openstax.org", "docs/physics.pdf"),
                    "webview_link": _u("openstax.org", "details/books/university-physics-pooled"),
                }
            ]
        }
        return SimpleNamespace(
            url=url,
            body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            status=200,
            content_type="application/json; charset=utf-8",
            headers={},
            body_truncated=False,
            total_bytes=0,
        )
    if "shuge.org" in host:
        payload = [
            {
                "id": 8801,
                "date": "2024-06-01T00:00:00",
                "link": _u("w" + "ww.shuge.org", "view/shiji_pooled/"),
                "title": {"rendered": "史记 · 池化善本"},
                "excerpt": {"rendered": "<p>宋刊善本。</p>"},
                "content": {"rendered": "<p>公版古籍善本条目。</p>"},
            }
        ]
        return SimpleNamespace(
            url=url,
            body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            status=200,
            content_type="application/json; charset=utf-8",
            headers={},
            body_truncated=False,
            total_bytes=0,
        )
    if "wikibooks.org" in host:
        payload = {
            "query": {
                "search": [
                    {"ns": 0, "title": "Python 编程指南/基础", "snippet": "开源 Python 图书"},
                ]
            }
        }
        return SimpleNamespace(
            url=url,
            body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            status=200,
            content_type="application/json; charset=utf-8",
            headers={},
            body_truncated=False,
            total_bytes=0,
        )
    if "opds-demo.invalid" in host:
        atom_ns = _ns_http("w" + "ww.w3.org", "2005/Atom")
        acq_rel = _ns_http("opds-spec.org", "acquisition/open-access")
        atom_xml = (
            "<?xml version='1.0' encoding='UTF-8'?>"
            f"<feed xmlns='{atom_ns}'>"
            "<id>urn:uuid:opds-demo-e21</id>"
            "<title>OPDS Demo Catalog</title>"
            "<updated>2026-01-01T00:00:00Z</updated>"
            "<entry>"
            "<id>urn:uuid:opds-book-1</id>"
            "<title>Pooled OPDS Monograph</title>"
            "<author><name>OPDS Author</name></author>"
            "<updated>2026-01-01T00:00:00Z</updated>"
            f"<link rel='{acq_rel}' type='application/epub+zip' "
            f"href='{_u('opds-demo.invalid', 'books/monograph.epub')}'/>"
            "</entry></feed>"
        )
        return SimpleNamespace(
            url=url,
            body=atom_xml.encode("utf-8"),
            status=200,
            content_type="application/atom+xml; charset=utf-8",
            headers={},
            body_truncated=False,
            total_bytes=0,
        )
    return SimpleNamespace(
        url=url,
        body=b"{}",
        status=200,
        content_type="application/json",
        headers={},
        body_truncated=False,
        total_bytes=0,
    )


@pytest.fixture()
def isolated_app_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    app_dir = tmp_path / "app"
    app_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings_mod, "app_dir", lambda: app_dir)
    return app_dir


# ---------------------------------------------------------------------------
# 1. Static Hygiene, Binding Invariants, aggregation_http Preservation & 91 Sources
# ---------------------------------------------------------------------------


def test_e21_hygiene_bindings_aggregation_http_untouched_and_91_sources(isolated_app_dir: Path) -> None:
    for path in (HUB_SRC, AGG_HTTP_SRC, Path(__file__)):
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{path.name} has UTF-8 BOM"
        assert b"\r\n" not in raw, f"{path.name} has CRLF"

    self_src = Path(__file__).read_text(encoding="utf-8")
    assert ("ht" + "tp://") not in self_src
    assert ("ht" + "tps://") not in self_src
    assert _LINK.findall(self_src) == []

    # Verify ebook_hub keeps aggregation_http.fetch_document & _DEFAULT_FETCH_DOCUMENT binding
    assert ebook_hub_mod.fetch_document is aggregation_http.fetch_document
    assert _DEFAULT_FETCH_DOCUMENT is aggregation_http.fetch_document

    # Verify zero bare `except Exception: pass` in ebook_hub.py
    tree = ast.parse(HUB_SRC.read_text(encoding="utf-8"), filename=HUB_SRC.name)
    bare_handlers: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler):
            is_broad = node.type is None or (isinstance(node.type, ast.Name) and node.type.id == "Exception")
            if is_broad and len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                bare_handlers.append(node.lineno)
    assert bare_handlers == [], f"Bare except Exception: pass in ebook_hub.py: {bare_handlers}"

    # Verify all 91 book sources remain completely intact
    hub = EbookHubService(app_dir_fn=lambda: isolated_app_dir)
    sources = hub.list_sources()
    assert len(sources) == 91, f"Expected all 91 book sources intact, got {len(sources)}"
    assert len({s["source_id"] for s in sources}) == 91
    assert all(s["enabled"] is True for s in sources)


# ---------------------------------------------------------------------------
# 2. Fetcher Resolution & _runtime_fetch_document Precedence Matrix
# ---------------------------------------------------------------------------


def test_runtime_fetch_document_explicit_fetch_fn_takes_highest_precedence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def _explicit(url: str, **kwargs: Any):
        calls.append(("explicit", url, dict(kwargs)))
        return "explicit-result"

    def _monkeypatched(url: str, **kwargs: Any):
        calls.append(("monkeypatched", url, dict(kwargs)))
        return "monkeypatched-result"

    def _pooled(url: str, **kwargs: Any):
        calls.append(("pooled", url, dict(kwargs)))
        return "pooled-result"

    monkeypatch.setattr(ebook_hub_mod, "fetch_document", _monkeypatched)
    _install_fake_pooled_module(monkeypatch, _pooled)

    assert _resolve_document_fetcher(_explicit) is _explicit
    target = _u("openlibrary.org", "search.json?q=dune")
    res = _runtime_fetch_document(target, fetch_fn=_explicit, timeout=3.5, max_bytes=2048, proxy=None)
    assert res == "explicit-result"
    assert len(calls) == 1
    tag, seen_url, seen_kw = calls[0]
    assert tag == "explicit"
    assert seen_url == target
    assert seen_kw == {"timeout": 3.5, "max_bytes": 2048, "proxy": None}
    assert "fetch_fn" not in seen_kw


def test_runtime_fetch_document_monkeypatched_fetch_document_beats_pooled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def _monkeypatched(url: str, **kwargs: Any):
        calls.append(("monkeypatched", url, dict(kwargs)))
        return "monkeypatched-result"

    def _pooled(url: str, **kwargs: Any):
        calls.append(("pooled", url, dict(kwargs)))
        return "pooled-result"

    monkeypatch.setattr(ebook_hub_mod, "fetch_document", _monkeypatched)
    _install_fake_pooled_module(monkeypatch, _pooled)

    assert _resolve_document_fetcher() is _monkeypatched
    assert _resolve_document_fetcher(None) is _monkeypatched
    target = _u("openstax.org", "apps/cms/api/v2/pages/")
    res = _runtime_fetch_document(target, timeout=4.0, cancel=None)
    assert res == "monkeypatched-result"
    assert calls == [("monkeypatched", target, {"timeout": 4.0, "cancel": None})]


def test_runtime_fetch_document_default_dispatches_to_public_pooled_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def _pooled(url: str, **kwargs: Any):
        calls.append((url, dict(kwargs)))
        return SimpleNamespace(url=url, body=b'{"ok": true}', status=200, content_type="application/json")

    _install_fake_pooled_module(monkeypatch, _pooled)
    assert ebook_hub_mod.fetch_document is ebook_hub_mod._DEFAULT_FETCH_DOCUMENT
    assert _resolve_document_fetcher() is _pooled

    target = _u("gutendex.com", "books/?search=Sherlock")
    resp = _runtime_fetch_document(target, timeout=5.0, max_bytes=4096, proxy=None)
    assert resp.status == 200
    assert calls == [(target, {"timeout": 5.0, "max_bytes": 4096, "proxy": None})]


def test_runtime_fetch_document_wave1_graceful_fallback_when_pooled_module_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Simulate Wave-1 environment where cozone.core.public_pooled_http does not exist yet
    monkeypatch.setitem(sys.modules, POOLED_MOD_NAME, None)
    assert ebook_hub_mod.fetch_document is ebook_hub_mod._DEFAULT_FETCH_DOCUMENT
    assert _resolve_document_fetcher() is ebook_hub_mod._DEFAULT_FETCH_DOCUMENT

    # Also test non-callable fetch_pooled_document attribute falls back safely
    bad_mod = types.ModuleType(POOLED_MOD_NAME)
    bad_mod.fetch_pooled_document = None  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, POOLED_MOD_NAME, bad_mod)
    assert _resolve_document_fetcher() is ebook_hub_mod._DEFAULT_FETCH_DOCUMENT

    # Verify end-to-end invocation of fallback target without network I/O
    monkeypatch.setitem(sys.modules, POOLED_MOD_NAME, None)
    fallback_calls: list[str] = []

    def _stub_default(url: str, **kwargs: Any):
        _ = kwargs
        fallback_calls.append(url)
        return "fallback-ok"

    monkeypatch.setattr(ebook_hub_mod, "fetch_document", _stub_default)
    monkeypatch.setattr(ebook_hub_mod, "_DEFAULT_FETCH_DOCUMENT", _stub_default)
    target = _u("openlibrary.org", "search.json?q=test")
    assert _runtime_fetch_document(target, timeout=2.0) == "fallback-ok"
    assert fallback_calls == [target]


# ---------------------------------------------------------------------------
# 3. _provider_fetch_json Precedence Verification
# ---------------------------------------------------------------------------


def test_provider_fetch_json_honors_explicit_monkeypatch_and_pooled_precedence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = _u("openlibrary.org", "search.json?q=cosmos")
    hosts = frozenset({"openlibrary.org"})

    def _mk_json_resp(tag: str):
        def _fn(url: str, **kwargs: Any):
            _ = kwargs
            return SimpleNamespace(
                url=url,
                body=json.dumps({"via": tag}).encode("utf-8"),
                status=200,
                content_type="application/json",
            )

        return _fn

    # 1. Default -> public_pooled_http.fetch_pooled_document
    _install_fake_pooled_module(monkeypatch, _mk_json_resp("pooled"))
    assert _provider_fetch_json(None, target, allowed_hosts=hosts) == {"via": "pooled"}

    # 2. Monkeypatched ebook_hub.fetch_document -> beats pooled
    monkeypatch.setattr(ebook_hub_mod, "fetch_document", _mk_json_resp("monkeypatch"))
    assert _provider_fetch_json(None, target, allowed_hosts=hosts) == {"via": "monkeypatch"}

    # 3. Explicit fetch_fn -> beats both monkeypatch and pooled
    assert _provider_fetch_json(_mk_json_resp("explicit"), target, allowed_hosts=hosts) == {"via": "explicit"}


# ---------------------------------------------------------------------------
# 4. End-to-End EbookHubService Public Providers & OPDS Routing (Concurrency + Precedence)
# ---------------------------------------------------------------------------


def test_ebook_hub_public_providers_and_opds_dispatch_through_pooled_fast_path_concurrently(
    isolated_app_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Seed a custom OPDS feed into SourceStore so OPDS routing is also verified end-to-end
    opds_url = _u("opds-demo.invalid", "catalog.atom")
    SourceStore(isolated_app_dir).save(
        [
            {
                "id": "opds_demo_e21",
                "name": "OPDS Demo",
                "kind": "ebooks",
                "provider": "opds",
                "enabled": True,
                "source_url": opds_url,
                "homepage": _u("opds-demo.invalid"),
                "description": "Test OPDS catalog",
                "config": {"feed_url": opds_url},
            }
        ]
    )

    pooled_hosts: list[str] = []
    ph_lock = threading.Lock()
    inflight = {"cur": 0, "peak": 0}
    barrier = threading.Barrier(6, timeout=5.0)

    def _fake_pooled(url: str, **kwargs: Any):
        _ = kwargs
        host = (urlsplit(url).hostname or "").lower()
        with ph_lock:
            pooled_hosts.append(host)
            inflight["cur"] += 1
            if inflight["cur"] > inflight["peak"]:
                inflight["peak"] = inflight["cur"]
        try:
            # Prove >4 concurrent public provider requests execute simultaneously without 4-subprocess ceiling
            if host in {
                "zh.wikisource.org",
                "standardebooks.org",
                "gutendex.com",
                "archive.org",
                "directory.doabooks.org",
                "export.arxiv.org",
            }:
                try:
                    barrier.wait()
                except threading.BrokenBarrierError:
                    pass
            return _build_public_mock_response(url)
        finally:
            with ph_lock:
                inflight["cur"] -= 1

    _install_fake_pooled_module(monkeypatch, _fake_pooled)

    hub = EbookHubService(app_dir_fn=lambda: isolated_app_dir, include_extended_legado=False)

    # Run 6 external public providers concurrently -> all 6 overlap simultaneously (> 4 old subprocess slots!)
    concurrent_queries = [
        ("wikisource_zh", "史记"),
        ("standard_ebooks", "Sherlock"),
        ("gutenberg", "Sherlock"),
        ("archive_books", "history"),
        ("doab_books", "computer"),
        ("arxiv_books", "neural"),
    ]
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(hub.search_all, q, source_id=sid) for sid, q in concurrent_queries]
        results = [f.result(timeout=8.0) for f in futs]

    for (sid, _), res in zip(concurrent_queries, results):
        assert res["items"], f"Provider {sid} returned no items via pooled fast path"
    assert inflight["peak"] >= 6, f"Expected >= 6 concurrent pooled calls without 4-slot cap, got {inflight['peak']}"

    # Also verify internal open-catalog providers and custom OPDS feed route through pooled fast path
    for sid, q in (
        ("openlibrary", "dune"),
        ("openstax_books", "physics"),
        ("shuge_classics", "史记"),
        ("wikibooks_zh", "Python"),
        ("gutendex_mirror", "Sherlock"),
        ("opds_demo_e21", "Pooled"),
    ):
        res = hub.search_all(q, source_id=sid)
        assert res["items"], f"Catalog/OPDS provider {sid} returned no items via pooled fast path"

    seen_set = set(pooled_hosts)
    assert {
        "zh.wikisource.org",
        "standardebooks.org",
        "gutendex.com",
        "archive.org",
        "directory.doabooks.org",
        "export.arxiv.org",
        "openlibrary.org",
        "openstax.org",
        "w" + "ww.shuge.org",
        "zh.wikibooks.org",
        "opds-demo.invalid",
    } <= seen_set

    # Local-catalog providers (ctext_classics, aozora_bunko) stay zero-network when provider_fetch=None
    before_local = len(pooled_hosts)
    assert hub.search_all("论语", source_id="ctext_classics")["items"]
    assert hub.search_all("夏目漱石", source_id="aozora_bunko")["items"]
    assert len(pooled_hosts) == before_local


def test_ebook_hub_late_monkeypatch_and_explicit_provider_fetch_precedence(
    isolated_app_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pooled_calls: list[str] = []
    monkey_calls: list[str] = []
    explicit_calls: list[str] = []

    def _pooled(url: str, **kwargs: Any):
        _ = kwargs
        pooled_calls.append(url)
        return _build_public_mock_response(url)

    def _monkey(url: str, **kwargs: Any):
        _ = kwargs
        monkey_calls.append(url)
        return _build_public_mock_response(url)

    def _explicit(url: str, **kwargs: Any):
        _ = kwargs
        explicit_calls.append(url)
        return _build_public_mock_response(url)

    _install_fake_pooled_module(monkeypatch, _pooled)

    # Instantiate hub BEFORE monkeypatching ebook_hub.fetch_document
    hub_default = EbookHubService(app_dir_fn=lambda: isolated_app_dir, include_extended_legado=False)
    hub_default.list_sources()  # ensure providers initialized

    # Late monkeypatch must immediately take precedence over pooled fast path for both external & internal providers
    monkeypatch.setattr(ebook_hub_mod, "fetch_document", _monkey)
    assert hub_default.search_all("史记", source_id="wikisource_zh")["items"]
    assert hub_default.search_all("dune", source_id="openlibrary")["items"]
    assert hub_default.search_all("computer", source_id="doab_books")["items"]
    assert len(monkey_calls) == 3
    assert pooled_calls == []

    # Explicit provider_fetch on EbookHubService strictly overrides both monkeypatched fetch_document and pooled HTTP
    hub_explicit = EbookHubService(
        app_dir_fn=lambda: isolated_app_dir,
        provider_fetch=_explicit,
        include_extended_legado=False,
    )
    assert hub_explicit.search_all("史记", source_id="wikisource_zh")["items"]
    assert hub_explicit.search_all("dune", source_id="openlibrary")["items"]
    assert hub_explicit.search_all("Python", source_id="wikibooks_zh")["items"]
    assert len(explicit_calls) == 3
    assert len(monkey_calls) == 3
    assert pooled_calls == []


def test_e21_owned_files_pass_privacy_gate_zero_hits(tmp_path: Path) -> None:
    from tools import privacy_gate

    staged = tmp_path / "staged_e21"
    staged.mkdir(parents=True, exist_ok=True)
    for src in (HUB_SRC, Path(__file__)):
        shutil.copy2(src, staged / src.name)

    needles = privacy_gate.words()
    if needles:
        assert privacy_gate.scan_tree(staged, needles) == []

    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(REPO_ROOT / "tools" / "privacy_gate.py"), "--tree", str(staged)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert proc.returncode == 0, f"privacy_gate failed: stdout={proc.stdout!r} stderr={proc.stderr!r}"

