"""Published catalogue-shape oracles; real file transfer is separate live evidence."""
from dataclasses import replace
import json

import pytest

from cozone.core import incompetech_music_provider as M
from cozone.core.aggregation_models import CatalogItem, select_best_option
from cozone.core.collection_admission import create_collection_spec
from cozone.core.media_transport import MetadataResponse, MediaCancelled


def track(index=1, **changes):
    row = dict(title=f"Fixture Music {index}", filename=f"Fixture Music {index}.mp3", length="00:02:03",
               instruments="piano", genre="1", bpm="120", description="Complete recording",
               feel="bright", uploaded="2026-01-01", isrc=f"USUAN260{index:04d}")
    row.update(changes)
    return row


def response(rows=None, **changes):
    return MetadataResponse(**dict(dict(url=M.CATALOG_URL, body=json.dumps(rows if rows is not None else [track()]).encode(),
                                            content_type="application/json"), **changes))


class Fetch:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        result = self.responses.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


def test_constructor_is_inert_and_does_not_accept_credentials(monkeypatch):
    monkeypatch.setattr(M, "fetch_document", lambda *_a, **_k: pytest.fail("network during construction"))
    assert M.IncompetechMusicProvider().info.id == "incompetech_music"
    with pytest.raises(M.MusicProviderError):
        M.IncompetechMusicProvider(token="secret")
    with pytest.raises(M.MusicProviderError):
        M.IncompetechMusicProvider(fetch=object())


def test_complete_lossy_offer_keeps_credit_and_uses_fixed_publisher_directory(tmp_path):
    fetch = Fetch(response())
    provider = M.IncompetechMusicProvider(fetch)
    page = provider.search("Fixture", limit=10, proxy="http://127.0.0.1:8080")
    item = page.items[0]
    option, = provider.detail(item)
    assert option.downloadable and option.format == "mp3" and option.mime == "audio/mpeg"
    assert option.url == M.MP3_ROOT + "Fixture%20Music%201.mp3"
    assert item.duration == 123 and item.creators == ("Kevin MacLeod",)
    assert "署名" in page.warnings[0] and "CC BY 4.0" in option.license
    assert option.quality.lossless is False and option.quality.verified is False
    assert select_best_option([option], lossless_only=True) is None
    assert select_best_option([option], lossless_only=False) == option
    spec = create_collection_spec(item, option, str(tmp_path), selected=True, lossless_only=False)
    assert spec.cookies is None and spec.options.media["collection"]["format"] == "mp3"
    assert fetch.calls[0][1]["proxy"] == "http://127.0.0.1:8080"
    assert len(fetch.calls) == 1, "same provider cache must serve selected detail without another request"


def test_catalogue_searches_title_composer_and_description_without_losing_pagination():
    fetch = Fetch(response([track(1), track(2), track(3)]))
    provider = M.IncompetechMusicProvider(fetch)
    first = provider.search("Kevin piano", limit=2)
    assert len(first.items) == 2 and first.next_cursor
    second = provider.search("Kevin piano", limit=2, cursor=first.next_cursor)
    assert [item.item_id for item in second.items] == ["USUAN2600003"] and not second.next_cursor
    with pytest.raises(M.MusicProviderError, match="分页"):
        provider.search("other query", limit=2, cursor=first.next_cursor)
    with pytest.raises(M.MusicProviderError, match="分页"):
        provider.search("Kevin piano", limit=1, cursor=first.next_cursor)


@pytest.mark.parametrize("filename", ["../escape.mp3", "%2e%2e%2fescape.mp3", "a\\escape.mp3", "https://evil.invalid/a.mp3",
                                       "x.mp3?token=secret", "%252e%252e%252ffile.mp3", ".mp3", "a.wav"])
def test_catalogue_cannot_supply_paths_or_unsigned_other_origins(filename):
    provider = M.IncompetechMusicProvider(Fetch(response([track(filename=filename)])))
    with pytest.raises(M.MusicProviderError, match="可识别"):
        provider.search("Fixture")


