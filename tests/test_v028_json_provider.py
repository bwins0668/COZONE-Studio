"""Declarative source parsing is data-only and does not replace payload checks."""
from dataclasses import replace
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from cozone.core import aggregation_json_provider as J


def option(identifier="original", **extra):
    return dict(id=identifier, title="Original audio", url="https://cdn.example.test/song.flac?signature=original",
                format="flac", mime="audio/flac", availability="public", size_bytes=12345,
                quality=dict(codec="flac", container="flac", sample_rate=96000, bit_depth=24,
                             channels=2, bitrate=1500000, lossless=True, verified=True), **extra)


def item(identifier="work1", **extra):
    result = dict(id=identifier, title="A song", creators=["Artist"], source_url="https://music.example.test/track/work1",
                  options=[option()])
    result.update(extra)
    return result


class Fetch:
    def __init__(self, document=None, *, raw=None, mime="application/json", final=None, after=None):
        self.raw = json.dumps(document if document is not None else {"items": [item()]}).encode() if raw is None else raw
        self.mime, self.final, self.after, self.calls = mime, final, after, []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.after:
            self.after()
        return SimpleNamespace(body=self.raw, url=self.final or url, content_type=self.mime)


def provider(fetch=None, **config):
    return J.JsonApiProvider(fetch=fetch, provider_id="custom_music", name="Configured music", kind="music",
                             search_url=config.pop("search_url", "https://api.example.test/search?q={query}&cursor={cursor}&limit={limit}"),
                             **config)


def test_constructor_and_config_validation_are_inert_and_copy_mappings():
    fetch = Fetch()
    mapping = {"item_id": "id", "title": "title"}
    source = provider(fetch, item_fields=mapping)
    mapping["title"] = "other"
    assert source.info.id == "custom_music" and source.info.kind == "music"
    assert source.config["item_fields"]["title"] == "title"
    assert fetch.calls == []


def test_explicit_search_encodes_components_and_uses_guarded_metadata_arguments():
    fetch = Fetch()
    source = provider(fetch)
    page = source.search("中文 & /?=# %", cursor="https://evil.example.test/next?q=secret", limit=3,
                         proxy="http://127.0.0.1:7890")
    requested, kwargs = fetch.calls[0]
    assert urlsplit(requested).hostname == "api.example.test"
    assert parse_qs(urlsplit(requested).query) == {"q": ["中文 & /?=# %"],
        "cursor": ["https://evil.example.test/next?q=secret"], "limit": ["3"]}
    assert kwargs == dict(cancel=None, timeout=25, max_bytes=J.MAX_JSON_BYTES, proxy="http://127.0.0.1:7890")
    assert len(page.items) == 1 and page.items[0].item_id == "work1"


def test_options_are_source_claims_and_actual_signed_url_is_preserved():
    source = provider(Fetch())
    work = source.search("song").items[0]
    actual = source.detail(work)[0]
    assert actual.url == "https://cdn.example.test/song.flac?signature=original"
    assert actual.downloadable and actual.availability == "public"
    assert actual.quality.lossless is True and actual.quality.verified is False
    assert actual.quality.sample_rate == 96000 and actual.quality.bit_depth == 24
    assert actual.is_original is False  # absence is not proof of original provenance
    assert "quality:source-claim" in actual.evidence


def test_detail_endpoint_and_nested_field_mapping_are_explicit():
    fetch = Fetch({"data": {"items": [dict(code="a/b ?", name="Album track")], "next": "page2"}})
    source = provider(fetch, detail_url="https://api.example.test/track/{id}", items_path="data.items",
                      next_cursor_path="data.next", options_path="data.options",
                      item_fields={"item_id": "code", "title": "name"})
    page = source.search("track")
    assert page.next_cursor == "page2"
    fetch.raw = json.dumps({"data": {"options": [option()]}}).encode()
    variants = source.detail(page.items[0])
    assert len(fetch.calls) == 2 and len(variants) == 1
    assert urlsplit(fetch.calls[-1][0]).path == "/track/a%2Fb%20%3F"


