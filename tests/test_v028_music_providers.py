"""Public API response oracles; synthetic metadata only, never audio downloads."""

from __future__ import annotations

import json
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import pytest

from cozone.core import music_providers as M
from cozone.core.aggregation_models import CatalogItem
from cozone.core.media_transport import MediaCancelled, MetadataResponse


def commons_page(page_id=123, *, mime="audio/flac", url=None):
    return dict(
        pageid=page_id,
        ns=6,
        title=f"File:Fixture {page_id}.flac",
        imageinfo=[
            dict(
                mime=mime,
                mediatype="AUDIO",
                size=12345,
                duration=5.25,
                url=url
                or f"https://upload.wikimedia.org/wikipedia/commons/a/ab/Fixture_{page_id}.flac?signature=fixture",
                sha1="abcdef1234567890",
                commonmetadata=[],
                extmetadata={
                    "Artist": {"value": '<a href="https://example.invalid/">Fixture Artist</a>'},
                    "LicenseShortName": {"value": "CC0"},
                    "LicenseUrl": {"value": "https://creativecommons.org/publicdomain/zero/1.0/"},
                    "Attribution": {"value": "Fixture Credit"},
                },
            )
        ],
    )


class Fetch:
    def __init__(self, *values):
        self.values = list(values)
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        result = self.values.pop(0)
        if isinstance(result, Exception):
            raise result
        if isinstance(result, MetadataResponse):
            return result
        return MetadataResponse(url, json.dumps(result).encode("utf-8"), "application/json; charset=utf-8")


def commons_item(provider, page_id=123):
    return CatalogItem(
        provider.info.id,
        str(page_id),
        "music",
        "Fixture",
        source_url=f"https://commons.wikimedia.org/wiki/File:Fixture_{page_id}.flac",
    )


def archive_item(provider, item_id="fixture-album"):
    return CatalogItem(
        provider.info.id,
        item_id,
        "music",
        "Fixture album",
        source_url="https://archive.org/details/" + item_id,
        license="source rights",
    )


def archive_data(files, **extra):
    return dict(
        metadata={"identifier": "fixture-album", "licenseurl": "https://example.invalid/license"}, files=files, **extra
    )


def audio_file(name="one.flac", **extra):
    return dict(name=name, format="Flac", size="12345", source="original", **extra)


def test_constructors_are_inert_and_builtin_identity_is_explicit(monkeypatch):
    monkeypatch.setattr(M, "fetch_document", lambda *_a, **_k: pytest.fail("construction requested network"))
    assert M.CommonsMusicProvider().info.id == "commons_music"
    assert M.ArchiveMusicProvider().info.id == "archive_music"
    assert M.CommonsMusicProvider().info.kind == "music"
    assert "其他音频" in M.CommonsMusicProvider().info.description


@pytest.mark.parametrize(
    "config", [{"script": "untrusted()"}, {"user_agent": "bad\r\nCookie: no"}, {"user_agent": "汉字"}]
)
def test_constructor_rejects_execution_fields_and_header_injection(config):
    with pytest.raises(M.MusicProviderError):
        M.CommonsMusicProvider(**config)


def test_commons_search_encodes_query_keeps_metadata_unknown_and_plain_text():
    page = commons_page()
    fetch = Fetch({"batchcomplete": True, "query": {"pages": [page]}})
    provider = M.CommonsMusicProvider(fetch=fetch, user_agent="OmniGrab/0.28 fixture")
    result = provider.search('乐曲 & "quoted"', limit=2, proxy="http://127.0.0.1:8123")
    row = result.items[0]
    assert row.item_id == "123" and row.creators == ("Fixture Artist",)
    assert row.formats == ("FLAC",) and "CC0" in row.license and "署名" in row.description
    query = parse_qs(urlsplit(fetch.calls[0][0]).query)
    assert query["gsrsearch"] == ['filetype:audio 乐曲 & "quoted"']
    assert query["gsrnamespace"] == ["6"] and query["gsrlimit"] == ["2"]
    assert fetch.calls[0][1]["proxy"] == "http://127.0.0.1:8123"
    assert fetch.calls[0][1]["user_agent"] == "OmniGrab/0.28 fixture"
    assert fetch.calls[0][1]["max_bytes"] == M.MAX_BODY_BYTES


