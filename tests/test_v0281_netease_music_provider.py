"""Observed free/paid/preview contracts, without claiming fixture transfer is live."""
from copy import deepcopy
from dataclasses import replace
import json

import pytest

from cozone.core import netease_music_provider as M
from cozone.core.aggregation_models import CatalogItem, select_best_option
from cozone.core.media_transport import MetadataResponse, MediaCancelled


def trial():
    return dict(resConsumable=False, userConsumable=False, cannotListenReason=None, listenType=None)


def privilege(identity=123):
    return dict(id=identity, fee=0, payed=0, st=0, pl=320000, dl=320000,
                maxBrLevel="lossless", downloadMaxbr=999000,
                freeTrialPrivilege=trial(),
                chargeInfoList=[dict(rate=rate, chargeType=0) for rate in M._RATES] + [dict(rate=999000, chargeType=1)])


def song(identity=123):
    return dict(id=identity, name="Fixture Complete Recording", fee=0, dt=100000,
                ar=[dict(name="Fixture Artist")], al=dict(name="Fixture Album"), privilege=privilege(identity))


def detail(identity=123):
    return dict(code=200, songs=[song(identity)], privileges=[privilege(identity)])


def player(rate=320000, identity=123):
    # Actual legacy player has no trialInfo key. Only freeTrialInfo is present.
    return dict(code=200, data=[dict(id=identity, code=200, fee=0, payed=0, br=rate, type="mp3",
                size=10000, time=100000, freeTrialInfo=None, freeTrialPrivilege=trial(),
                freeTimeTrialPrivilege=dict(resConsumable=False, userConsumable=False, type=0, remainTime=0),
                md5="a" * 32, url=f"http://m701.music.126.net/public/{identity}-{rate}.mp3?signature=fixture")])


class Fetch:
    def __init__(self, *, songs=None, details=None, player_mutation=None):
        self.songs = [song()] if songs is None else songs
        self.details = detail() if details is None else details
        self.player_mutation = player_mutation
        self.calls = []

    def __call__(self, endpoint, params=None, **kwargs):
        self.calls.append((endpoint, deepcopy(params), kwargs))
        if endpoint == "search":
            value = dict(code=200, result=dict(songs=self.songs, songCount=len(self.songs)))
        elif endpoint == "detail":
            value = deepcopy(self.details)
        else:
            value = player(params["br"])
            if self.player_mutation:
                self.player_mutation(value["data"][0])
        return MetadataResponse("https://music.163.com" + M._API_PATHS[endpoint],
                                json.dumps(value).encode(), "application/json")


def item(identity=123):
    return CatalogItem("netease_music", str(identity), "music", "Caller title")


def test_constructor_and_source_description_do_not_request_network_or_credentials(monkeypatch):
    provider = M.NetEaseMusicProvider()
    assert provider._session is None and provider.info.id == "netease_music"
    with pytest.raises(M.MusicProviderError):
        M.NetEaseMusicProvider(token="private")
    with pytest.raises(M.MusicProviderError):
        M.NetEaseMusicProvider(fetch=object())


def test_official_free_song_privilege_and_player_agree_before_lossy_offer():
    fetch = Fetch()
    provider = M.NetEaseMusicProvider(fetch)
    page = provider.search("Fixture", limit=30, proxy="http://127.0.0.1:7890")
    options = provider.detail(page.items[0])
    assert len(options) == 3 and [o.quality.bitrate for o in options] == list(M._RATES)
    assert all(o.downloadable and o.format == "mp3" and o.quality.lossless is False and not o.quality.verified for o in options)
    assert select_best_option(options, lossless_only=True) is None
    assert select_best_option(options, lossless_only=False).option_id == "mp3-320000"
    assert options[0].recording_id == "123" and options[0].source_url == "https://music.163.com/song?id=123"
    assert "免费获取不代表开放许可" in page.items[0].description and not page.items[0].license
    assert fetch.calls[0][0:2] == ("search", dict(s="Fixture", type=1, offset=0, limit=30))
    assert fetch.calls[0][2]["proxy"] == "http://127.0.0.1:7890"
    assert [call[1]["br"] for call in fetch.calls if call[0] == "player"] == list(M._RATES)
    assert not any(call[1].get("br", 0) > 320000 for call in fetch.calls)


