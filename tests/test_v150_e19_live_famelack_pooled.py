"""COZONE Studio v1.5.0 E19 regression suite:
In-process pooled HTTP fast path (_DEFAULT_FETCH_DOCUMENT / _runtime_fetch_document)
in cozone.core.live_catalog and cozone.core.famelack_catalog with 100% monkeypatch
backward compatibility and graceful Wave-1 fallback.
"""
from __future__ import annotations

import ast
import inspect
import json
from pathlib import Path
import sys
import threading
import types
from types import SimpleNamespace

import pytest

import cozone.core as cozone_core
from cozone.core import aggregation_http, famelack_catalog, live_catalog
from cozone.core.live_catalog import LiveCatalogError, LiveSource

ROOT = Path(__file__).resolve().parents[1]
POOLED_MOD_NAME = "cozone.core.public_pooled_http"

SAMPLE_M3U = (
    b"#EXTM3U\n"
    b'#EXTINF:-1 group-title="News",Sample Pooled News\n'
    b"https://93.184.216.34/live/news.m3u8\n"
)

SAMPLE_FAMELACK_PAYLOAD = [
    {
        "nanoid": "e19pub1",
        "name": "Pooled Global TV",
        "country": "jp",
        "languages": ["jpn", "eng"],
        "sources": {
            "streams": ["https://93.184.216.34/live/global.m3u8"],
            "youtube": [],
        },
        "isGeoBlocked": False,
    }
]


def _install_fake_pooled_module(monkeypatch: pytest.MonkeyPatch, fetch_fn) -> types.ModuleType:
    mod = types.ModuleType(POOLED_MOD_NAME)
    if fetch_fn is not _OMIT:
        mod.fetch_pooled_document = fetch_fn  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, POOLED_MOD_NAME, mod)
    monkeypatch.setattr(cozone_core, "public_pooled_http", mod, raising=False)
    return mod


_OMIT = object()


def _install_missing_pooled_module(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, POOLED_MOD_NAME, None)  # type: ignore[arg-type]
    if hasattr(cozone_core, "public_pooled_http"):
        monkeypatch.delattr(cozone_core, "public_pooled_http", raising=False)


# ---------------------------------------------------------------------------
# 1. Module contract & AST wiring checks
# ---------------------------------------------------------------------------


def test_default_fetch_document_bindings_and_ast_wiring() -> None:
    for mod, rel, fn_name in (
        (live_catalog, "cozone/core/live_catalog.py", "load_m3u"),
        (famelack_catalog, "cozone/core/famelack_catalog.py", "fetch_famelack_category_online"),
    ):
        assert mod.fetch_document is aggregation_http.fetch_document
        assert mod._DEFAULT_FETCH_DOCUMENT is aggregation_http.fetch_document
        assert callable(mod._runtime_fetch_document)

        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        target_fn = next(
            node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == fn_name
        )
        direct_calls = [
            node.func.id
            for node in ast.walk(target_fn)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        ]
        assert "_runtime_fetch_document" in direct_calls, f"{rel}:{fn_name} must call _runtime_fetch_document"
        assert "fetch_document" not in direct_calls, f"{rel}:{fn_name} must not bypass _runtime_fetch_document"


# ---------------------------------------------------------------------------
# 2. Monkeypatch backward compatibility (highest priority over pooled path)
# ---------------------------------------------------------------------------