def test_commons_full_continuation_survives_short_batch_and_is_bound_to_query():
    continuation = {"continue": "gsroffset|iicontinue", "gsroffset": 7, "iicontinue": "timestamp|File:fixture"}
    fetch = Fetch(
        {"batchcomplete": True, "query": {"pages": [commons_page()]}, "continue": continuation},
        {"batchcomplete": True, "query": {"pages": [commons_page(124)]}},
    )
    provider = M.CommonsMusicProvider(fetch=fetch)
    first = provider.search("fixture", limit=2)
    assert len(first.items) == 1 and first.next_cursor
    second = provider.search("fixture", cursor=first.next_cursor, limit=2)
    params = parse_qs(urlsplit(fetch.calls[1][0]).query)
    assert {key: params[key][0] for key in continuation} == {key: str(value) for key, value in continuation.items()}
    assert second.items[0].item_id == "124" and not second.next_cursor
    with pytest.raises(M.MusicProviderError, match="不属于"):
        provider.search("different", cursor=first.next_cursor, limit=2)
    assert len(fetch.calls) == 2


def test_commons_does_not_allow_continuation_to_replace_request_parameters():
    fetch = Fetch({"batchcomplete": True, "query": {"pages": []}, "continue": {"action": "delete", "gsroffset": 1}})
    result = M.CommonsMusicProvider(fetch=fetch).search("fixture")
    assert result.truncated and result.warnings and not result.next_cursor
    assert parse_qs(urlsplit(fetch.calls[0][0]).query)["action"] == ["query"]


def test_commons_generator_relevance_index_is_not_json_page_serialization_order():
    first, second = commons_page(123), commons_page(124)
    first["index"], second["index"] = 2, 1
    result = M.CommonsMusicProvider(fetch=Fetch({"query": {"pages": [first, second]}})).search("fixture")
    assert [item.item_id for item in result.items] == ["124", "123"]


def test_commons_timestamp_plus_long_filename_continuation_is_preserved():
    continuation = {"continue": "gsroffset|iicontinue", "gsroffset": 2, "iicontinue": "2026-01-01|" + "a" * 270}
    fetch = Fetch({"query": {"pages": []}, "continue": continuation}, {"batchcomplete": True})
    provider = M.CommonsMusicProvider(fetch=fetch)
    page = provider.search("fixture")
    provider.search("fixture", cursor=page.next_cursor)
    assert parse_qs(urlsplit(fetch.calls[-1][0]).query)["iicontinue"] == [continuation["iicontinue"]]


@pytest.mark.parametrize(
    "mutation",
    [
        lambda page: page.update(filehidden=""),
        lambda page: page["imageinfo"][0].update(filehidden=""),
        lambda page: page["imageinfo"][0].update(suppressed=""),
        lambda page: page["imageinfo"][0].pop("url"),
    ],
)
def test_commons_hidden_or_missing_file_never_becomes_a_page_download(mutation):
    page = commons_page()
    mutation(page)
    provider = M.CommonsMusicProvider(fetch=Fetch({"query": {"pages": [page]}}))
    (option,) = provider.detail(commons_item(provider))
    assert not option.downloadable and option.url == "" and option.availability == "unavailable"


def test_commons_detail_keeps_signed_url_stable_option_identity_and_advertised_quality():
    first, second = commons_page(), commons_page(url="https://upload.wikimedia.org/a.flac?signature=changed")
    provider = M.CommonsMusicProvider(fetch=Fetch({"query": {"pages": [first]}}, {"query": {"pages": [second]}}))
    (a,) = provider.detail(commons_item(provider))
    (b,) = provider.detail(commons_item(provider))
    assert a.downloadable and a.url.endswith("signature=fixture")
    assert a.option_id == b.option_id and a.url != b.url
    assert a.recording_id == "123"
    assert a.quality.lossless is True and a.quality.verified is False
    assert a.quality.sample_rate is None and a.quality.bit_depth is None and a.quality.bitrate is None
    assert "母带历史未知" in a.note