def test_real_publisher_encoded_apostrophe_is_canonicalized_once():
    provider = M.IncompetechMusicProvider(Fetch(response([track(filename="Joey%27s Formal Waltz.mp3")])))
    item = provider.search("Fixture").items[0]
    assert provider.detail(item)[0].url == M.MP3_ROOT + "Joey%27s%20Formal%20Waltz.mp3"


@pytest.mark.parametrize("changes", [dict(url="https://evil.invalid/catalog.json"), dict(status=403),
                                     dict(body_truncated=True), dict(content_type="text/html"),
                                     dict(url=M.CATALOG_URL + "?token=secret"), dict(url="http://incompetech.com/music/royalty-free/pieces.json")])
def test_real_catalogue_request_rejects_wrong_response_contract(changes):
    provider = M.IncompetechMusicProvider(Fetch(response(**changes)))
    with pytest.raises(M.MusicProviderError):
        provider.search("Fixture")


def test_duplicate_stable_recording_ids_do_not_choose_an_arbitrary_file():
    provider = M.IncompetechMusicProvider(Fetch(response([track(), track(filename="other.mp3")])))
    with pytest.raises(M.MusicProviderError, match="重复"):
        provider.search("Fixture")


def test_detail_requires_current_catalogue_membership_not_caller_url_or_title():
    provider = M.IncompetechMusicProvider(Fetch(response()))
    item = provider.search("Fixture").items[0]
    forged = replace(item, title="forged", source_url="https://evil.invalid/other")
    assert provider.detail(forged)[0].url.startswith(M.MP3_ROOT)
    with pytest.raises(M.MusicProviderError):
        provider.detail(replace(item, provider_id="other_source"))
    with pytest.raises(M.MusicProviderError):
        provider.detail(replace(item, redacted=True))
    with pytest.raises(M.MusicProviderError, match="不在"):
        provider.detail(replace(item, item_id="USUAN2600999"))


def test_cache_expiry_refetches_and_removed_tracks_cannot_reuse_stale_download(monkeypatch):
    fetch = Fetch(response(), response([]))
    provider = M.IncompetechMusicProvider(fetch)
    item = provider.search("Fixture").items[0]
    provider._cache_at -= M.CACHE_SECONDS + 1
    with pytest.raises(M.MusicProviderError, match="不在"):
        provider.detail(item)
    assert len(fetch.calls) == 2


def test_cancel_before_and_after_network_is_not_an_empty_success():
    fetch = Fetch(response())
    provider = M.IncompetechMusicProvider(fetch)
    with pytest.raises(MediaCancelled):
        provider.search("Fixture", cancel=lambda: True)
    assert not fetch.calls
    values = iter((False, True))
    with pytest.raises(MediaCancelled):
        provider.search("Fixture", cancel=lambda: next(values))
    assert len(fetch.calls) == 1 and provider._cache is None


@pytest.mark.parametrize("timeout", [True, 0, float("nan"), float("inf"), "25"])
def test_invalid_timeouts_are_rejected_before_requests(timeout):
    fetch = Fetch(response())
    with pytest.raises(M.MusicProviderError):
        M.IncompetechMusicProvider(fetch).search("Fixture", timeout=timeout)
    assert not fetch.calls


def test_empty_catalogue_and_no_matches_do_not_invent_items():
    assert not M.IncompetechMusicProvider(Fetch(response([]))).search("Fixture").items
    provider = M.IncompetechMusicProvider(Fetch(response()))
    assert not provider.search("不存在的音乐").items
    assert provider.search("Fixture").items


def test_invalid_json_and_excessive_catalogue_do_not_cache_partial_results(monkeypatch):
    for raw in (b'{"a":1,"a":2}', b'[NaN]', b'{}', b'not json'):
        provider = M.IncompetechMusicProvider(Fetch(response(body=raw)))
        with pytest.raises(M.MusicProviderError):
            provider.search("Fixture")
        assert provider._cache is None
    monkeypatch.setattr(M, "MAX_TRACKS", 1)
    with pytest.raises(M.MusicProviderError):
        M.IncompetechMusicProvider(Fetch(response([track(1), track(2)]))).search("Fixture")
