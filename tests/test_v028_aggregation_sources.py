"""Source import/store boundaries; provider protocols are tested by their owners."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
import types

import pytest

from cozone.core import aggregation_sources as S
from cozone.core.aggregation_models import ProviderInfo


def qing(identifier="demo", **changes):
    row = dict(id=identifier, name="Example source", enabled=True,
               searchApi="searchMusic", detailApi="musicDetail", levels=["lossless", "hires"])
    row.update(changes)
    return {"lines": [row]}


def encode(value):
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def preview(identifier="demo"):
    return S.parse_source_preview(encode(qing(identifier)), kind="music",
                                  source_url="https://sources.example.test/music.json")


@pytest.fixture
def adapter_stubs(monkeypatch):
    """Finite protocol doubles; no claim of real JSON/OPDS source integration."""
    calls = []

    def make(identifier):
        class Provider:
            def __init__(self, fetch=None, **config):
                self.fetch, self.config = fetch, config
                item_kind = config.get("kind", "music" if identifier in ("commons_music", "archive_music") else "ebooks")
                self.info = ProviderInfo(id=config.get("provider_id", identifier), name="Protocol fixture", kind=item_kind)
                self.search_retained = {}
                calls.append(self)
        return Provider

    def validate(config):
        assert set(config) <= S._JSON_CONFIG
        if not config.get("search_url"):
            raise ValueError("search_url required")
        S.validate_source_url(config["search_url"])
        return copy.deepcopy(config)

    def validate_opds(config):
        return dict(feed_url=S.validate_source_url(config["feed_url"]), contact=config.get("contact", ""),
                    search_template=config.get("search_template", ""),
                    public_acquisition=config.get("public_acquisition", False))

    modules = {
        "music_providers": dict(CommonsMusicProvider=make("commons_music"), ArchiveMusicProvider=make("archive_music")),
        "book_providers": dict(GutenbergProvider=make("gutenberg"), StandardEbooksProvider=make("standard_ebooks"),
                               ArchiveBooksProvider=make("archive_books"),
                               validate_gutenberg_source_config=lambda config: dict(contact=S._contact(config.get("contact", "")))),
        "zlib_provider": dict(ZLibraryProvider=make("zlibrary")),
        "aggregation_json_provider": dict(JsonApiProvider=make("json"), validate_json_source_config=validate),
        "opds_provider": dict(OpdsProvider=make("opds"),
                              validate_opds_source=lambda body, url, **kwargs: types.SimpleNamespace(warnings=()),
                              validate_opds_source_config=validate_opds),
        "wikisource_provider": dict(WikisourceProvider=make("wikisource"),
                                   validate_wikisource_config=lambda config: dict(language=config.get("language", "zh"))),
    }
    for name, attributes in modules.items():
        module = types.ModuleType("cozone.core." + name)
        vars(module).update(attributes)
        monkeypatch.setitem(sys.modules, module.__name__, module)
    return calls


def test_initialization_and_missing_store_are_local_and_do_not_create_directories(og_tmp, monkeypatch):
    root = og_tmp / "not-created"
    monkeypatch.setattr(S.importlib, "import_module", lambda *_: pytest.fail("constructor imported providers"))
    store = S.SourceStore(root)
    registry = S.SourceRegistry("music")
    sources = store.load()
    assert len(sources) == len(S.builtin_sources()) and not root.exists()
    assert {row["id"] for row in registry.sources()} >= {"commons_music", "archive_music"}
    assert next(row for row in sources if row["id"] == "gutenberg")["enabled"]


def test_registry_constructs_only_ready_active_providers_and_retains_instances(adapter_stubs):
    def fetch(*_args, **_kwargs):
        pytest.fail("registry construction fetched a URL")
    registry = S.SourceRegistry("ebooks", fetch=fetch, sources=[row for row in S.builtin_sources("ebooks")
                                                               if row["id"] in ("standard_ebooks", "archive_books", "wikisource")])
    assert adapter_stubs == []
    providers = registry.providers()
    assert [row.info.id for row in providers] == ["standard_ebooks", "archive_books", "wikisource"]
    assert all(row.fetch is fetch for row in providers)
    assert registry.providers() is providers
    providers[0].search_retained["searched"] = "option"
    assert registry.providers()[0].search_retained["searched"] == "option"
    assert len(adapter_stubs) == 3


def test_registry_returned_source_copy_cannot_change_configuration(adapter_stubs):
    registry = S.SourceRegistry("music", sources=[row for row in S.builtin_sources("music")
                                                 if row["id"] in ("commons_music", "archive_music")])
    copied = registry.sources()
    copied[0]["enabled"] = False
    assert len(registry.providers()) == 2


def test_qing_metadata_is_disabled_even_when_source_claims_enabled(monkeypatch):
    value = S.parse_source_preview(b"/** metadata only */\n" + encode(qing()), kind="music")
    assert value.format == "qingmusic_metadata" and value.warnings
    assert value.sources[0]["enabled"] is False
    assert value.sources[0]["status"] == "needs_config"
    assert value.sources[0]["config"]["qualities"] == ["lossless", "hires"]
    monkeypatch.setattr(S.importlib, "import_module", lambda *_: pytest.fail("metadata function was executed"))
    assert S.SourceRegistry("music", sources=value.sources).providers() == ()
    exported = value.to_dict()
    exported["sources"][0]["config"]["qualities"].append("changed")
    assert "changed" not in value.sources[0]["config"]["qualities"]


def test_alternate_qualitys_field_remains_a_declaration():
    row = qing()["lines"][0]
    row["qualitys"] = row.pop("levels")
    parsed = S.parse_source_preview(encode({"lines": [row]}), kind="music")
    assert not parsed.sources[0]["enabled"]


@pytest.mark.parametrize("body", [
    b"/** missing terminator", b"/** x */ function source() {}", b"({lines: []})", b"[]",
    b'{"lines":[],"lines":[]}', b'{"lines":[],"script":"alert(1)"}', b'{"lines":[],"x":Infinity}',
    b'{"lines":[],"x":1e400}', b"// comments are not scripts\n{}", b'{"schema":"unknown","sources":[]}',
])
def test_non_declarative_or_ambiguous_configuration_is_rejected(body):
    with pytest.raises(S.SourceConfigError):
        S.parse_source_preview(body, kind="music")


@pytest.mark.parametrize("change", [
    {"id": "../escape"}, {"searchApi": "load('secret')"}, {"enabled": 1},
    {"levels": "lossless"}, {"name": "bad\x00name"}, {"detailApi": "()=>42"},
])
def test_qing_function_and_metadata_validation(change):
    with pytest.raises(S.SourceConfigError):
        S.parse_source_preview(encode(qing(**change)), kind="music")


def test_limits_cover_bytes_depth_entries_and_unicode():
    bodies = [b" " * (S.MAX_SOURCE_BYTES + 1), memoryview(bytearray(S.MAX_SOURCE_BYTES + 2)).cast("H"),
              encode({"lines": [qing(str(i))["lines"][0] for i in range(65)]}),
              ("[" * 20 + "0" + "]" * 20).encode(), b'{"sources":[],"name":"\\ud800"}']
    for body in bodies:
        with pytest.raises(S.SourceConfigError):
            S.parse_source_preview(body, kind="music")


@pytest.mark.parametrize("url", [
    "file:///private.json", "javascript:alert(1)", "https://user:password@example.test/config",
    "https://example.test:0/a", "https://example.test:99999/a", "https://example.test/a#private",
    "https://example.test/\nprivate", " https://example.test/a", "https://example.test\\@private/a",
])
def test_source_url_rejects_invalid_or_credentialed_data(url):
    with pytest.raises(S.SourceConfigError):
        S.validate_source_url(url)


@pytest.mark.parametrize("url", ["http://localhost/a", "http://127.0.0.1/a", "https://[::1]/a",
                                 "http://10.0.0.1/a", "http://169.254.169.254/a"])
def test_literal_address_is_only_inert_configuration_data(url):
    assert S.validate_source_url(url) == url


def test_default_fetch_has_no_private_network_permission_without_a_lease():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    from cozone.core.media_transport import MediaTransportError

    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            requests.append(self.path)
            body = encode(qing())
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=.02), daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/source.json"
        assert S.validate_source_url(url) == url
        with pytest.raises(MediaTransportError, match="非公网"):
            S.fetch_source_preview(url, kind="music", timeout=10)
        assert requests == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)
        assert not thread.is_alive()


def test_explicit_fetch_passes_only_reviewed_metadata_arguments_and_does_not_save(og_tmp):
    calls = []
    token = object()

    def fetch(url, **kwargs):
        calls.append((url, kwargs))
        return types.SimpleNamespace(url=url, body=encode(qing()), content_type="application/json")

    result = S.fetch_source_preview(S.MUSIC_SOURCE_URLS[1], kind="music", fetch=fetch,
                                    cancel=token, timeout=12, proxy="http://127.0.0.1:8123")
    assert len(result.sources) == 1
    assert calls == [(S.MUSIC_SOURCE_URLS[1], dict(referer="", cancel=token, timeout=12,
                     max_bytes=S.MAX_SOURCE_BYTES, proxy="http://127.0.0.1:8123"))]
    assert not (og_tmp / S.STORE_FILENAME).exists()


@pytest.mark.parametrize("final_url", ["http://sources.example.test/a", "https://u:p@example.test/a", "http://127.0.0.1/a"])
def test_fetch_revalidates_response_origin_and_rejects_https_downgrade(final_url):
    def fetch(*_, **__):
        return types.SimpleNamespace(url=final_url, body=encode(qing()))
    with pytest.raises(S.SourceConfigError):
        S.fetch_source_preview("https://sources.example.test/a", kind="music", fetch=fetch)


@pytest.mark.parametrize("timeout", [True, 0, -1, 61, float("nan"), float("inf")])
def test_invalid_fetch_budget_never_calls_fetch(timeout):
    with pytest.raises(S.SourceConfigError):
        S.fetch_source_preview("https://sources.example.test/a", kind="music", timeout=timeout,
                               fetch=lambda *_args, **_kwargs: pytest.fail("network attempted"))


def test_declarative_json_source_uses_validated_adapter_arguments(adapter_stubs):
    entry = dict(id="owned_music", name="Owned catalog", kind="music", provider="json",
                 config={"search_url": "https://catalog.example.test/search?q={query}", "items_path": "items"})
    parsed = S.parse_source_preview(encode(entry), kind="music")
    provider = S.SourceRegistry("music", sources=parsed.sources).providers()[0]
    assert provider.info.id == "owned_music"
    assert provider.config["search_url"] == entry["config"]["search_url"]
    assert provider.config["kind"] == "music"


@pytest.mark.parametrize("field", ["headers", "cookie", "authorization", "script", "eval"])
def test_import_does_not_accept_extra_execution_or_credential_fields(field, adapter_stubs):
    entry = dict(id="owned", kind="music", provider="json", config={"search_url": "https://example.test/a", field: "x"})
    with pytest.raises(S.SourceConfigError):
        S.parse_source_preview(encode(entry), kind="music")


def test_opds_configuration_and_explicit_feed_preview_use_stable_feed_identity(adapter_stubs):
    xml = b'<feed xmlns="http://www.w3.org/2005/Atom"/>'
    url = "https://books.example.test/catalog.opds"
    value = S.parse_source_preview(xml, kind="ebooks", source_url=url)
    assert value.format == "opds_feed" and value.sources[0]["config"]["feed_url"] == url
    assert not value.sources[0]["config"]["public_acquisition"]
    assert S.parse_source_preview(xml, kind="ebooks", source_url=url).sources[0]["id"] == value.sources[0]["id"]
    provider = S.SourceRegistry("ebooks", sources=value.sources).providers()[0]
    assert provider.config["feed_url"] == url
    assert provider.config["provider_id"] == value.sources[0]["id"]
    with pytest.raises(S.SourceConfigError):
        S.parse_source_preview(xml, kind="music", source_url=url)
    with pytest.raises(S.SourceConfigError):
        S.parse_source_preview(xml, kind="ebooks")


def test_opds_preview_does_not_enable_a_parser_rejected_authentication_document(adapter_stubs, monkeypatch):
    def reject(*_, **__):
        raise ValueError("OPDS authentication required")
    module = sys.modules["cozone.core.opds_provider"]
    monkeypatch.setattr(module, "validate_opds_source", reject)
    with pytest.raises(S.SourceConfigError, match="authentication"):
        S.parse_source_preview(b'<feed xmlns="http://www.w3.org/2005/Atom"/>', kind="ebooks",
                              source_url="https://books.example.test/auth")


def test_actual_json_adapter_retained_options_survive_registry_detail_lookup():
    calls = []
    payload = {"items": [{"id": "track1", "title": "Owned fixture", "options": [{
        "id": "flac1", "url": "https://files.example.test/owned.flac", "format": "flac",
        "mime": "audio/flac", "availability": "public", "quality": {
            "codec": "flac", "lossless": True, "sample_rate": 96000, "bit_depth": 24,
        },
    }]}]}

    def fetch(url, **kwargs):
        calls.append((url, kwargs))
        return types.SimpleNamespace(url=url, body=encode(payload), content_type="application/json")

    entry = dict(id="actual_json", name="Owned fixture", kind="music", provider="json",
                 config={"search_url": "https://api.example.test/search?q={query}"})
    parsed = S.parse_source_preview(encode(entry), kind="music")
    registry = S.SourceRegistry("music", fetch=fetch, sources=parsed.sources)
    provider = registry.providers()[0]
    result = provider.search("fixture")
    assert len(result.items) == 1 and len(calls) == 1
    options = registry.providers()[0].detail(result.items[0])
    assert len(options) == 1 and options[0].format == "flac"
    assert options[0].quality.lossless is True and not options[0].quality.verified
    assert len(calls) == 1  # Real adapter cached metadata; no file was fetched.


def test_actual_opds_source_validation_rejects_login_documents_and_accepts_navigation():
    authentication = encode({"id": "https://books.example.test/auth", "title": "Login",
                             "authentication": [{"type": "http://opds-spec.org/auth/basic"}]})
    with pytest.raises(S.SourceConfigError):
        S.parse_source_preview(authentication, kind="ebooks", source_url="https://books.example.test/auth")
    html = b"<html><head><title>Login</title></head><body>Sign in</body></html>"
    with pytest.raises(S.SourceConfigError):
        S.parse_source_preview(html, kind="ebooks", source_url="https://books.example.test/login")
    feed = encode({"metadata": {"title": "Navigation catalog"}, "links": [],
                   "navigation": [{"title": "Category", "href": "category", "type": "application/opds+json"}]})
    value = S.parse_source_preview(feed, kind="ebooks", source_url="https://books.example.test/feed")
    assert value.format == "opds_feed" and value.sources[0]["status"] == "ready"
    assert not value.sources[0]["config"]["public_acquisition"]


def test_builtin_identifiers_and_kinds_cannot_be_overridden(adapter_stubs):
    entry = dict(id="commons_music", name="Fake", kind="music", provider="json",
                 config={"search_url": "https://example.test/a"})
    with pytest.raises(S.SourceConfigError):
        S.validate_source(entry)
    with pytest.raises(S.SourceConfigError):
        S.validate_source(dict(id="book", kind="music", provider="opds", config={"feed_url": "https://example.test/a"}))


@pytest.mark.parametrize("field,value", [("kind", []), ("kind", {}), ("provider", []), ("provider", {})])
def test_wrong_typed_enum_data_is_a_configuration_error(field, value):
    source = preview().sources[0]
    source[field] = value
    with pytest.raises(S.SourceConfigError):
        S.parse_source_preview(encode(source), kind="music")


def test_wrong_typed_public_api_inputs_fail_before_activity():
    with pytest.raises(S.SourceConfigError):
        S.SourceRegistry([])
    with pytest.raises(S.SourceConfigError):
        S.SourceRegistry("music", fetch=object())
    with pytest.raises(S.SourceConfigError):
        S.fetch_source_preview("https://sources.example.test/a", kind="music", fetch=object())


def test_gutenberg_public_default_and_optional_contact_are_explicit(adapter_stubs):
    entry = next(row for row in S.builtin_sources() if row["id"] == "gutenberg")
    entry.update(enabled=True, config={"contact": ""})
    public = S.SourceRegistry("ebooks", sources=[entry]).providers()
    assert len(public) == 1 and public[0].config["contact"] == ""
    entry.update(enabled=True, config={"contact": "https://www.gutenberg.org/help/"})
    provider = S.SourceRegistry("ebooks", sources=[entry]).providers()[0]
    assert provider.config["contact"] == "https://www.gutenberg.org/help/"


def test_merge_preserves_user_configuration_disable_delete_and_other_kind(og_tmp):
    store = S.SourceStore(og_tmp / "app")
    current = list(store.load())
    current[0]["enabled"] = False
    current[1].update(deleted=True, enabled=False)
    store.save(current)
    before = store.path.read_bytes()
    merged = store.merge(S.builtin_sources())
    assert merged[0]["enabled"] is False and merged[1]["deleted"] is True
    assert store.path.read_bytes() == before
    assert len([row for row in merged if row["kind"] == "ebooks"]) == len(S.builtin_sources("ebooks"))
    incoming = preview().sources
    merged = S.merge_sources(merged, incoming)
    replacement = copy.deepcopy(incoming[0])
    replacement["name"] = "Replacement"
    assert S.merge_sources(merged, [replacement])[-1]["name"] == incoming[0]["name"]


def test_explicit_save_is_atomic_fixed_filename_and_round_trips(og_tmp):
    store = S.SourceStore(og_tmp / "app")
    sources = store.merge(preview().sources)
    assert not store.root.exists()
    saved = store.save(sources)
    assert store.path.name == S.STORE_FILENAME
    assert {path.name for path in store.root.iterdir()} == {S.STORE_FILENAME}
    assert store.load() == saved
    disk = json.loads(store.path.read_text("utf-8"))
    assert disk["schema"] == S.SCHEMA and len(disk["sources"]) == len(S.builtin_sources()) + 1


def test_removed_builtin_is_retained_as_tombstone_and_not_resurrected(og_tmp):
    store = S.SourceStore(og_tmp / "app")
    store.save([])
    assert len(store.load()) == len(S.builtin_sources())
    assert all(row["deleted"] and not row["enabled"] for row in store.load())


@pytest.mark.parametrize("bad", [b"{broken", b'{"schema":"future","sources":[]}',
                                     b'{"schema":"x","schema":"x","sources":[]}'])
def test_bad_existing_store_is_never_overwritten(og_tmp, bad):
    store = S.SourceStore(og_tmp / "app")
    store.root.mkdir()
    store.path.write_bytes(bad)
    with pytest.raises(S.SourceConfigError):
        store.load()
    with pytest.raises(S.SourceConfigError):
        store.save(S.builtin_sources())
    assert store.path.read_bytes() == bad


def test_external_changes_after_load_are_not_lost(og_tmp):
    first, second = S.SourceStore(og_tmp / "app"), S.SourceStore(og_tmp / "app")
    first.save(S.builtin_sources())
    stale = first.load()
    changed = list(second.load())
    changed[0]["enabled"] = False
    second.save(changed)
    before = second.path.read_bytes()
    with pytest.raises(S.SourceConfigError, match="修改"):
        first.save(stale)
    assert first.path.read_bytes() == before


def test_atomic_replace_failure_leaves_old_store_and_cleans_temporary(og_tmp, monkeypatch):
    store = S.SourceStore(og_tmp / "app")
    current = store.save(S.builtin_sources())
    before = store.path.read_bytes()

    def failed(*_):
        raise OSError("synthetic replace failure")

    monkeypatch.setattr(S.durable, "_replace", failed)
    with pytest.raises(S.SourceConfigError):
        store.save(current)
    assert store.path.read_bytes() == before
    names = {path.name for path in store.root.iterdir()}
    assert S.STORE_FILENAME in names
    assert not any(".tmp" in name for name in names)  # failed save cleans its own temp


def test_capacity_failure_does_not_remove_saved_entries(og_tmp):
    store = S.SourceStore(og_tmp / "app")
    rows = list(S.builtin_sources()) + [preview("source" + str(i)).sources[0]
                                      for i in range(S.MAX_SOURCES - len(S.builtin_sources()))]
    store.save(rows)
    before = store.path.read_bytes()
    with pytest.raises(S.SourceConfigError, match="64"):
        store.merge(preview("one_more").sources)
    assert store.path.read_bytes() == before and len(store.load()) == 64


def test_valid_full_custom_inventory_stays_readable_when_defaults_do_not_fit(og_tmp):
    store = S.SourceStore(og_tmp / "app")
    rows = [preview("custom" + str(index)).sources[0] for index in range(64)]
    store.root.mkdir()
    store.path.write_bytes(encode(dict(schema=S.SCHEMA, sources=rows)))
    assert store.load() == tuple(rows)
    saved = store.save(rows)
    assert saved == tuple(rows) and store.load() == saved
    assert len(json.loads(store.path.read_text("utf-8"))["sources"]) == 64


def test_duplicate_ids_and_path_like_ids_are_rejected(og_tmp):
    store = S.SourceStore(og_tmp / "app")
    item = preview().sources[0]
    with pytest.raises(S.SourceConfigError, match="重复"):
        store.save([item, item])
    item["id"] = "../../escape"
    with pytest.raises(S.SourceConfigError):
        store.save([item])
    assert not store.root.exists()
    with pytest.raises(S.SourceConfigError):
        S.SourceStore(Path("relative-app"))


def test_symbolic_link_store_guard_refuses_read_and_save_without_following(og_tmp, monkeypatch):
    store = S.SourceStore(og_tmp / "app")
    original = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda self: self == store.path or original(self))
    with pytest.raises(S.SourceConfigError, match="符号"):
        store.load()
    with pytest.raises(S.SourceConfigError, match="符号"):
        store.save([])
    assert not store.root.exists()


def test_incompatible_json_identifier_is_rejected_before_it_can_be_ready():
    entry = dict(id="1BadSource", name="Legacy incompatible source", kind="music", provider="json",
                 config={"search_url": "https://catalog.example.test/search?q={query}"})
    with pytest.raises(S.SourceConfigError):
        S.parse_source_preview(encode(entry), kind="music")


def test_one_incompatible_saved_source_cannot_remove_working_public_providers():
    entry = dict(id="BadSource", name="Legacy incompatible source", kind="music", provider="json",
                 config={"search_url": "https://catalog.example.test/search?q={query}"})

    def forbidden(*_args, **_kwargs):
        pytest.fail("provider construction must not contact a service")

    current = [row for row in S.builtin_sources("music") if row["id"] in ("commons_music", "archive_music")]
    registry = S.SourceRegistry("music", fetch=forbidden, sources=(*current, entry))
    assert [provider.info.id for provider in registry.providers()] == ["commons_music", "archive_music"]
    diagnostics = registry.diagnostics()
    assert len(diagnostics) == 1 and diagnostics[0]["provider_id"] == "BadSource"
    assert diagnostics[0]["stage"] == "configuration" and diagnostics[0]["message"]


def test_old_incompatible_record_is_preserved_disabled_without_rewriting_store(og_tmp):
    store = S.SourceStore(og_tmp / "legacy-app")
    entry = dict(id="BadSource", name="Legacy custom source", kind="music", provider="json", enabled=True,
                 config={"search_url": "https://catalog.example.test/search?q={query}"})
    store.root.mkdir()
    original = encode(dict(schema=S.SCHEMA, sources=[entry]))
    store.path.write_bytes(original)
    loaded = store.load()
    bad = next(row for row in loaded if row["id"] == "BadSource")
    assert bad["id"] == entry["id"] and bad["config"] == entry["config"]
    assert bad["status"] == "needs_config" and bad["enabled"] is False and bad["issue"]
    assert store.path.read_bytes() == original
    registry = S.SourceRegistry("music", sources=loaded)
    assert {provider.info.id for provider in registry.providers()} >= {"commons_music", "archive_music"}
    assert registry.diagnostics()[0]["provider_id"] == "BadSource"
    store.save(loaded)
    saved = next(row for row in store.load() if row["id"] == "BadSource")
    assert saved["config"] == entry["config"] and not saved["enabled"]


def test_constructor_failure_is_isolated_and_its_raw_exception_is_not_a_diagnostic(adapter_stubs, monkeypatch):
    module = sys.modules["cozone.core.music_providers"]

    def failed(**_):
        raise RuntimeError("https://private.example.test/key?token=fixture-secret Bearer fixture-secret")

    monkeypatch.setattr(module, "CommonsMusicProvider", failed)
    registry = S.SourceRegistry("music", sources=[row for row in S.builtin_sources("music")
                                                 if row["id"] in ("commons_music", "archive_music")])
    assert registry.diagnostics() == ()
    assert [provider.info.id for provider in registry.providers()] == ["archive_music"]
    rows = registry.diagnostics()
    assert len(rows) == 1 and rows[0]["provider_id"] == "commons_music"
    assert rows[0]["stage"] == "construction"
    text = json.dumps(rows)
    assert "fixture-secret" not in text and "https://" not in text and "Bearer" not in text
    rows[0]["message"] = "changed"
    assert registry.diagnostics()[0]["message"] != "changed"
    assert registry.providers() is registry.providers()


@pytest.mark.parametrize("public", [False, True])
def test_explicit_public_json_policy_survives_preview_store_and_real_adapter(og_tmp, public):
    entry = dict(id="owned_books", name="Owned public interface", kind="ebooks", provider="json",
                 config={"search_url": "https://catalog.example.test/search?q={query}",
                         "public_acquisition": public})
    value = S.parse_source_preview(encode(dict(schema=S.SCHEMA, sources=[entry])), kind="ebooks")
    store = S.SourceStore(og_tmp / "public-policy")
    store.save(store.merge(value.sources))
    saved = next(row for row in store.load() if row["id"] == "owned_books")
    assert saved["config"]["public_acquisition"] is public

    def fetch(url, **_):
        body = {"items": [{"id": "book1", "title": "Public test book", "options": [{
            "id": "pdf", "url": "https://files.example.test/book1.pdf", "format": "pdf",
            "mime": "application/pdf",
        }]}]}
        return types.SimpleNamespace(url=url, body=encode(body), content_type="application/json")

    provider = S.SourceRegistry("ebooks", fetch=fetch, sources=[saved]).providers()[0]
    item = provider.search("test").items[0]
    option = provider.detail(item)[0]
    assert option.availability == ("public" if public else "unavailable")
    assert option.downloadable is public  # Only metadata intent; no PDF bytes fetched here.


def test_default_public_book_source_needs_no_account_or_contact_and_user_choices_remain(og_tmp):
    defaults = S.builtin_sources("ebooks")
    wiki = next(row for row in defaults if row["id"] == "wikisource")
    zlib = next(row for row in defaults if row["id"] == "zlibrary")
    assert wiki["enabled"] and wiki["config"] == {"language": "zh"}
    assert zlib["enabled"]  # User-requested whitelist entry; anonymous metadata only.
    registry = S.SourceRegistry("ebooks", sources=[wiki], fetch=lambda *_args, **_kwargs: pytest.fail("constructor network"))
    assert registry.providers()[0].info.id == "wikisource" and registry.diagnostics() == ()
    store = S.SourceStore(og_tmp / "preserve-choice")
    configured = list(S.builtin_sources())
    for row in configured:
        if row["id"] == "wikisource":
            row.update(enabled=False, deleted=True)
        elif row["id"] == "zlibrary":
            row["enabled"] = False  # An existing explicit opt-out choice is retained.
    store.save(configured)
    loaded = {row["id"]: row for row in store.load()}
    assert loaded["wikisource"]["deleted"] and not loaded["wikisource"]["enabled"]
    assert not loaded["zlibrary"]["enabled"]


@pytest.mark.parametrize("kind", ["music", "ebooks"])
def test_all_public_presets_construct_real_adapters_without_network_and_keep_identity(kind):
    def forbidden(*_args, **_kwargs):
        pytest.fail("preset construction attempted network")

    entries = S.builtin_sources(kind)
    registry = S.SourceRegistry(kind, fetch=forbidden)
    providers = registry.providers()
    assert {provider.info.id for provider in providers} == {
        row["id"] for row in entries if row["enabled"]
    }
    assert all(provider.info.kind == kind for provider in providers)
    assert registry.diagnostics() == ()
    assert registry.providers() is providers


def test_new_public_presets_preserve_explicit_disabled_and_deleted_choices(og_tmp):
    identifiers = {"gutenberg", "bilibili_music", "netease_music", "ccmixter_music", "archive_books"}
    defaults = S.builtin_sources()
    assert identifiers <= {row["id"] for row in defaults}
    assert all(row["enabled"] and row["status"] == "ready" for row in defaults if row["id"] in identifiers)
    store = S.SourceStore(og_tmp / "new-public-choices")
    selected = [dict(row, enabled=False, deleted=row["id"] == "shuge")
                if row["id"] in identifiers else row for row in defaults]
    store.save(selected)
    loaded = store.load()
    assert all(not row["enabled"] for row in loaded if row["id"] in identifiers)
    assert len(loaded) == len(defaults) <= S.MAX_SOURCES


@pytest.mark.parametrize("contact", [
    "https://owner.example.test/contact", "http://127.0.0.1/contact", "用户@publicdomain.cn",
])
def test_gutenberg_optional_contact_must_match_real_adapter_before_ready(og_tmp, contact):
    from cozone.core.book_providers import GutenbergProvider

    provider = GutenbergProvider(fetch=lambda *_args, **_kwargs: pytest.fail("constructor network"), contact=contact)
    assert not provider.info.enabled
    entry = next(row for row in S.builtin_sources("ebooks") if row["id"] == "gutenberg")
    entry["config"] = {"contact": contact}
    with pytest.raises(S.SourceConfigError):
        S.validate_source(entry)
    store = S.SourceStore(og_tmp / "old-pg-contact")
    store.root.mkdir()
    original = encode(dict(schema=S.SCHEMA, sources=[entry]))
    store.path.write_bytes(original)
    loaded = store.load()
    saved = next(row for row in loaded if row["id"] == "gutenberg")
    assert saved["config"] == entry["config"] and not saved["enabled"]
    assert saved["status"] == "needs_config" and saved["issue"]
    assert store.path.read_bytes() == original
    registry = S.SourceRegistry("ebooks", sources=loaded)
    assert {item.info.id for item in registry.providers()} >= {"wikisource", "openstax_books"}
    assert any(row["provider_id"] == "gutenberg" for row in registry.diagnostics())


@pytest.mark.parametrize("config", [
    {"search_url": "https://user:fixture-secret@catalog.example.test/search?q={query}"},
    {"search_url": "https://catalog.example.test/search?q={query}", "item_fields": {"Authorization": "Bearer"}},
    {"search_url": "https://catalog.example.test/search?q={query}", "headers": {"Cookie": "fixture-secret"}},
])
def test_unsafe_json_configuration_cannot_be_laundered_as_legacy(og_tmp, config):
    entry = dict(id="BadSource", name="Bad legacy", kind="music", provider="json", config=config)
    store = S.SourceStore(og_tmp / "unsafe-source")
    with pytest.raises(S.SourceConfigError):
        store.save([entry])
    assert not store.root.exists()
    store.root.mkdir()
    original = encode(dict(schema=S.SCHEMA, sources=[entry]))
    store.path.write_bytes(original)
    with pytest.raises(S.SourceConfigError):
        store.load()
    with pytest.raises(S.SourceConfigError):
        store.save(S.builtin_sources())
    assert store.path.read_bytes() == original


def test_old_custom_id_collision_with_new_builtin_only_disables_that_record(og_tmp):
    entry = dict(id="wikisource", name="Previously configured custom source", kind="ebooks", provider="json",
                 builtin=False, enabled=True, config={"search_url": "https://owned.example.test/search?q={query}"})
    with pytest.raises(S.SourceConfigError):
        S.validate_source(entry)  # New imports cannot impersonate a reserved built-in identity.
    store = S.SourceStore(og_tmp / "old-custom-collision")
    store.root.mkdir()
    original = encode(dict(schema=S.SCHEMA, sources=[entry]))
    store.path.write_bytes(original)
    loaded = store.load()
    same_id = [row for row in loaded if row["kind"] == "ebooks" and row["id"] == "wikisource"]
    assert len(same_id) == 1 and same_id[0]["provider"] == "json"
    assert same_id[0]["config"] == entry["config"] and not same_id[0]["enabled"]
    assert same_id[0]["status"] == "needs_config" and "冲突" in same_id[0]["issue"]
    assert store.path.read_bytes() == original
    registry = S.SourceRegistry("ebooks", sources=loaded)
    assert {provider.info.id for provider in registry.providers()} >= {"standard_ebooks", "archive_books"}
    assert not any(provider.info.id == "wikisource" for provider in registry.providers())
    assert any(row["provider_id"] == "wikisource" for row in registry.diagnostics())


@pytest.mark.parametrize("config", [
    {"feed_url": "https://books.example.test/feed", "contact": "a" * 257 + "@example.test"},
    {"feed_url": "https://books.example.test/feed", "contact": "用户@example.test"},
    {"feed_url": "https://books.example.test/feed", "search_template": "https://books.example.test/static"},
])
def test_opds_adapter_constraints_are_checked_before_ready_and_legacy_is_disabled(og_tmp, config):
    from cozone.core.opds_provider import OpdsProvider

    with pytest.raises(ValueError):
        OpdsProvider(fetch=lambda *_args, **_kwargs: pytest.fail("constructor network"), **config)
    entry = dict(id="old_opds", name="Old OPDS configuration", kind="ebooks", provider="opds", config=config)
    with pytest.raises(S.SourceConfigError) as error:
        S.validate_source(entry)
    assert "适配器不可用" not in str(error.value)
    store = S.SourceStore(og_tmp / "old-opds")
    store.root.mkdir()
    original = encode(dict(schema=S.SCHEMA, sources=[entry]))
    store.path.write_bytes(original)
    loaded = store.load()
    row = next(row for row in loaded if row["id"] == "old_opds")
    assert row["config"] == config and row["status"] == "needs_config" and not row["enabled"]
    assert row["issue"] and store.path.read_bytes() == original
