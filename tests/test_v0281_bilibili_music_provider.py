import copy
import json
from types import SimpleNamespace

import pytest

from cozone.core.aggregation_models import CatalogItem
from cozone.core.bilibili_music_provider import BilibiliMusicError, BilibiliMusicProvider
from cozone.core.media_transport import MediaCancelled, MediaTransportError

BVID = "BV1Mq4y1U7Lw"
SOURCE = "https://www.bilibili.com/video/" + BVID
PATHS = {"search": "/x/web-interface/search/type", "view": "/x/web-interface/view", "playurl": "/x/player/playurl"}


def fixtures():
    return {
        "search": {"result": [{"bvid": BVID, "title": "<em>公开</em>音乐", "author": "演奏者", "duration": "0:53"}], "numPages": 2},
        "view": {"bvid": BVID, "state": 0, "rights": {"download": 1}, "pages": [{"cid": 42, "part": "第一段", "duration": 53}]},
        "playurl": {"timelength": 52309, "dash": {"audio": [{"id": 30280, "codecs": "mp4a.40.2", "bandwidth": 319335,
                      "baseUrl": "https://cdn.example/music.m4a?sig=one", "backupUrl": ["https://backup.example/music.m4a?sig=two"]}]}},
    }


def build(data=None, *, probe=None):
    data = fixtures() if data is None else data
    calls = []
    def fetch(endpoint, params, **kwargs):
        calls.append((endpoint, params, kwargs))
        return SimpleNamespace(url="https://api.bilibili.com" + PATHS[endpoint], status=200,
                               body=json.dumps({"code": 0, "data": data[endpoint]}).encode(), body_truncated=False)
    if probe is None:
        probe = lambda *args, **kwargs: SimpleNamespace(status=200, prefix=b"\0\0\0\x18ftypisom", total_bytes=1234)
    return BilibiliMusicProvider(fetch=fetch, probe=probe), calls


def test_construction_is_inert_and_rejects_invalid_injections():
    source = BilibiliMusicProvider()
    assert source._client is None
    source.close()
    with pytest.raises(BilibiliMusicError):
        BilibiliMusicProvider(fetch="script")
    with pytest.raises(BilibiliMusicError):
        BilibiliMusicProvider(probe=1)


def test_search_music_section_plain_text_bound_cursor_and_duration():
    source, calls = build()
    page = source.search("公开音乐", limit=3)
    assert calls[0][0] == "search"
    assert calls[0][1] == {"search_type": "video", "keyword": "公开音乐", "page": 1, "page_size": 3, "tids": 3}
    assert page.items[0].title == "公开音乐"
    assert page.items[0].creators == ("演奏者",)
    assert page.items[0].duration == 53
    assert page.items[0].source_url == SOURCE
    assert page.warnings and page.next_cursor
    source.search("公开音乐", cursor=page.next_cursor, limit=3)
    assert calls[-1][1]["page"] == 2
    with pytest.raises(BilibiliMusicError):
        source.search("换词", cursor=page.next_cursor, limit=3)
    with pytest.raises(BilibiliMusicError):
        source.search("公开音乐", cursor=page.next_cursor, limit=4)


@pytest.mark.parametrize("query,limit,cursor", [("", 2, ""), ("a\n", 2, ""), ("x", True, ""), ("x", 51, ""), ("x", 2, False), ("x", 2, None)])
def test_invalid_query_paging_inputs_never_fetch(query, limit, cursor):
    source, calls = build()
    with pytest.raises(BilibiliMusicError):
        source.search(query, limit=limit, cursor=cursor)
    assert not calls


def test_missing_or_duplicate_invalid_search_rows_are_not_download_items():
    data = fixtures()
    row = data["search"]["result"][0]
    data["search"]["result"] += [copy.deepcopy(row), {"bvid": "../../escape", "title": "bad"}, None]
    source, _ = build(data)
    assert len(source.search("music").items) == 1


def test_source_page_size_cap_is_disclosed_and_matches_first_party_client():
    source, calls = build()
    page = source.search("music", limit=50)
    assert calls[0][1]["page_size"] == 30
    assert page.truncated and any("30" in message for message in page.warnings)


def test_detail_checks_advertised_backups_after_realistic_primary_cdn_failure():
    probes = []
    def probe(url, **kwargs):
        probes.append((url, kwargs))
        if "cdn.example" in url:
            raise MediaTransportError("媒体返回HTTP 567")
        return SimpleNamespace(status=200, prefix=b"\0\0\0\x18ftypisom", total_bytes=2088015)
    source, calls = build(probe=probe)
    item = source.search("music").items[0]
    option, = source.detail(item)
    assert option.downloadable and option.url.startswith("https://backup.example/")
    assert option.option_id == "cid42-audio-30280" and option.recording_id == BVID + ":42"
    assert option.format == "m4a" and option.mime == "audio/mp4" and option.size_bytes == 2088015
    assert option.quality.lossless is False and option.quality.verified is False and option.quality.codec == "aac"
    assert len(probes) == 2
    assert all(row[1]["referer"] == "https://www.bilibili.com/" for row in probes)
    assert calls[-1][1] == {"bvid": BVID, "cid": 42, "fnval": 16, "fourk": 0}