def test_commons_metadata_numbers_are_claims_and_wave_container_is_not_lossless():
    page = commons_page(mime="audio/wav")
    page["imageinfo"][0]["metadata"] = [
        {"name": "sample_rate", "value": "48000"},
        {"name": "bits_per_sample", "value": "24"},
        {"name": "channels", "value": 2},
    ]
    provider = M.CommonsMusicProvider(fetch=Fetch({"query": {"pages": [page]}}))
    (option,) = provider.detail(commons_item(provider))
    assert option.quality.sample_rate == 48000 and option.quality.bit_depth == 24 and option.quality.channels == 2
    assert option.quality.lossless is None and option.quality.codec == "" and not option.quality.verified


def test_plain_text_metadata_cannot_reappear_as_automatic_rich_text():
    page = commons_page()
    page["imageinfo"][0]["extmetadata"]["Artist"]["value"] = "<script>secret()</script>&lt;b&gt;Artist&lt;/b&gt;"
    result = M.CommonsMusicProvider(fetch=Fetch({"query": {"pages": [page]}})).search("fixture")
    artist = result.items[0].creators[0]
    assert "secret" not in artist and "<" not in artist and "Artist" in artist


@pytest.mark.parametrize(
    "response",
    [
        MetadataResponse("https://commons.wikimedia.org/w/api.php", b"<html>login</html>", "text/html"),
        MetadataResponse("http://commons.wikimedia.org/w/api.php", b"{}", "application/json"),
        MetadataResponse("https://other.example.invalid/", b"{}", "application/json"),
        MetadataResponse("https://commons.wikimedia.org/w/api.php", b"[1,2]", "application/json"),
        MetadataResponse("https://commons.wikimedia.org/w/api.php", b"{broken}", "application/json"),
        MetadataResponse("https://commons.wikimedia.org/w/api.php", b"{}", "application/json", body_truncated=True),
        {"error": {"code": "maxlag", "info": "fixture"}},
        {"unexpected": "object"},
    ],
)
def test_commons_metadata_errors_are_not_empty_success(response):
    with pytest.raises(M.MusicProviderError):
        M.CommonsMusicProvider(fetch=Fetch(response)).search("fixture")


def test_metadata_body_and_tree_limits_are_real():
    response = MetadataResponse(
        "https://commons.wikimedia.org/w/api.php", b" " * (M.MAX_BODY_BYTES + 1), "application/json"
    )
    with pytest.raises(M.MusicProviderError, match="大小"):
        M.CommonsMusicProvider(fetch=Fetch(response)).search("fixture")
    deep = value = {}
    for _ in range(30):
        value["child"] = {}
        value = value["child"]
    with pytest.raises(M.MusicProviderError, match="复杂"):
        M.CommonsMusicProvider(fetch=Fetch(deep)).search("fixture")


@pytest.mark.parametrize("provider_class", [M.CommonsMusicProvider, M.ArchiveMusicProvider])
def test_cancelled_search_never_starts_request(provider_class):
    fetch = Fetch()
    with pytest.raises(MediaCancelled):
        provider_class(fetch=fetch).search("fixture", cancel=lambda: True)
    assert fetch.calls == []


@pytest.mark.parametrize("provider_class", [M.CommonsMusicProvider, M.ArchiveMusicProvider])
@pytest.mark.parametrize("query,limit", [("", 25), ("x" * 513, 25), ("\x00bad", 25), ("x", True), ("x", 0)])
def test_invalid_search_input_is_rejected_before_network(provider_class, query, limit):
    fetch = Fetch()
    with pytest.raises(M.MusicProviderError):
        provider_class(fetch=fetch).search(query, limit=limit)
    assert fetch.calls == []