@pytest.mark.parametrize("bad", [
    "file:///C:/private", "javascript:alert(1)", "https://user:secret@api.example.test/a",
    "https://api.example.test:0/a", "https://api.example.test:65536/a", "https://bad..example/a",
    "https://api.example.test/\\x", "https://api.example.test/a\nsecret", "https://api.example.test/a b",
    "https://{query}.example.test/search", "{query}://api.example.test/search",
    "https://api.example.test/{query!r}", "https://api.example.test/{query:20}",
    "https://api.example.test/{query.__class__}", "https://api.example.test/{query[0]}",
    "https://api.example.test/{unknown}", "https://api.example.test/{{query}}", "https://api.example.test/{query",
    "https://api.example.test/search#fragment",
])
def test_unsafe_or_executable_templates_fail_without_fetch(bad):
    fetch = Fetch()
    if "{query}" not in bad:
        bad += "?q={query}"
    with pytest.raises(ValueError):
        provider(fetch, search_url=bad)
    assert fetch.calls == []


@pytest.mark.parametrize("url", ["http://127.0.0.1/a", "http://[::1]/a", "http://localhost/a", "http://10.0.0.1/a"])
def test_literal_url_validation_is_inert_and_never_grants_private_network_permission(url):
    fetch = Fetch({"items": []})
    source = provider(fetch, search_url=url + "?q={query}")
    assert source.config["search_url"] == url + "?q={query}" and fetch.calls == []


def test_default_transport_actually_refuses_private_metadata_without_a_fixture_lease():
    source = provider(search_url="http://127.0.0.1:9/search?q={query}")
    from cozone.core.media_transport import MediaTransportError
    with pytest.raises(MediaTransportError, match="非公网地址.*已阻止连接"):
        source.search("own synthetic fixture only", timeout=5)
    assert source._cache == {}


def test_a_constant_listing_url_is_not_falsely_registered_as_a_search_api():
    fetch = Fetch()
    with pytest.raises(ValueError, match="关键词占位符"):
        provider(fetch, search_url="https://api.example.test/current-list")
    assert fetch.calls == []


@pytest.mark.parametrize("extra", [
    {"headers": {"Authorization": "secret"}}, {"cookies": "session"}, {"script": "eval('x')"},
    {"env": "HOME"}, {"quality_fields": {"verified": "verified"}},
    {"item_fields": {"title": "a."}}, {"items_path": "data[0].items"},
    {"items_path": "."}, {"items_path": ".".join(["a"] * 9)},
    {"option_fields": {"url": 7}}, {"item_fields": {"unknown": "name"}},
])
def test_unknown_fields_headers_scripts_and_object_notation_are_not_a_config_language(extra):
    with pytest.raises(ValueError):
        provider(Fetch(), **extra)


def test_dot_path_reads_only_json_dictionaries_and_lists_not_python_attributes():
    class Guard:
        @property
        def secret(self):
            pytest.fail("must not perform attribute lookup")
    assert J._get(Guard(), "secret", None) is None
    assert J._get({"rows": [{"name": "value"}]}, "rows.0.name") == "value"
    assert J._get({"rows": []}, "rows.0.name", None) is None
    assert J._get({"__class__": "data only"}, "__class__") == "data only"


@pytest.mark.parametrize("availability,drm,url,expected", [
    (None, False, "https://cdn.example.test/x.flac", "unavailable"),
    ("unknown", False, "https://cdn.example.test/x.flac", "unavailable"),
    ("preview", False, "https://cdn.example.test/x.flac", "preview"),
    ("needs_auth", False, "https://cdn.example.test/x.flac", "needs_auth"),
    ("public", True, "https://cdn.example.test/x.flac", "protected"),
    ("public", False, "https://music.example.test/login", "needs_auth"),
    ("public", False, "https://music.example.test/song.html", "unavailable"),
    ("public", False, "http://cdn.example.test/x.flac", "unavailable"),
    ("public", False, "", "unavailable"),
])
def test_unknown_preview_login_page_protection_and_downgrade_never_become_full_file(availability, drm, url, expected):
    variant = option()
    variant.update(availability=availability, drm=drm, url=url)
    source = provider(Fetch({"items": [item(options=[variant])]}))
    parsed = source.detail(source.search("a").items[0])[0]
    assert parsed.availability == expected and not parsed.downloadable
    if expected in ("needs_auth", "protected", "unavailable") and availability in ("public", "needs_auth"):
        assert parsed.url == ""


