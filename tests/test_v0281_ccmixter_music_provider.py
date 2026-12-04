"""Documented lean ccHost rows and separately probed full-file offers."""
from dataclasses import replace
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from cozone.core import ccmixter_music_provider as M
from cozone.core.aggregation_models import select_best_option
from cozone.core.media_transport import MetadataResponse, ResponseInfo, MediaCancelled, MediaTransportError


PAGE = "https://ccmixter.org/files/fixture/123"
MP3 = "https://ccmixter.org/content/fixture/full.mp3"
FLAC = "https://ccmixter.org/content/fixture/full.flac"


def file_row(file_id=7, fmt="mp3", **changes):
    row = dict(file_id=file_id, file_upload=123, file_name="full." + fmt, file_nicname="Mixed song",
               file_format_info={"media-type": "audio", "format-name": "audio-" + fmt + "-" + fmt,
                                 "default-ext": fmt, "mime_type": "audio/mpeg", "ps": "2:36", "br": "192kbps"},
               file_extra={}, file_is_remote=0, download_url=MP3 if fmt == "mp3" else FLAC,
               file_rawsize=12345)
    row.update(changes)
    return row


def detail(*files, **changes):
    row = dict(upload_id=123, upload_name="Fixture complete mix", user_name="fixture", user_real_name="Fixture Artist",
               file_page_url=PAGE, upload_published=1, license_name="Attribution (3.0)",
               license_url="http://creativecommons.org/licenses/by/3.0/", files=list(files or [file_row()]))
    row.update(changes)
    return [row]


class Fetch:
    def __init__(self, results):
        self.results, self.calls = results, []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        value = self.results(parse_qs(urlsplit(url).query))
        if isinstance(value, MetadataResponse):
            return value
        return MetadataResponse(url, json.dumps(value).encode(), "text/plain")


class Probe:
    def __init__(self, result=None):
        self.calls = []
        self.result = result

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result or ResponseInfo(url, "audio/mpeg", 12345, prefix=b"fLaC" if url == FLAC else b"ID3abc")


def provider(rows=None, probe=None):
    fetch = Fetch(lambda params: rows if params["dataview"] == ["info_avatar"] and rows is not None else
                  detail() if params["dataview"] == ["info_avatar"] else
                  [{"file_page_url": PAGE, "upload_name": "Fixture complete mix"}])
    return M.CcMixterMusicProvider(fetch, probe=probe or Probe()), fetch


def test_construction_is_inert_and_does_not_load_accounts(monkeypatch):
    monkeypatch.setattr(M, "fetch_document", lambda *_a, **_k: pytest.fail("network"))
    monkeypatch.setattr(M, "probe_media", lambda *_a, **_k: pytest.fail("probe"))
    assert M.CcMixterMusicProvider().info.id == "ccmixter_music"
    with pytest.raises(M.MusicProviderError):
        M.CcMixterMusicProvider(fetch=object())


def test_search_uses_small_rows_and_proven_one_extra_row_for_real_pagination():
    rows = [{"file_page_url": f"https://ccmixter.org/files/fixture/{n}", "upload_name": f"Mix {n}"} for n in range(1, 5)]
    fetch = Fetch(lambda _params: rows)
    p = M.CcMixterMusicProvider(fetch, probe=Probe())
    page = p.search("peace", limit=3, proxy="http://127.0.0.1:8080")
    assert len(page.items) == 3 and page.next_cursor
    params = parse_qs(urlsplit(fetch.calls[0][0]).query)
    assert params["dataview"] == ["links"] and params["limit"] == ["4"] and params["search"] == ["peace"]
    assert fetch.calls[0][1]["proxy"] == "http://127.0.0.1:8080"
    with pytest.raises(M.MusicProviderError, match="分页"):
        p.search("other", limit=3, cursor=page.next_cursor)


def test_search_caps_source_page_without_hidden_followup_requests():
    p, fetch = provider()
    page = p.search("Fixture", limit=50)
    assert len(fetch.calls) == 1 and parse_qs(urlsplit(fetch.calls[0][0]).query)["limit"] == ["5"]
    assert "4" in page.warnings[0]


def test_search_rejects_wrong_origin_or_encoded_path_ids():
    fetch = Fetch(lambda _p: [{"file_page_url": "https://evil.invalid/files/fixture/123", "upload_name": "Evil"},
                              {"file_page_url": "https://ccmixter.org/files/../123", "upload_name": "Unsafe"},
                              {"file_page_url": PAGE, "upload_name": "Good"}])
    page = M.CcMixterMusicProvider(fetch, probe=Probe()).search("a")
    assert [item.item_id for item in page.items] == ["123"]