def test_live_catalog_monkeypatch_intercepts_load_m3u_and_load_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _forbidden_pooled(*_args, **_kwargs):
        raise AssertionError("fetch_pooled_document must not run when live_catalog.fetch_document is monkeypatched")

    _install_fake_pooled_module(monkeypatch, _forbidden_pooled)

    captured: list[tuple[str, dict]] = []

    def _fake_fetch(url: str, **kwargs):
        captured.append((url, dict(kwargs)))
        return SimpleNamespace(status=200, body=SAMPLE_M3U)

    monkeypatch.setattr(live_catalog, "fetch_document", _fake_fetch)

    cancel_flag = lambda: False  # noqa: E731
    channels = live_catalog.load_m3u(
        "https://93.184.216.34/playlist.m3u",
        provider="E19Patch",
        default_country="日本",
        cancel=cancel_flag,
        timeout=5.5,
    )
    assert len(channels) == 1
    assert channels[0].name == "Sample Pooled News"
    assert channels[0].country == "日本"
    assert len(captured) == 1
    assert captured[0][0] == "https://93.184.216.34/playlist.m3u"
    assert captured[0][1] == {
        "cancel": cancel_flag,
        "timeout": 5.5,
        "max_bytes": live_catalog.MAX_PLAYLIST_BYTES,
        "user_agent": live_catalog._USER_AGENT,
    }

    # Multi-mirror load_source also routes every mirror through monkeypatched fetch_document
    captured.clear()
    src = LiveSource(
        key="e19-test-src",
        name="E19 Multi",
        region="国际",
        description="Test multi-mirror source",
        playlist_url="https://93.184.216.34/m1.m3u",
        playlist_urls=("https://93.184.216.34/m1.m3u", "https://93.184.216.34/m2.m3u"),
        default_country="日本",
    )
    loaded = live_catalog.load_source(src, timeout=4.0)
    assert len(loaded) == 1
    assert {u for u, _kw in captured} == {
        "https://93.184.216.34/m1.m3u",
        "https://93.184.216.34/m2.m3u",
    }

    # HTTP error and cancellation paths stay unchanged under monkeypatch
    monkeypatch.setattr(live_catalog, "fetch_document", lambda *_a, **_kw: SimpleNamespace(status=503, body=b""))
    with pytest.raises(LiveCatalogError, match="503"):
        live_catalog.load_m3u("https://93.184.216.34/fail.m3u", provider="E19Patch")

    cancelled = threading.Event()
    cancelled.set()
    monkeypatch.setattr(
        live_catalog,
        "fetch_document",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("aborted")),
    )
    with pytest.raises(LiveCatalogError, match="已取消加载"):
        live_catalog.load_m3u("https://93.184.216.34/cancel.m3u", provider="E19Patch", cancel=cancelled.is_set)


def test_famelack_catalog_monkeypatch_intercepts_online_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _forbidden_pooled(*_args, **_kwargs):
        raise AssertionError("fetch_pooled_document must not run when famelack_catalog.fetch_document is monkeypatched")

    _install_fake_pooled_module(monkeypatch, _forbidden_pooled)

    captured: list[tuple[str, dict]] = []

    def _fake_fetch(url: str, **kwargs):
        captured.append((url, dict(kwargs)))
        return SimpleNamespace(status=200, body=json.dumps(SAMPLE_FAMELACK_PAYLOAD).encode("utf-8"))

    monkeypatch.setattr(famelack_catalog, "fetch_document", _fake_fetch)

    cancel_flag = lambda: False  # noqa: E731
    channels = famelack_catalog.fetch_famelack_category_online("tv", "news", cancel=cancel_flag, timeout=6.5)
    assert len(channels) == 1
    assert channels[0].key == "fl-tv-e19pub1"
    assert captured == [
        (
            "https://data.famelack.com/tv/categories/news.json",
            {
                "cancel": cancel_flag,
                "timeout": 6.5,
                "max_bytes": famelack_catalog.MAX_FAMELACK_BYTES,
                "user_agent": famelack_catalog._USER_AGENT,
            },
        )
    ]

    # load_famelack_source(online=True) also goes through monkeypatched fetch_document
    captured.clear()
    online = famelack_catalog.load_famelack_source("tv", "news", online=True, timeout=7.0)
    assert len(online) == 1 and online[0].key == "fl-tv-e19pub1"
    assert len(captured) == 1 and captured[0][1]["timeout"] == 7.0

    # Cancel error mapping remains intact
    cancelled = threading.Event()
    cancelled.set()
    monkeypatch.setattr(
        famelack_catalog,
        "fetch_document",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("aborted")),
    )
    with pytest.raises(LiveCatalogError, match="已取消同步"):
        famelack_catalog.fetch_famelack_category_online("tv", "news", cancel=cancelled.is_set)


# ---------------------------------------------------------------------------
# 3. Default runtime path dispatches to public_pooled_http.fetch_pooled_document
# ---------------------------------------------------------------------------