@pytest.mark.parametrize("mutate", [
    {"drm": "false"}, {"is_original": 1}, {"size_bytes": True}, {"url": "https://u:p@cdn.example.test/x.flac"},
    {"quality": {"lossless": "true"}}, {"quality": {"sample_rate": True}},
    {"quality": {"codec": "mp3", "lossless": True}}, {"quality": {"bit_depth": 999}},
])
def test_malformed_or_contradictory_quality_is_omitted_not_promoted(mutate):
    raw = option()
    raw.update(mutate)
    source = provider(Fetch({"items": [item(options=[raw])]}))
    assert source.detail(source.search("a").items[0]) == ()


def test_explicit_native_flac_declaration_is_not_confused_with_file_verification():
    raw = option()
    raw.pop("quality")
    source = provider(Fetch({"items": [item(options=[raw])]}))
    variant = source.detail(source.search("a").items[0])[0]
    assert variant.format == "flac" and variant.quality.codec == "flac"
    assert variant.quality.lossless is True and variant.quality.verified is False
    assert variant.quality.sample_rate is None and variant.quality.bit_depth is None and variant.quality.bitrate is None


@pytest.mark.parametrize("mime", ["text/html", "application/pdf", "image/svg+xml", "video/mp4", "text/javascript"])
def test_incompatible_mime_claim_does_not_become_a_public_music_file(mime):
    raw = option()
    raw["mime"] = mime
    source = provider(Fetch({"items": [item(options=[raw])]}))
    actual = source.detail(source.search("a").items[0])[0]
    assert actual.availability == "unavailable" and actual.url == "" and not actual.downloadable


def test_root_arrays_single_option_and_ebook_formats_use_explicit_mappings():
    raw = dict(identifier="book-1", name="Own fixture book", file="https://cdn.example.test/own.epub",
               type="epub", access="public")
    source = J.JsonApiProvider(fetch=Fetch([raw]), id="custom_books", name="Books", kind="ebooks",
        search_url="https://api.example.test/books?q={query}", items_path="", options_path="",
        item_fields={"item_id": "identifier", "title": "name"},
        option_fields={"option_id": "identifier", "url": "file", "format": "type", "availability": "access"},
        quality_fields={})
    work = source.search("book").items[0]
    variant = source.detail(work)[0]
    assert variant.format == "epub" and variant.downloadable and variant.quality is None


@pytest.mark.parametrize("format_name", ["mobi", "azw3", "fb2", "djvu", "txt", "rtf", "kepub"])
def test_unimplemented_ebook_formats_remain_visible_but_not_saveable(format_name):
    raw = dict(id="book-1", title="Own fixture", options=[dict(id="one", url="https://cdn.example.test/file." + format_name,
               format=format_name, availability="public")])
    source = J.JsonApiProvider(fetch=Fetch({"items": [raw]}), provider_id="custom_books", name="Books", kind="ebooks",
                              search_url="https://api.example.test/books?q={query}")
    actual = source.detail(source.search("book").items[0])[0]
    assert actual.format == format_name and actual.availability == "unavailable" and actual.url == ""
    assert "PDF和EPUB" in actual.note and not actual.downloadable


@pytest.mark.parametrize("raw", [b'{"items":[],"items":[]}', b'{"items":NaN}', b'{"items":Infinity}', b'\xff', b'<html>login</html>'])
def test_non_json_duplicate_keys_and_nonfinite_numbers_fail(raw):
    with pytest.raises(ValueError):
        provider(Fetch(raw=raw)).search("a")


def test_html_content_type_does_not_become_json_even_if_body_looks_like_json():
    with pytest.raises(ValueError):
        provider(Fetch({"items": []}, mime="text/html")).search("a")