def test_detail_reloads_source_id_and_permissions_each_time_without_trusting_caller_text():
    fetch = Fetch()
    provider = M.NetEaseMusicProvider(fetch)
    first = provider.detail(item())
    second = provider.detail(replace(item(), title="Other title", source_url="https://evil.invalid/"))
    assert first == second and first[0].title == "Fixture Complete Recording"
    assert len([call for call in fetch.calls if call[0] == "detail"]) == 2
    assert json.loads(fetch.calls[0][1]["c"]) == [dict(id=123)]


@pytest.mark.parametrize("changes", [dict(fee=8), dict(fee=True), dict(st=-100), dict(dl=0), dict(pl=0),
                                     dict(payed=1), dict(chargeInfoList=[]),
                                     dict(freeTrialPrivilege=dict(resConsumable=True, userConsumable=False))])
def test_download_permission_is_not_inferred_from_play_or_lossless_labels(changes):
    data = detail()
    data["privileges"][0].update(changes)
    fetch = Fetch(details=data)
    option, = M.NetEaseMusicProvider(fetch).detail(item())
    assert not option.downloadable and not option.url
    assert [call[0] for call in fetch.calls] == ["detail"]


def test_song_fee_takes_precedence_over_privilege_fee_zero():
    data = detail()
    data["songs"][0]["fee"] = 8
    option, = M.NetEaseMusicProvider(Fetch(details=data)).detail(item())
    assert option.availability == "needs_auth" and not option.downloadable


@pytest.mark.parametrize("presell", [True, "unknown"])
def test_presale_or_unknown_release_state_is_not_a_free_complete_offer(presell):
    data = detail()
    data["privileges"][0]["preSell"] = presell
    fetch = Fetch(details=data)
    assert not M.NetEaseMusicProvider(fetch).detail(item())[0].downloadable
    assert [call[0] for call in fetch.calls] == ["detail"]


def test_conflicting_rate_charge_rows_cannot_promote_paid_rate_to_free():
    data = detail()
    data["privileges"][0]["chargeInfoList"].append(dict(rate=320000, chargeType=1))
    fetch = Fetch(details=data)
    options = M.NetEaseMusicProvider(fetch).detail(item())
    assert [option.quality.bitrate for option in options] == [192000, 128000]
    assert not any(call[0] == "player" and call[1]["br"] == 320000 for call in fetch.calls)


@pytest.mark.parametrize("charge_type", [False, "0"])
def test_unknown_charge_shape_does_not_authorize_a_free_file(charge_type):
    data = detail()
    data["privileges"][0]["chargeInfoList"][0]["chargeType"] = charge_type
    fetch = Fetch(details=data)
    assert not M.NetEaseMusicProvider(fetch).detail(item())[0].downloadable
    assert [call[0] for call in fetch.calls] == ["detail"]


@pytest.mark.parametrize("changes", [dict(fee=8), dict(payed=1), dict(code=404), dict(freeTrialInfo={"start": 0, "end": 30000}),
                                     dict(trialInfo={"end": 30000}), dict(time=30000), dict(time=True),
                                     dict(type="flac"), dict(size=0), dict(br=999000), dict(id=True),
                                     dict(url="https://evil.invalid/x.mp3"), dict(url="https://m701.music.126.net@evil.invalid/x.mp3"),
                                     dict(url="https://m701.music.126.net:444/x.mp3"),
                                     dict(freeTrialPrivilege=dict(resConsumable=False, userConsumable=True)),
                                     dict(freeTimeTrialPrivilege=dict(resConsumable=False, userConsumable=False, type=False, remainTime=0))])