def test_full_file_requires_actual_probe_keeps_each_license_and_is_not_lossless():
    probe = Probe()
    p, fetch = provider(probe=probe)
    item = p.search("Fixture").items[0]
    option, = p.detail(item, proxy=None)
    assert option.downloadable and option.url == MP3 and option.quality.lossless is False
    assert option.quality.verified is False and option.quality.bitrate == 192000
    assert option.license == "Attribution (3.0) · http://creativecommons.org/licenses/by/3.0/"
    assert "Fixture Artist" in option.note and probe.calls[0][1]["referer"] == PAGE
    assert select_best_option([option], lossless_only=True) is None
    assert select_best_option([option], lossless_only=False) == option
    assert parse_qs(urlsplit(fetch.calls[1][0]).query)["dataview"] == ["info_avatar"]


@pytest.mark.parametrize("mutate", [dict(file_upload=999), dict(file_is_remote=1),
                                      dict(download_url="https://evil.invalid/full.mp3"),
                                      dict(download_url="https://ccmixter.org/content/%2e%2e/full.mp3"),
                                      dict(file_extra={"type": "samples"}), dict(file_nicname="Preview audio"),
                                      dict(file_format_info={"media-type": "archive", "default-ext": "zip"})])
def test_stems_samples_archives_remote_and_mismatched_files_never_become_full_music(mutate):
    probe = Probe()
    p, _ = provider(detail(file_row(**mutate)), probe)
    item = p.search("Fixture").items[0]
    assert p.detail(item) == () and not probe.calls


def test_upload_sample_tag_does_not_discard_the_individually_identified_mixed_song():
    rows = detail(file_row(file_extra={"type": "rough_mix"}),
                  file_row(8, file_extra={"type": "samples"}), upload_tags="remix,sample,mp3,zip")
    p, _ = provider(rows)
    assert [o.option_id for o in p.detail(p.search("Fixture").items[0])] == ["7"]


@pytest.mark.parametrize("probe", [ResponseInfo(MP3, "text/html", 10, prefix=b"<html>"),
                                     ResponseInfo(MP3, "audio/mpeg", 9, prefix=b"ID3abc"),
                                     ResponseInfo("https://evil.invalid/f.mp3", "audio/mpeg", 12345, prefix=b"ID3abc"),
                                     MediaTransportError("HTTP 403")])
def test_unavailable_payload_stays_visible_but_cannot_be_selected_as_public(probe):
    p, _ = provider(probe=Probe(probe))
    option, = p.detail(p.search("Fixture").items[0])
    assert not option.downloadable and option.availability == "unavailable"
    assert "不可访问" in option.note


def test_cancellation_from_file_probe_is_not_hidden_as_bad_file():
    p, _ = provider(probe=Probe(MediaCancelled("cancel")))
    with pytest.raises(MediaCancelled):
        p.detail(p.search("Fixture").items[0])


def test_cancellation_before_network_and_invalid_timeouts_make_no_request():
    p, fetch = provider()
    with pytest.raises(MediaCancelled):
        p.search("Fixture", cancel=lambda: True)
    for timeout in (True, 0, float("inf"), "25"):
        with pytest.raises(M.MusicProviderError):
            p.search("Fixture", timeout=timeout)
    assert not fetch.calls


def test_detail_does_not_trust_wrong_item_identity_or_supplied_download_url():
    p, _ = provider()
    item = p.search("Fixture").items[0]
    assert p.detail(replace(item, source_url="https://evil.invalid/"))[0].source_url == PAGE
    with pytest.raises(M.MusicProviderError):
        p.detail(replace(item, redacted=True))
    p, _ = provider(detail(upload_id=999))
    with pytest.raises(M.MusicProviderError, match="不一致"):
        p.detail(item)


def test_flac_source_claim_is_explicit_and_not_a_verified_payload():
    p, _ = provider(detail(file_row(7), file_row(8, "flac", file_extra={"type": "multiple_formats"})))
    options = p.detail(p.search("Fixture").items[0])
    assert options[1].quality.lossless is True and options[1].quality.verified is False
    assert options[0].recording_id == options[1].recording_id == "123"
    assert select_best_option(options, lossless_only=True) == options[1]


def test_wrong_response_is_not_returned_as_empty_catalogue():
    for response in (MetadataResponse("https://evil.invalid", b"[]", "text/plain"),
                     MetadataResponse(M.API, b"[]", "text/plain", body_truncated=True),
                     MetadataResponse(M.API, b"<html>login</html>", "text/html")):
        p = M.CcMixterMusicProvider(Fetch(lambda _p: response), probe=Probe())
        with pytest.raises(M.MusicProviderError):
            p.search("Fixture")


def test_contradictory_duplicate_file_identity_cannot_reach_the_task_queue():
    p, _ = provider(detail(file_row(7), file_row(7, "flac")))
    item = p.search("Fixture").items[0]
    with pytest.raises(M.MusicProviderError, match="重复"):
        p.detail(item)


@pytest.mark.parametrize("bad_format", [[], {}])
def test_wrong_json_format_type_does_not_hide_a_later_healthy_audio_file(bad_format):
    bad = file_row(6, file_format_info={"media-type": "audio", "default-ext": bad_format})
    p, _ = provider(detail(bad, file_row(7)))
    options = p.detail(p.search("Fixture").items[0])
    assert [o.option_id for o in options] == ["7"] and options[0].downloadable