@pytest.mark.parametrize("final", ["http://api.example.test/search", "https://other.example.test/search", "http://127.0.0.1/"])
def test_metadata_redirect_may_not_change_configured_origin_or_downgrade(final):
    with pytest.raises(ValueError):
        provider(Fetch(final=final)).search("a")


def test_json_depth_nodes_strings_and_body_have_independent_budgets(monkeypatch):
    nested = []
    for _ in range(J.MAX_JSON_DEPTH + 2):
        nested = [nested]
    with pytest.raises(ValueError):
        provider(Fetch({"items": nested})).search("a")
    with pytest.raises(ValueError):
        provider(Fetch({"items": [], "big": "x" * (J.MAX_JSON_STRING + 1)})).search("a")
    monkeypatch.setattr(J, "MAX_JSON_NODES", 30)
    with pytest.raises(ValueError):
        provider(Fetch({"items": [], "nodes": [0] * 31})).search("a")
    monkeypatch.setattr(J, "MAX_JSON_BYTES", 40)
    with pytest.raises(ValueError):
        provider(Fetch(raw=b" " * 41)).search("a")


def test_page_limit_truncates_bounded_results_and_opaque_cursor_never_drives_origin():
    fetch = Fetch({"items": [item(str(index)) for index in range(4)], "next_cursor": "https://evil.example/next"})
    source = provider(fetch)
    page = source.search("a", limit=2)
    assert len(page.items) == 2 and page.truncated and page.next_cursor == "https://evil.example/next"
    source.search("a", cursor=page.next_cursor, limit=2)
    assert urlsplit(fetch.calls[1][0]).hostname == "api.example.test"


def test_repeated_or_null_cursor_ends_paging_without_a_request_loop():
    assert provider(Fetch({"items": [], "next_cursor": None})).search("a").next_cursor == ""
    assert provider(Fetch({"items": [], "next_cursor": "same"})).search("a", cursor="same").next_cursor == ""


def test_conflicting_duplicate_option_id_is_removed_even_if_first_was_public():
    public = option()
    protected = dict(public, drm=True)
    source = provider(Fetch({"items": [item(options=[public, protected, public])]}))
    assert source.detail(source.search("a").items[0]) == ()


def test_conflicting_duplicate_work_id_is_not_silently_overwritten():
    source = provider(Fetch({"items": [item(), item(title="different work with reused id"), item()]}))
    page = source.search("a")
    assert page.items == () and page.warnings


def test_identical_duplicate_data_is_deduplicated():
    same = item()
    source = provider(Fetch({"items": [same, same]}))
    page = source.search("a")
    assert len(page.items) == 1 and len(source.detail(page.items[0])) == 1


def test_cache_is_bounded_and_cancelled_requests_cannot_publish_into_it(monkeypatch):
    monkeypatch.setattr(J, "MAX_CACHE_ITEMS", 2)
    fetch = Fetch({"items": [item("first"), item("second")]})
    source = provider(fetch)
    first = source.search("a").items[0]
    fetch.raw = json.dumps({"items": [item("third")]}).encode()
    source.search("a")
    assert source.detail(first) == () and len(source._cache) == 2
    state = [False]
    fetch.after = lambda: state.__setitem__(0, True)
    fetch.raw = json.dumps({"items": [item("cancelled")]}).encode()
    with pytest.raises(J.MediaCancelled):
        source.search("a", cancel=lambda: state[0])
    assert "cancelled" not in source._cache


def test_disabled_source_foreign_item_and_bad_limits_do_not_fetch():
    fetch = Fetch()
    source = provider(fetch)
    work = source.search("a").items[0]
    fetch.calls.clear()
    with pytest.raises(ValueError):
        source.detail(replace(work, provider_id="another"))
    for arguments in ({"query": ""}, {"query": "a", "limit": True}, {"query": "a", "limit": 51},
                      {"query": "a", "timeout": float("inf")}, {"query": "a", "cancel": "code"}):
        with pytest.raises(ValueError):
            source.search(**arguments)
    with pytest.raises(ValueError):
        provider(fetch, enabled=False).search("a")
    assert fetch.calls == []