def test_live_catalog_default_runtime_dispatches_to_public_pooled_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Ensure fetch_document is genuinely unpatched and legacy fetch_metadata is never touched
    assert live_catalog.fetch_document is live_catalog._DEFAULT_FETCH_DOCUMENT
    monkeypatch.setattr(
        aggregation_http,
        "fetch_metadata",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("legacy subprocess transport must not run")),
    )

    lock = threading.Lock()
    pooled_calls: list[tuple[str, dict]] = []

    def _fake_pooled(url: str, **kwargs):
        with lock:
            pooled_calls.append((url, dict(kwargs)))
        idx = url.rsplit("/", 1)[-1].split(".", 1)[0]
        body = (
            f"#EXTM3U\n#EXTINF:-1 group-title=\"News\",Channel {idx}\n"
            f"https://93.184.216.34/live/{idx}.m3u8\n"
        ).encode("utf-8")
        return SimpleNamespace(status=200, body=body)

    _install_fake_pooled_module(monkeypatch, _fake_pooled)

    # Single M3U load
    chs = live_catalog.load_m3u(
        "https://93.184.216.34/single.m3u",
        provider="E19Pooled",
        default_country="新加坡",
        timeout=9.0,
    )
    assert len(chs) == 1
    assert chs[0].name == "Channel single"
    assert chs[0].country == "新加坡"
    assert pooled_calls == [
        (
            "https://93.184.216.34/single.m3u",
            {
                "cancel": None,
                "timeout": 9.0,
                "max_bytes": live_catalog.MAX_PLAYLIST_BYTES,
                "user_agent": live_catalog._USER_AGENT,
            },
        )
    ]

    # Parallel multi-mirror load_source fans out across pooled HTTP
    pooled_calls.clear()
    mirror_urls = tuple(f"https://93.184.216.34/mirror{i}.m3u" for i in range(6))
    src = LiveSource(
        key="e19-pooled-mirrors",
        name="E19 Pooled Mirrors",
        region="国际",
        description="Parallel mirrors",
        playlist_url=mirror_urls[0],
        playlist_urls=mirror_urls,
        default_country="国际",
    )
    merged = live_catalog.load_source(src, timeout=6.0)
    assert len(merged) == 6
    assert {u for u, _kw in pooled_calls} == set(mirror_urls)


def test_famelack_catalog_default_runtime_dispatches_to_public_pooled_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert famelack_catalog.fetch_document is famelack_catalog._DEFAULT_FETCH_DOCUMENT
    monkeypatch.setattr(
        aggregation_http,
        "fetch_metadata",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("legacy subprocess transport must not run")),
    )

    pooled_calls: list[tuple[str, dict]] = []

    def _fake_pooled(url: str, **kwargs):
        pooled_calls.append((url, dict(kwargs)))
        return SimpleNamespace(status=200, body=json.dumps(SAMPLE_FAMELACK_PAYLOAD).encode("utf-8"))

    _install_fake_pooled_module(monkeypatch, _fake_pooled)

    channels = famelack_catalog.fetch_famelack_category_online("tv", "news", timeout=11.0)
    assert len(channels) == 1
    assert channels[0].key == "fl-tv-e19pub1"
    assert channels[0].country == "日本"
    assert pooled_calls == [
        (
            "https://data.famelack.com/tv/categories/news.json",
            {
                "cancel": None,
                "timeout": 11.0,
                "max_bytes": famelack_catalog.MAX_FAMELACK_BYTES,
                "user_agent": famelack_catalog._USER_AGENT,
            },
        )
    ]

    # LiveSource dispatch for famelack-tv also reaches public_pooled_http
    pooled_calls.clear()
    fl_src = next(s for s in live_catalog.GLOBAL_PUBLIC_SOURCES if s.key == "famelack-tv")
    loaded = live_catalog.load_source(fl_src, timeout=8.5)
    assert len(loaded) == 1 and loaded[0].key == "fl-tv-e19pub1"
    assert pooled_calls[0][0] == "https://data.famelack.com/tv/categories/all.json"
    assert pooled_calls[0][1]["timeout"] == 8.5