@pytest.mark.parametrize("key,value,status", [("pay", 1, "needs_auth"), ("ugc_pay", True, "needs_auth"), ("download", 0, "unavailable")])
def test_source_rights_do_not_request_playurl_or_payload(key, value, status):
    data = fixtures(); data["view"]["rights"][key] = value
    source, calls = build(data, probe=lambda *_a, **_k: pytest.fail("payload probe"))
    option, = source.detail(source.search("music").items[0])
    assert option.availability == status and not option.downloadable and not option.url
    assert [row[0] for row in calls] == ["search", "view"]


@pytest.mark.parametrize("field,value,status", [("is_preview", 1, "preview"), ("trial_info", {"end": 30}, "preview"), ("drm_tech_type", 1, "protected")])
def test_trial_and_drm_never_become_complete_audio(field, value, status):
    data = fixtures(); data["playurl"][field] = value
    source, _ = build(data, probe=lambda *_a, **_k: pytest.fail("payload probe"))
    option, = source.detail(source.search("music").items[0])
    assert option.availability == status and not option.downloadable


@pytest.mark.parametrize("duration", [None, 30000, True, 0])
def test_incomplete_or_unconfirmed_playback_duration_is_not_a_full_track(duration):
    data = fixtures(); data["playurl"]["timelength"] = duration
    source, _ = build(data, probe=lambda *_a, **_k: pytest.fail("payload probe"))
    option, = source.detail(source.search("music").items[0])
    assert not option.downloadable and "完整时长" in option.note


def test_all_cdn_failures_remain_visible_and_not_queued():
    source, _ = build(probe=lambda *_a, **_k: (_ for _ in ()).throw(MediaTransportError("HTTP 567")))
    option, = source.detail(source.search("music").items[0])
    assert not option.downloadable and option.url == "" and "不可达" in option.note


@pytest.mark.parametrize("rights", [None, {}, {"download": "0"}, {"download": "1"}, {"download": True}, {"download": 2}])
def test_missing_or_malformed_download_permission_is_not_a_public_source(rights):
    data = fixtures(); data["view"]["rights"] = rights
    source, _ = build(data, probe=lambda *_a, **_k: pytest.fail("payload probe without explicit permission"))
    option, = source.detail(source.search("music").items[0])
    assert not option.downloadable and option.availability == "unavailable"


def test_slower_lower_variant_keeps_already_confirmed_highest_audio(monkeypatch):
    import cozone.core.bilibili_music_provider as module
    data = fixtures()
    lower = copy.deepcopy(data["playurl"]["dash"]["audio"][0])
    lower.update(id=30216, bandwidth=64000, baseUrl="https://slow.example/audio.m4a", backupUrl=[])
    data["playurl"]["dash"]["audio"].append(lower)
    exhausted = [False]
    def remaining(_deadline, _cancel):
        if exhausted[0]:
            raise BilibiliMusicError("budget exhausted")
        return 25
    monkeypatch.setattr(module, "_remaining", remaining)
    def probe(url, **_kwargs):
        if "slow.example" in url:
            exhausted[0] = True
            raise MediaTransportError("slow CDN")
        return SimpleNamespace(status=200, prefix=b"\0\0\0\x18ftypisom", total_bytes=1234)
    source, _ = build(data, probe=probe)
    options = source.detail(source.search("music").items[0])
    assert len(options) == 1 and options[0].downloadable
    assert options[0].option_id == "cid42-audio-30280" and "部分音轨" in options[0].note


def test_cancellation_and_uncertain_owned_cleanup_are_not_hidden_as_empty_results():
    source, calls = build()
    with pytest.raises(MediaCancelled):
        source.search("music", cancel=lambda: True)
    assert not calls
    item = source.search("music").items[0]
    class Uncertain(RuntimeError):
        cleanup_uncertain = True
    source._probe = lambda *_a, **_k: (_ for _ in ()).throw(Uncertain())
    with pytest.raises(Uncertain):
        source.detail(item)


def test_multipart_recording_identity_is_cid_not_mutable_part_number():
    data = fixtures(); data["view"]["pages"] += [{"cid": 99, "part": "第二段", "duration": 53}]
    source, _ = build(data)
    options = source.detail(source.search("music").items[0])
    assert {x.recording_id for x in options} == {BVID + ":42", BVID + ":99"}
    data["view"]["pages"].reverse()
    assert {x.option_id for x in source.detail(source.search("music").items[0])} == {x.option_id for x in options}


def test_forged_restored_item_identity_and_wrong_metadata_origin_fail_closed():
    source, calls = build()
    with pytest.raises(BilibiliMusicError):
        source.detail(CatalogItem(source.info.id, BVID, "music", "x", source_url="https://evil.example/"))
    assert not calls
    source._fetch = lambda *_a, **_k: SimpleNamespace(url="https://evil.example/x/web-interface/search/type",status=200,body=b'{"code":0,"data":{"result":[]}}',body_truncated=False)
    with pytest.raises(BilibiliMusicError):
        source.search("music")


@pytest.mark.parametrize("body", [b'{"code":0,"code":0,"data":{}}', b'{"code":0,"data":{"value":NaN}}', b'{broken'])
def test_ambiguous_or_invalid_json_is_rejected(body):
    source, _ = build()
    source._fetch = lambda *_a, **_k: SimpleNamespace(url="https://api.bilibili.com"+PATHS["search"],status=200,body=body,body_truncated=False)
    with pytest.raises(BilibiliMusicError):
        source.search("music")