def test_markup_and_code_looking_text_remain_inert_plain_text():
    raw = item(title='<img src="https://outside.example/pixel"><b>Music</b> &lt;script&gt;',
               description="__import__('os').system('do-not-run')", creators=["<a href='x'>Artist</a>"])
    fetch = Fetch({"items": [raw]})
    work = provider(fetch).search("a").items[0]
    assert work.title == "Music ‹script›" and work.creators == ("Artist",)
    assert work.description == "__import__('os').system('do-not-run')"
    assert len(fetch.calls) == 1


def test_recording_identity_can_be_explicitly_mapped():
    variant = option(recording_id="ISRC-FIXTURE-01")
    source = provider(Fetch({"items": [item(options=[variant])]}))
    actual = source.detail(source.search("a").items[0])[0]
    assert actual.recording_id == "ISRC-FIXTURE-01"


def test_public_acquisition_is_explicit_false_by_default_and_strictly_typed():
    assert provider(Fetch()).config["public_acquisition"] is False
    assert provider(Fetch(), public_acquisition=True).config["public_acquisition"] is True
    for bad in (None, 0, 1, "true", "false", {}, []):
        with pytest.raises(ValueError, match="公开完整文件策略"):
            provider(Fetch(), public_acquisition=bad)


def test_normal_json_without_application_specific_availability_uses_explicit_public_policy():
    raw = option()
    raw.pop("availability")
    raw.pop("quality")
    source = provider(Fetch({"items": [item(options=[raw])]}), public_acquisition=True)
    selected = source.detail(source.search("a").items[0])[0]
    assert selected.availability == "public" and selected.downloadable
    assert selected.quality.lossless is True and selected.quality.verified is False
    assert selected.quality.codec == "flac" and selected.quality.bit_depth is None
    disabled_policy = provider(Fetch({"items": [item(options=[raw])]}))
    actual = disabled_policy.detail(disabled_policy.search("a").items[0])[0]
    assert actual.availability == "unavailable" and not actual.downloadable


def test_a_real_direct_file_url_can_also_be_its_own_provenance_url():
    direct_url = "https://cdn.example.test/original.flac?signature=source"
    raw = option()
    raw.update(url=direct_url, source_url=direct_url)
    source = provider(Fetch({"items": [item(source_url=direct_url, options=[raw])]}))
    actual = source.detail(source.search("a").items[0])[0]
    assert actual.url == actual.source_url == direct_url and actual.downloadable
    assert actual.quality.verified is False  # no HTTP/body or master provenance was established by this comparison


@pytest.mark.parametrize("availability", ["preview", "needs_auth", "protected", "unavailable", None, "unknown"])
def test_public_policy_cannot_reverse_an_explicit_source_access_state(availability):
    raw = option()
    raw["availability"] = availability
    source = provider(Fetch({"items": [item(options=[raw])]}), public_acquisition=True)
    actual = source.detail(source.search("a").items[0])[0]
    assert not actual.downloadable
    assert actual.availability != "public"


@pytest.mark.parametrize("guard", [
    {"drm": True}, {"protected": True}, {"is_protected": True}, {"encrypted": True},
    {"requires_auth": True}, {"requires_login": True}, {"needs_auth": True}, {"login_required": True},
    {"preview": True}, {"is_preview": True}, {"isPreview": True}, {"isPreviewOnly": True},
    {"is_public": False}, {"downloadable": False}, {"can_download": False}, {"redacted": True},
    {"status": "private"}, {"status": "preview"}, {"status": "encrypted"}, {"status": "blocked"},
    {"status": " private "}, {"status": "preview "}, {"status": " Protected "},
])
def test_public_policy_cannot_hide_common_guards_even_when_not_in_user_field_mapping(guard):
    raw = option()
    raw.pop("availability")
    raw.update(guard)
    source = provider(Fetch({"items": [item(options=[raw])]}), public_acquisition=True,
        option_fields={"option_id": "id", "url": "url", "format": "format", "mime": "mime"})
    actual = source.detail(source.search("a").items[0])[0]
    assert not actual.downloadable and actual.availability != "public"
    if guard.get("redacted"):
        assert actual.redacted is True and actual.url == ""