def test_archive_search_has_stable_ids_literal_query_and_real_total_paging():
    first = {
        "response": {
            "numFound": 3,
            "docs": [dict(identifier="fixture-album", title="Fixture", creator=["A", "B"], format=["Flac", "VBR MP3"])],
        }
    }
    fetch = Fetch(first, {"response": {"numFound": 3, "docs": []}})
    provider = M.ArchiveMusicProvider(fetch=fetch)
    query = 'title" OR mediatype:movies \\测试'
    page = provider.search(query, limit=2)
    params = parse_qs(urlsplit(fetch.calls[0][0]).query)
    source_query = params["q"][0]
    assert source_query.startswith('mediatype:audio AND (title:("title\\" OR mediatype:movies ')
    assert " OR creator:(" in source_query and " OR identifier:(" in source_query
    assert "format:Flac" in source_query and 'format:"Apple Lossless Audio"' in source_query
    assert params["page"] == ["1"] and params["rows"] == ["2"]
    assert "identifier" in params["fl[]"] and "licenseurl" in params["fl[]"]
    assert page.items[0].creators == ("A", "B") and page.next_cursor
    provider.search(query, cursor=page.next_cursor, limit=2)
    assert parse_qs(urlsplit(fetch.calls[1][0]).query)["page"] == ["2"]


def test_archive_missing_total_warns_instead_of_inventing_more_pages():
    result = M.ArchiveMusicProvider(fetch=Fetch({"response": {"docs": []}})).search("fixture")
    assert result.truncated and result.warnings and not result.next_cursor


@pytest.mark.parametrize("flag", [True, "true", "1", "", "unknown", None, [], ["true"], 0.0])
def test_archive_access_conditions_cannot_publish_anonymous_download(flag):
    provider = M.ArchiveMusicProvider(fetch=Fetch(archive_data([audio_file()], nodownload=flag)))
    (option,) = provider.detail(archive_item(provider))
    assert option.availability == "needs_auth" and not option.url and not option.downloadable


@pytest.mark.parametrize("flag", [False, 0, "false", "0", "no", ["false"]])
def test_archive_explicit_false_access_flag_is_not_truthy_string_bug(flag):
    provider = M.ArchiveMusicProvider(fetch=Fetch(archive_data([audio_file()], nodownload=flag)))
    (option,) = provider.detail(archive_item(provider))
    assert option.availability == "public" and option.downloadable


@pytest.mark.parametrize(
    "name",
    [
        "../track.flac",
        "/track.flac",
        "a//track.flac",
        "a/./track.flac",
        "a\\track.flac",
        "%2e%2e/track.flac",
        "%252e%252e/track.flac",
        "a%2Ftrack.flac",
        "a\x00.flac",
    ],
)
def test_archive_path_traversal_or_ambiguous_names_are_not_download_options(name):
    provider = M.ArchiveMusicProvider(fetch=Fetch(archive_data([audio_file(name)])))
    (option,) = provider.detail(archive_item(provider))
    assert not option.downloadable and not option.url


def test_archive_file_url_uses_fixed_origin_encoded_components_not_server_nodes():
    data = archive_data([audio_file("disc 1/乐曲?.flac")], d1="not-a-public-origin.invalid", dir="/private")
    provider = M.ArchiveMusicProvider(fetch=Fetch(data))
    (option,) = provider.detail(archive_item(provider))
    assert option.url == "https://archive.org/download/fixture-album/disc%201/%E4%B9%90%E6%9B%B2%3F.flac"
    assert not urlsplit(option.url).query and option.quality.lossless and not option.quality.verified
    assert option.is_original