def test_changed_or_incomplete_player_is_not_promoted_to_full_download(changes):
    fetch = Fetch(player_mutation=lambda row: row.update(changes))
    options = M.NetEaseMusicProvider(fetch).detail(item())
    assert len(options) == 1 and not options[0].downloadable and not options[0].url


def test_missing_free_trial_verdict_is_unknown_but_absent_optional_trial_info_is_supported():
    fetch = Fetch(player_mutation=lambda row: row.pop("freeTrialInfo"))
    assert not M.NetEaseMusicProvider(fetch).detail(item())[0].downloadable
    assert M.NetEaseMusicProvider(Fetch()).detail(item())[0].downloadable


def test_actual_returned_rate_is_not_pretended_to_equal_requested_rate():
    fetch = Fetch(player_mutation=lambda row: row.update(br=128000))
    options = M.NetEaseMusicProvider(fetch).detail(item())
    assert len(options) == 1 and options[0].option_id == "mp3-128000" and options[0].quality.bitrate == 128000


def test_matching_song_and_privilege_identity_is_required():
    data = detail()
    data["privileges"][0]["id"] = 456
    assert not M.NetEaseMusicProvider(Fetch(details=data)).detail(item())[0].downloadable
    data = detail()
    data["songs"].append(song())
    assert not M.NetEaseMusicProvider(Fetch(details=data)).detail(item())[0].downloadable


@pytest.mark.parametrize("bad", [replace(item(), provider_id="other"), replace(item(), item_id="../123"),
                                 replace(item(), redacted=True), replace(item(), item_id="0")])
def test_forged_item_cannot_invent_a_player_request(bad):
    fetch = Fetch()
    with pytest.raises(M.MusicProviderError):
        M.NetEaseMusicProvider(fetch).detail(bad)
    assert not fetch.calls


def test_query_bound_paging_uses_real_song_count():
    fetch = Fetch(songs=[song(1), song(2), song(3)])
    provider = M.NetEaseMusicProvider(fetch)
    first = provider.search("title", limit=2)
    assert len(first.items) == 2 and first.next_cursor
    provider.search("title", limit=2, cursor=first.next_cursor)
    assert fetch.calls[-1][1]["offset"] == 2
    with pytest.raises(M.MusicProviderError, match="分页"):
        provider.search("other", limit=2, cursor=first.next_cursor)


def test_cancelled_request_is_not_reported_as_empty_catalogue():
    fetch = Fetch()
    with pytest.raises(MediaCancelled):
        M.NetEaseMusicProvider(fetch).search("test", cancel=lambda: True)
    assert not fetch.calls


def test_global_detail_deadline_decreases_between_fixed_requests(monkeypatch):
    times = iter((100.0, 101.0, 102.0, 103.0, 104.0, 105.0, 106.0, 107.0, 108.0))
    monkeypatch.setattr(M.time, "monotonic", lambda: next(times))
    fetch = Fetch()
    M.NetEaseMusicProvider(fetch).detail(item(), timeout=20)
    remaining = [call[2]["timeout"] for call in fetch.calls]
    assert remaining == [19.0, 17.0, 15.0, 13.0]


@pytest.mark.parametrize("bad_response", [dict(url="https://evil.invalid/data"), dict(status=401),
                                          dict(body_truncated=True), dict(content_type="text/html"),
                                          dict(body=b'{"code":200,"code":200}'), dict(body=b'{"code":true}')])
def test_wrong_response_does_not_become_a_configured_working_source(bad_response):
    def fetch(endpoint, params=None, **kwargs):
        values = dict(url="https://music.163.com" + M._API_PATHS[endpoint], body=b'{"code":200,"result":{"songs":[],"songCount":0}}', content_type="application/json")
        values.update(bad_response)
        return MetadataResponse(**values)
    with pytest.raises(M.MusicProviderError):
        M.NetEaseMusicProvider(fetch).search("test")