@pytest.mark.parametrize("guard", [{"drm": True}, {"requires_login": True}, {"preview": True}, {"redacted": True}])
def test_option_list_ancestors_cannot_have_their_access_limits_removed_by_public_policy(guard):
    fetch = Fetch({"items": [item()]})
    source = provider(fetch, public_acquisition=True, detail_url="https://api.example.test/detail/{id}",
                      options_path="data.options")
    work = source.search("a").items[0]
    raw = option()
    raw.pop("availability")
    fetch.raw = json.dumps({"data": dict(options=[raw], **guard)}).encode()
    actual = source.detail(work)[0]
    assert not actual.downloadable and actual.availability != "public"


def test_a_parent_public_label_does_not_replace_missing_file_access_consent():
    fetch = Fetch({"items": [item()]})
    source = provider(fetch, detail_url="https://api.example.test/detail/{id}", options_path="data.options",
                      option_fields={"option_id": "id", "url": "url", "mime": "mime"})
    work = source.search("a").items[0]
    raw = option()
    raw.pop("availability")
    fetch.raw = json.dumps({"availability": "public", "data": {"options": [raw]}}).encode()
    assert source.detail(work)[0].availability == "unavailable"


def test_a_source_field_explicitly_named_preview_url_is_not_a_complete_track():
    raw = option()
    raw["previewUrl"] = raw.pop("url")
    raw.pop("availability")
    source = provider(Fetch({"items": [item(options=[raw])]}), public_acquisition=True,
        option_fields={"option_id": "id", "url": "previewUrl", "format": "format", "mime": "mime"})
    actual = source.detail(source.search("a").items[0])[0]
    assert actual.availability == "preview" and not actual.downloadable


def test_redacted_json_does_not_reacquire_download_permission():
    raw = option()
    raw.update(redacted=True, url="https://cdn.example.test/")
    source = provider(Fetch({"items": [item(options=[raw])]}), public_acquisition=True)
    actual = source.detail(source.search("a").items[0])[0]
    assert actual.redacted and actual.url == "" and not actual.downloadable


def test_a_redacted_catalog_item_cannot_be_resolved_back_to_live_downloads():
    fetch = Fetch({"items": [item(redacted=True)]})
    source = provider(fetch, public_acquisition=True, detail_url="https://api.example.test/detail/{id}",
                      item_fields={"item_id": "id", "title": "title"})
    work = source.search("a").items[0]
    assert work.redacted is True
    before = len(fetch.calls)
    with pytest.raises(ValueError, match="脱敏条目"):
        source.detail(work)
    assert len(fetch.calls) == before


@pytest.mark.parametrize("quality", [
    {"lossless": False}, {"codec": "mp3", "lossless": False}, {"lossless": "false"},
])
def test_declared_quality_conflicts_cannot_be_replaced_by_flac_inference(quality):
    raw = option()
    raw["quality"] = quality
    raw.pop("availability")
    source = provider(Fetch({"items": [item(options=[raw])]}), public_acquisition=True, quality_fields={})
    actual = source.detail(source.search("a").items[0])[0]
    assert actual.availability == "unavailable" and not actual.downloadable
    assert "冲突" in actual.note


@pytest.mark.parametrize("format_name,mime,url", [
    ("wav", "audio/wav", "https://cdn.example.test/looks-like.flac"),
    ("m4a", "audio/mp4", "https://cdn.example.test/looks-like.flac"),
    ("mp3", "audio/mpeg", "https://cdn.example.test/looks-like.flac"),
])
def test_a_filename_or_ambiguous_wav_m4a_container_does_not_infer_lossless(format_name, mime, url):
    raw = option()
    raw.update(format=format_name, mime=mime, url=url)
    raw.pop("quality")
    source = provider(Fetch({"items": [item(options=[raw])]}), public_acquisition=True)
    actual = source.detail(source.search("a").items[0])[0]
    assert actual.downloadable and actual.quality is None