def test_archive_derivatives_group_only_by_explicit_original_relationship():
    files = [
        audio_file("track-one.flac"),
        audio_file("track-two.flac"),
        dict(name="track-one.mp3", format="VBR MP3", source="derivative", original="track-one.flac"),
        dict(name="track-one.wav", format="Wave", source="original"),
        dict(name="orphan.mp3", format="VBR MP3", source="derivative", original="absent.flac"),
    ]
    provider = M.ArchiveMusicProvider(fetch=Fetch(archive_data(files)))
    options = provider.detail(archive_item(provider))
    by_title = {row.title: row for row in options}
    assert by_title["track-one.flac"].recording_id == by_title["track-one.mp3"].recording_id
    assert (
        len(
            {
                by_title[name].recording_id
                for name in ("track-one.flac", "track-two.flac", "track-one.wav", "orphan.mp3")
            }
        )
        == 4
    )
    assert by_title["track-one.wav"].quality.lossless is None
    assert not by_title["track-one.mp3"].is_original and by_title["track-one.mp3"].quality.lossless is False


def test_archive_cyclic_recording_claims_do_not_merge_tracks():
    files = [
        dict(name="one.mp3", format="VBR MP3", source="derivative", original="two.mp3"),
        dict(name="two.mp3", format="VBR MP3", source="derivative", original="one.mp3"),
    ]
    provider = M.ArchiveMusicProvider(fetch=Fetch(archive_data(files)))
    a, b = provider.detail(archive_item(provider))
    assert a.recording_id != b.recording_id


def test_archive_preview_drm_private_and_unknown_quality_stay_explicit():
    files = [
        audio_file("preview.flac", preview_only="true"),
        audio_file("private.flac", private="true"),
        audio_file("drm.flac", encrypted="true"),
        dict(name="unknown.flac", source="original"),
    ]
    provider = M.ArchiveMusicProvider(fetch=Fetch(archive_data(files)))
    preview, private, drm, unknown = provider.detail(archive_item(provider))
    assert preview.availability == "preview" and not preview.downloadable
    assert private.availability == "needs_auth" and not private.url
    assert drm.availability == "protected" and drm.drm and not drm.url
    assert unknown.quality.lossless is None and unknown.quality.codec == "" and not unknown.quality.verified


def test_archive_limits_expose_truncation_and_option_ids_survive_response_reordering(monkeypatch):
    monkeypatch.setattr(M, "MAX_OPTIONS", 3)
    files = [audio_file("one.flac"), audio_file("two.flac"), audio_file("three.flac"), audio_file("four.flac")]
    reordered = [files[1], files[3], files[0], files[2]]
    provider = M.ArchiveMusicProvider(fetch=Fetch(archive_data(files), archive_data(reordered)))
    a = provider.detail(archive_item(provider))
    b = provider.detail(archive_item(provider))
    assert a[-1].option_id == b[-1].option_id == "truncated" and not a[-1].downloadable
    assert len(a) == len(b) == 3
    shared = {row.title: row.option_id for row in a[:-1]}.keys() & {row.title: row.option_id for row in b[:-1]}.keys()
    assert shared == {"two.flac"}
    for name in shared:
        assert (
            next(row for row in a if row.title == name).option_id
            == next(row for row in b if row.title == name).option_id
        )


def test_archive_rejects_wrong_selected_identity_and_payload_identity():
    provider = M.ArchiveMusicProvider(fetch=Fetch())
    with pytest.raises(M.MusicProviderError):
        provider.detail(archive_item(provider, "../other"))
    assert not provider._fetch.calls
    data = archive_data([audio_file()])
    data["metadata"]["identifier"] = "other-item"
    provider = M.ArchiveMusicProvider(fetch=Fetch(data))
    with pytest.raises(M.MusicProviderError, match="身份"):
        provider.detail(archive_item(provider))


def test_source_quality_never_infers_flac_from_substring_or_pcm_from_wave():
    assert M._metadata_quality("notflac").lossless is None
    assert M._metadata_quality("WAVE").lossless is None
    assert M._metadata_quality("ALAC").lossless is True
    assert M._metadata_quality("WavPack hybrid").lossless is None
    assert M._metadata_quality("pcm_mulaw").lossless is None