# ---------------------------------------------------------------------------
# 4. Graceful Wave-1 fallback & no-duplicate-fallback error propagation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["missing", "no_attr", "non_callable"])
@pytest.mark.parametrize("mod", [live_catalog, famelack_catalog])
def test_graceful_fallback_to_default_when_pooled_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    mod,
    mode: str,
) -> None:
    if mode == "missing":
        _install_missing_pooled_module(monkeypatch)
    elif mode == "no_attr":
        _install_fake_pooled_module(monkeypatch, _OMIT)
    else:
        _install_fake_pooled_module(monkeypatch, None)

    fallback_calls: list[tuple[str, dict]] = []

    def _sentinel_default(url: str, **kwargs):
        fallback_calls.append((url, dict(kwargs)))
        return SimpleNamespace(status=200, body=b"fallback-ok")

    # Bind both symbols identically so fetch_document is _DEFAULT_FETCH_DOCUMENT remains True
    monkeypatch.setattr(mod, "fetch_document", _sentinel_default)
    monkeypatch.setattr(mod, "_DEFAULT_FETCH_DOCUMENT", _sentinel_default)

    resp = mod._runtime_fetch_document("https://93.184.216.34/doc", timeout=4.0, max_bytes=1024)
    assert resp.status == 200 and resp.body == b"fallback-ok"
    assert fallback_calls == [("https://93.184.216.34/doc", {"timeout": 4.0, "max_bytes": 1024})]


@pytest.mark.parametrize("exc_cls", [OSError, TimeoutError, ImportError])
def test_pooled_runtime_exception_propagates_without_duplicate_fallback(
    monkeypatch: pytest.MonkeyPatch,
    exc_cls: type[Exception],
) -> None:
    fallback_hits: list[str] = []

    def _sentinel_default(url: str, **_kwargs):
        fallback_hits.append(url)
        raise AssertionError("must not fall back when fetch_pooled_document raised during request")

    def _failing_pooled(_url: str, **_kwargs):
        raise exc_cls("pooled request failure")

    _install_fake_pooled_module(monkeypatch, _failing_pooled)

    for mod in (live_catalog, famelack_catalog):
        monkeypatch.setattr(mod, "fetch_document", _sentinel_default)
        monkeypatch.setattr(mod, "_DEFAULT_FETCH_DOCUMENT", _sentinel_default)
        with pytest.raises(exc_cls, match="pooled request failure"):
            mod._runtime_fetch_document("https://93.184.216.34/err", timeout=2.0)
        assert fallback_hits == []

    # Higher-level callers map pooled errors cleanly to LiveCatalogError without duplicate calls
    with pytest.raises(LiveCatalogError, match=exc_cls.__name__):
        live_catalog.load_m3u("https://93.184.216.34/err.m3u", provider="E19Err")
    with pytest.raises(LiveCatalogError, match=exc_cls.__name__):
        famelack_catalog.fetch_famelack_category_online("tv", "news")
    assert fallback_hits == []


# ---------------------------------------------------------------------------
# 5. Signature alignment (Wave-1 & Wave-2) & file hygiene
# ---------------------------------------------------------------------------


def test_fetch_document_and_optional_pooled_signature_alignment() -> None:
    required_kw = {"cancel", "timeout", "max_bytes", "user_agent"}
    agg_params = set(inspect.signature(aggregation_http.fetch_document).parameters)
    assert required_kw <= agg_params

    pooled_path = ROOT / "cozone" / "core" / "public_pooled_http.py"
    if pooled_path.is_file():
        from cozone.core import public_pooled_http

        pooled_params = set(inspect.signature(public_pooled_http.fetch_pooled_document).parameters)
        assert required_kw <= pooled_params


def test_e19_owned_files_pure_utf8_lf_and_no_bare_except_pass() -> None:
    owned = (
        ROOT / "cozone" / "core" / "live_catalog.py",
        ROOT / "cozone" / "core" / "famelack_catalog.py",
        ROOT / "tests" / "test_v150_e19_live_famelack_pooled.py",
    )
    for path in owned:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {path}"
        assert b"\r\n" not in raw, f"CRLF forbidden in {path}"
        src = raw.decode("utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "_runtime_fetch_document":
                for sub in ast.walk(node):
                    if isinstance(sub, ast.ExceptHandler):
                        is_bare_exc = sub.type is None or (
                            isinstance(sub.type, ast.Name) and sub.type.id == "Exception"
                        )
                        is_pass_only = len(sub.body) == 1 and isinstance(sub.body[0], ast.Pass)
                        assert not (is_bare_exc and is_pass_only), f"Bare except: pass in {path}"