def test_commons_style_plain_json_is_configurable_without_server_specific_status_fields():
    row = dict(pageid=123, title="Own CC0 fixture audio", imageinfo=[dict(url="https://cdn.example.test/own.flac",
        mime="audio/x-flac", size=1234, descriptionurl="https://metadata.example.test/File:Own")])
    fetch = Fetch({"query": {"pages": [row]}})
    source = provider(fetch, public_acquisition=True, items_path="query.pages", options_path="query.pages",
        detail_url="https://api.example.test/detail?pageids={id}",
        item_fields={"item_id": "pageid", "title": "title", "source_url": "imageinfo.0.descriptionurl"},
        option_fields={"option_id": "pageid", "url": "imageinfo.0.url", "mime": "imageinfo.0.mime", "size_bytes": "imageinfo.0.size",
                       "source_url": "imageinfo.0.descriptionurl"})
    work = source.search("audio").items[0]
    actual = source.detail(work)[0]
    assert work.item_id == actual.option_id == "123" and actual.format == "flac"
    assert actual.downloadable and actual.availability == "public"
    assert actual.quality.codec == "flac" and actual.quality.lossless and not actual.quality.verified


@pytest.mark.parametrize("guard", [{"preview": True}, {"redacted": True}, {"requires_login": True}])
def test_the_selected_url_true_ancestors_retain_their_access_limits(guard):
    nested = dict(url="https://cdn.example.test/selected.flac", mime="audio/flac", **guard)
    row = dict(id="one", title="Selected file", options=[dict(id="file", asset=nested)])
    source = provider(Fetch({"items": [row]}), public_acquisition=True,
                      option_fields={"option_id": "id", "url": "asset.url", "mime": "asset.mime"})
    actual = source.detail(source.search("a").items[0])[0]
    assert actual.availability != "public" and not actual.downloadable
    if guard.get("redacted"):
        assert actual.redacted and actual.url == ""


@pytest.mark.parametrize("guard", [{"preview": True}, {"redacted": True}, {"requires_login": True}])
def test_search_items_envelope_constraints_reach_cached_file_options(guard):
    raw = option()
    raw.pop("availability")
    source = provider(Fetch({"data": dict(items=[item(options=[raw])], **guard)}), public_acquisition=True,
                      items_path="data.items")
    work = source.search("a").items[0]
    if guard.get("redacted"):
        assert work.redacted
        with pytest.raises(ValueError, match="脱敏条目"):
            source.detail(work)
    else:
        actual = source.detail(work)[0]
        assert actual.availability != "public" and not actual.downloadable


def test_search_envelope_redaction_prevents_detail_resolution_before_any_new_fetch():
    fetch = Fetch({"redacted": True, "data": {"items": [item()]}})
    source = provider(fetch, public_acquisition=True, items_path="data.items",
                      detail_url="https://api.example.test/detail/{id}")
    work = source.search("a").items[0]
    assert work.redacted
    before = len(fetch.calls)
    with pytest.raises(ValueError, match="脱敏条目"):
        source.detail(work)
    with pytest.raises(ValueError, match="脱敏条目"):
        source.detail(replace(work, redacted=False))
    assert len(fetch.calls) == before


def test_search_access_limits_are_not_erased_by_a_later_unmarked_detail_response():
    fetch = Fetch({"data": {"requires_login": True, "items": [item()]}})
    source = provider(fetch, public_acquisition=True, items_path="data.items",
                      detail_url="https://api.example.test/detail/{id}")
    work = source.search("a").items[0]
    fetch.raw = json.dumps({"options": [option()]}).encode()
    actual = source.detail(work)[0]
    assert actual.availability == "needs_auth" and not actual.downloadable


def test_unrelated_sibling_flags_do_not_replace_the_selected_file_context():
    raw = dict(id="file", asset=dict(url="https://cdn.example.test/selected.flac", mime="audio/flac"),
               unrelated=dict(preview=True, redacted=True, requires_login=True))
    source = provider(Fetch({"items": [item(options=[raw])]}), public_acquisition=True,
                      option_fields={"option_id": "id", "url": "asset.url", "mime": "asset.mime"})
    actual = source.detail(source.search("a").items[0])[0]
    assert actual.downloadable and actual.availability == "public" and not actual.redacted