def test_commons_retains_plain_text_api_warning_without_claiming_full_results():
    value = {
        "batchcomplete": True,
        "warnings": {"main": {"*": "<b>Partial</b> response"}},
        "query": {"pages": [commons_page()]},
    }
    result = M.CommonsMusicProvider(fetch=Fetch(value)).search("fixture")
    assert result.truncated and len(result.items) == 1
    assert result.warnings == ("来源说明：Partial response",)


def test_archive_explicit_non_audio_format_does_not_become_a_track_by_filename():
    provider = M.ArchiveMusicProvider(fetch=Fetch(archive_data([dict(name="image.flac", format="JPEG")])))
    (option,) = provider.detail(archive_item(provider))
    assert not option.downloadable and not option.url


def test_archive_duplicate_conflicting_file_declarations_are_not_published():
    files = [audio_file("one.flac"), audio_file("one.flac", private=True)]
    provider = M.ArchiveMusicProvider(fetch=Fetch(archive_data(files)))
    options = provider.detail(archive_item(provider))
    assert all(not option.downloadable for option in options)
    assert any("重复" in option.note for option in options)


@pytest.mark.parametrize("body", [b'{"nodownload":true,"nodownload":false}', b'{"query":NaN}'])
def test_nonstandard_or_duplicate_json_metadata_is_not_silently_overwritten(body):
    response = MetadataResponse("https://commons.wikimedia.org/w/api.php", body, "application/json")
    with pytest.raises(M.MusicProviderError):
        M.CommonsMusicProvider(fetch=Fetch(response)).search("fixture")


def test_invalid_unicode_in_source_title_is_safe_text_and_not_a_provider_crash():
    page = commons_page()
    page["title"] = "File:bad\ud800.flac"
    result = M.CommonsMusicProvider(fetch=Fetch({"query": {"pages": [page]}})).search("fixture")
    assert result.items and "\ud800" not in result.items[0].title
    provider = M.ArchiveMusicProvider(fetch=Fetch(archive_data([audio_file("bad\ud800.flac")])))
    (option,) = provider.detail(archive_item(provider))
    assert not option.downloadable


def test_archive_integer_year_is_preserved_as_reported_metadata():
    value = {"response": {"numFound": 1, "docs": [dict(identifier="fixture-album", title="Fixture", year=2024)]}}
    result = M.ArchiveMusicProvider(fetch=Fetch(value)).search("fixture")
    assert result.items[0].year == "2024"


def test_recording_chain_requires_explicit_derivative_not_missing_source_or_guess():
    files = [
        audio_file("root.flac"),
        dict(name="unknown.flac", format="Flac", original="root.flac"),
        dict(name="odd.flac", format="Flac", source="unknown", original="root.flac"),
    ]
    provider = M.ArchiveMusicProvider(fetch=Fetch(archive_data(files)))
    options = provider.detail(archive_item(provider))
    assert len({option.recording_id for option in options}) == 3


def test_long_unicode_metadata_respects_shared_byte_limits_without_crash():
    page = commons_page()
    page["imageinfo"][0]["extmetadata"]["Artist"]["value"] = "测试" * 2000
    page["imageinfo"][0]["extmetadata"]["LicenseShortName"]["value"] = "测试" * 2000
    page["imageinfo"][0]["extmetadata"]["LicenseUrl"]["value"] = "文字" * 2000
    result = M.CommonsMusicProvider(fetch=Fetch({"query": {"pages": [page]}})).search("fixture")
    assert len(result.items[0].creators[0].encode("utf-8")) <= 512
    assert len(result.items[0].license.encode("utf-8")) <= 2048


def test_exact_option_limit_does_not_invent_a_truncated_marker(monkeypatch):
    monkeypatch.setattr(M, "MAX_OPTIONS", 2)
    provider = M.ArchiveMusicProvider(fetch=Fetch(archive_data([audio_file("one.flac"), audio_file("two.flac")])))
    options = provider.detail(archive_item(provider))
    assert len(options) == 2 and all(option.downloadable for option in options)


@pytest.mark.parametrize(
    "source_format,name,container,lossless",
    [
        ("VBR MP3", "song.mp3", "MP3", False),
        ("128Kbps MP3", "song.mp3", "MP3", False),
        ("Ogg Vorbis", "song.ogg", "OGG", False),
        ("MPEG4 Audio", "song.m4a", "M4A", None),
        ("MPEG-4 Audio", "song.m4a", "M4A", None),
        ("Apple Lossless Audio", "song.m4a", "M4A", True),
        ("WAVE", "song.wave", "WAV", None),
        ("AIFF", "song.aif", "AIFF", None),
        ("Flac", "song.flac", "FLAC", True),
    ],
)
def test_real_archive_format_labels_become_supported_admission_containers(source_format, name, container, lossless):
    from cozone.core.collection_admission import create_collection_spec

    provider = M.ArchiveMusicProvider(
        fetch=Fetch(archive_data([dict(name=name, format=source_format, source="original")]))
    )
    item = archive_item(provider)
    (option,) = provider.detail(item)
    assert option.format == container and option.quality.label == source_format
    assert option.quality.lossless is lossless and not option.quality.verified
    spec = create_collection_spec(item, option, "C:/fixture-not-created", selected=True, lossless_only=False)
    assert spec.options.media["collection"]["format"] == container.lower()


def test_archive_source_declared_lossless_first_keeps_relevance_within_class_and_excludes_images():
    docs = [
        dict(identifier="mp3", title="Bach MP3", format=["VBR MP3"]),
        dict(identifier="flac", title="Bach FLAC", format=["Flac", "JPEG"]),
        dict(identifier="alac", title="Bach ALAC", format=["Apple Lossless Audio"]),
        dict(identifier="images", title="Bach image-only record", format=["JPEG", "PNG"]),
        dict(identifier="wav", title="Bach WAVE", format=["WAVE"]),
    ]
    provider = M.ArchiveMusicProvider(fetch=Fetch({"response": {"numFound": 5, "docs": docs}}))
    result = provider.search("Bach")
    assert [item.item_id for item in result.items] == ["flac", "alac", "mp3", "wav"]
    assert not result.next_cursor


def test_long_unicode_archive_query_fails_explicitly_before_overlong_request():
    fetch = Fetch()
    with pytest.raises(M.MusicProviderError, match="缩短"):
        M.ArchiveMusicProvider(fetch=fetch).search("曲" * 512)
    assert fetch.calls == []


def test_unsupported_mp2_is_not_advertised_as_an_admissible_mp3():
    provider = M.ArchiveMusicProvider(fetch=Fetch(archive_data([dict(name="song.mp2", format="MPEG Audio")])))
    (option,) = provider.detail(archive_item(provider))
    assert not option.downloadable


@pytest.mark.parametrize(
    "provider_class,item_factory", [(M.CommonsMusicProvider, commons_item), (M.ArchiveMusicProvider, archive_item)]
)
def test_redacted_diagnostic_item_is_not_an_operational_detail_request(provider_class, item_factory):
    fetch = Fetch()
    provider = provider_class(fetch=fetch)
    with pytest.raises(M.MusicProviderError):
        provider.detail(replace(item_factory(provider), redacted=True))
    assert not fetch.calls


def test_default_fetch_is_the_guarded_wrapper_and_tls_failures_propagate(monkeypatch):
    calls = []

    def guarded(url, **kwargs):
        calls.append(url)
        raise RuntimeError("TLS verification failed")

    monkeypatch.setattr(M, "fetch_document", guarded)
    with pytest.raises(RuntimeError, match="TLS"):
        M.ArchiveMusicProvider().search("fixture")
    assert len(calls) == 1 and calls[0].startswith("https://archive.org/advancedsearch.php?")
