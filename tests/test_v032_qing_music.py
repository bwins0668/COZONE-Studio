"""QingTing line adapters: fixed public catalogues plus a bounded link resolver."""
from __future__ import annotations

import hashlib
import hmac
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from cozone.core import aggregation_sources as S
from cozone.core import qing_music_provider as Q
from cozone.core.aggregation_models import CatalogItem, select_best_option
from cozone.core.media_transport import MediaCancelled, MetadataResponse


def _song(identity=123, title="Fixture Song", artist="Fixture Artist", fee=0):
    return dict(id=identity, name=title, fee=fee, dt=120000,
                ar=[dict(name=artist)], al=dict(name="Fixture Album", picUrl="http://p1.music.126.net/a.jpg"))


def _gd_response(br):
    if br in ("999", "740"):
        return dict(url="https://m801.music.126.net/fixture.flac", br=1394, size=47000000)
    return dict(url="https://m701.music.126.net/fixture-%s.mp3" % br, br=int(br), size=9000000)


class Fetch:
    def __init__(self, *, songs=None, kugou=None, qq=None, kuwo=None, gd=None, gd_missing=(), kugou_info=None,
                 sizes=None):
        self.songs = [_song()] if songs is None else songs
        self.kugou = kugou if kugou is not None else [
            dict(SongName="Fixture Song", FileHash="a" * 32, Duration=120,
                 SingerName="Fixture Artist", AlbumName="Fixture Album")]
        self.qq = qq if qq is not None else [dict(
            name="Fixture Song", mid="0039MnYb0qxYhV", interval=120,
            singer=[dict(name="Fixture Artist")], album=dict(name="Fixture Album", mid="000MkMni19ClKG"))]
        self.kuwo = kuwo if kuwo is not None else [
            dict(SONGNAME="Fixture Song", ARTIST="Fixture Artist", ALBUM="Fixture Album",
                 DURATION="120", MUSICRID="MUSIC_123")]
        self.gd, self.gd_missing, self.calls = gd, set(gd_missing), []
        self.sizes = sizes
        self.kugou_info = kugou_info if kugou_info is not None else dict(
            status=1, url="https://sharefs.kugou.com/fixture.mp3", extName="mp3", bitRate=128, fileSize=12345)

    def __call__(self, url, **kwargs):
        parts, query = urlsplit(url), parse_qs(urlsplit(url).query)
        self.calls.append((parts.hostname, parts.path, query, kwargs))
        if parts.hostname == "music.163.com" and parts.path == "/api/cloudsearch/pc":
            return MetadataResponse(url, json.dumps(dict(result=dict(songs=self.songs))).encode(),
                                    "text/plain;charset=UTF-8")
        if parts.hostname == "songsearch.kugou.com":
            return MetadataResponse(url, json.dumps(dict(data=dict(lists=self.kugou))).encode(), "text/html")
        if parts.hostname == "u.y.qq.com":
            body = dict(req_0=dict(code=0, data=dict(body=dict(song=dict(list=self.qq)))))
            return MetadataResponse(url, json.dumps(body).encode(), "text/plain")
        if parts.hostname == "search.kuwo.cn":
            body = "{'abslist':[" + ",".join(repr(row).replace('"', "'") for row in self.kuwo) + "]}"
            return MetadataResponse(url, body.encode(), "text/plain")
        if parts.hostname == "m.kugou.com":
            return MetadataResponse(url, json.dumps(self.kugou_info).encode(), "text/html")
        if parts.hostname == "music.haitangw.cc":
            value = self.sizes or {"data": {"qualities": []}}
            return MetadataResponse(url, json.dumps(value).encode(), "application/json")
        if parts.hostname == "music-api.gdstudio.xyz":
            br = query["br"][0]
            value = {} if br in self.gd_missing else (self.gd or _gd_response)(br)
            return MetadataResponse(url, json.dumps(value).encode(), "application/json")
        raise AssertionError("unexpected metadata request: " + url)


def _provider(source_id, fetch, **kwargs):
    return Q.QingLineProvider(source_id=source_id, provider_id="qing_" + source_id,
                              name="fixture", fetch=fetch, **kwargs)


class FakeGateway:
    def __init__(self, urls=None, error=None):
        self.urls = urls or {}
        self.error = error
        self.calls = []

    def resolve(self, source, rid, level, *, cancel=None, timeout=10):
        self.calls.append((source, rid, level))
        if self.error is not None:
            raise self.error
        if level not in self.urls:
            raise Q.QingGatewayError("该曲目在青听音乐网关没有可用完整文件")
        return {"url": self.urls[level], "level": level}


class FakeProbe:
    def __init__(self, prefix=b"fLaC", total=123456, error=None):
        self.prefix, self.total, self.error, self.calls = prefix, total, error, []

    def __call__(self, url, *, cancel=None, timeout=10):
        from types import SimpleNamespace
        self.calls.append(url)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(prefix=self.prefix, total_bytes=self.total)


def test_constructor_only_accepts_implemented_lines_and_keeps_a_fixed_identity():
    for source_id in Q.LINE_IDS:
        provider = _provider(source_id, Fetch())
        assert provider.info.id == "qing_" + source_id and provider.info.kind == "music"
    with pytest.raises(Q.MusicProviderError):
        Q.QingLineProvider(source_id="mg", provider_id="qing_mg", name="fixture")
    with pytest.raises(Q.MusicProviderError):
        Q.QingLineProvider(source_id="wy", provider_id="qing_wy", name="fixture", fetch=object())


def test_netease_line_search_keeps_catalogue_metadata_and_never_invents_a_file():
    fetch = Fetch()
    page = _provider("wy", fetch).search("Fixture", limit=5)
    assert len(page.items) == 1 and page.items[0].creators == ("Fixture Artist",)
    item = page.items[0]
    assert item.item_id == "123" and item.duration == 120 and item.album == "Fixture Album"
    assert item.artwork_url == "https://p1.music.126.net/a.jpg"
    assert item.source_url == "https://music.163.com/song?id=123"
    assert page.warnings and "聚合接口" in page.warnings[0]
    assert all(call[0] == "music.163.com" for call in fetch.calls)


def test_direct_netease_detail_returns_the_actual_quality_ladder():
    fetch = Fetch()
    provider = _provider("wy", fetch)
    item = provider.search("Fixture", limit=5).items[0]
    options = provider.detail(item)
    assert [option.format for option in options] == ["FLAC", "MP3", "MP3", "MP3"]
    assert [option.quality.bitrate for option in options] == [1394000, 320000, 192000, 128000]
    best = select_best_option(options)
    assert best is not None and best.quality.lossless is True and best.quality.verified is False
    assert best.size_bytes == 47000000 and best.recording_id == "ne:123"
    assert best.source_url == "https://music.163.com/song?id=123"
    assert best.availability == "public" and best.downloadable


@pytest.mark.parametrize("source_id", ["kg", "tx", "kw"])
def test_other_lines_resolve_an_exact_title_and_artist_match(source_id):
    fetch = Fetch()
    provider = _provider(source_id, fetch)
    page = provider.search("Fixture", limit=5)
    assert len(page.items) == 1 and page.items[0].creators == ("Fixture Artist",)
    options = provider.detail(page.items[0])
    assert [option.format for option in options][0] == "FLAC"
    assert all(option.quality.lossless is False for option in options[1:])
    assert all("source:netease_exact_title_artist_match" in option.evidence for option in options)
    assert any(call[0] == "music-api.gdstudio.xyz" for call in fetch.calls)


def test_unmatched_recording_is_a_condition_not_a_fabricated_download():
    fetch = Fetch(songs=[_song(identity=999, title="Other Song", artist="Other Artist")])
    provider = _provider("tx", fetch)
    item = provider.search("Fixture", limit=5).items[0]
    option, = provider.detail(item)
    assert option.availability == "unavailable" and not option.url and not option.format
    assert "未在免登录完整文件来源中找到同一录音" in option.note
    assert not any(call[0] == "music-api.gdstudio.xyz" for call in fetch.calls)


def test_kugou_falls_back_to_its_own_public_full_file_when_no_netease_match():
    fetch = Fetch(songs=[])
    provider = _provider("kg", fetch)
    item = provider.search("Fixture", limit=5).items[0]
    options = provider.detail(item)
    assert [option.availability for option in options] == ["public", "needs_auth"]
    direct, condition = options
    assert direct.format == "MP3" and direct.quality.bitrate == 128000 and direct.downloadable
    assert direct.size_bytes == 12345 and direct.url == "https://sharefs.kugou.com/fixture.mp3"
    assert condition.quality.lossless is True and not condition.downloadable


def test_kugou_paid_or_delisted_entry_stays_an_authorization_condition():
    fetch = Fetch(songs=[], kugou_info=dict(status=0, url="", extName="", bitRate=0, fileSize=0))
    provider = _provider("kg", fetch)
    item = provider.search("Fixture", limit=5).items[0]
    option, = provider.detail(item)
    assert option.availability == "needs_auth" and not option.downloadable
    assert "酷狗没有返回公开完整文件" in option.note


def test_resolver_deduplicates_identical_addresses_and_drops_unavailable_tiers():
    fetch = Fetch(gd_missing=("999", "740", "192"))
    provider = _provider("wy", fetch)
    item = provider.search("Fixture", limit=5).items[0]
    options = provider.detail(item)
    assert [option.format for option in options] == ["MP3", "MP3"]
    assert [option.quality.bitrate for option in options] == [320000, 128000]
    assert not any(option.quality.lossless for option in options)


def test_resolver_rejects_non_https_or_non_audio_candidates():
    def gd(br):
        return dict(url="http://m801.music.126.net/fixture.flac", br=1394, size=47000000)
    fetch = Fetch(gd=gd)
    provider = _provider("wy", fetch)
    item = provider.search("Fixture", limit=5).items[0]
    option, = provider.detail(item)
    assert option.availability == "unavailable" and not option.url


def test_empty_source_body_is_a_bounded_source_failure_not_a_silent_success():
    def fetch(url, **kwargs):
        return MetadataResponse(url, b"", "application/json")
    provider = _provider("wy", fetch)
    with pytest.raises(Q.MusicProviderError):
        provider.search("Fixture", limit=5)


def test_zero_result_netease_search_is_an_empty_page_not_a_source_failure():
    def fetch(url, **kwargs):
        return MetadataResponse(url, json.dumps({"result": {"songCount": 0}, "code": 200}).encode(),
                                "text/plain;charset=UTF-8")
    provider = _provider("wy", fetch)
    page = provider.search("Fixture", limit=5)
    assert page.items == () and not page.truncated
    fetch2_item = CatalogItem("qing_tx", "0039MnYb0qxYhV", "music", "夜曲", creators=("网络歌手",))
    option, = _provider("tx", fetch).detail(fetch2_item)
    assert option.availability == "unavailable" and "未在免登录" in option.note


def test_cancel_and_timeout_are_honoured_before_a_file_list_is_claimed():
    provider = _provider("wy", Fetch())
    item = provider.search("Fixture", limit=5).items[0]
    with pytest.raises(MediaCancelled):
        provider.detail(item, cancel=lambda: True)
    with pytest.raises(Q.MusicProviderError):
        provider.detail(item, timeout=0)


def test_kuwo_legacy_javascript_literal_is_parsed_without_eval():
    row = dict(SONGNAME="Fixture Song", ARTIST="Fixture Artist&amp;Second Artist", ALBUM="Fixture Album",
               DURATION="120", MUSICRID="MUSIC_456")
    fetch = Fetch(kuwo=[{k: v.replace("&amp;", "&") for k, v in row.items()}])
    page = _provider("kw", fetch).search("Fixture", limit=5)
    assert page.items[0].creators == ("Fixture Artist", "Second Artist")
    assert page.items[0].item_id == "456"


def test_preview_enables_the_four_connected_lines_and_keeps_other_declarations_off():
    lines = [dict(id="kw", name="小窝源", enabled=True, searchApi="fetchSearchMusic",
                  detailApi="fetchMusicDetail", levels=["standard", "lossless"]),
             dict(id="kg", name="小狗源", enabled=True, searchApi="kgSearchMusic",
                  detailApi="kgMusicDetail", levels=["standard", "lossless"]),
             dict(id="wy", name="小云源", enabled=True, searchApi="wySearchMusic",
                  detailApi="wyMusicDetail", levels=["standard", "lossless"]),
             dict(id="tx", name="小Q源", enabled=True, searchApi="txSearchMusic",
                  detailApi="txMusicDetail", levels=["standard", "lossless"]),
             dict(id="qs", name="汽水源", enabled=True, searchApi="searchQsMusic",
                  detailApi="qsMusicDetail", levels=["standard"]),
             dict(id="bili", name="哔哩哔哩", enabled=True, searchApi="biliSearchMusic",
                  detailApi="biliMusicDetail", levels=["bili192"]),
             dict(id="mg", name="小粉源", enabled=True, searchApi="mgSearchMusic",
                  detailApi="mgMusicDetail", levels=["standard"])]
    preview = S.parse_source_preview(json.dumps(dict(lines=lines)).encode(), kind="music",
                                     source_url=S.MUSIC_SOURCE_URLS[0])
    enabled = {row["id"] for row in preview.sources if row["enabled"]}
    assert enabled == {"qing_kw", "qing_kg", "qing_wy", "qing_tx"}
    disabled = {row["id"] for row in preview.sources if not row["enabled"]}
    assert disabled == {"qing_qs", "qing_bili", "qing_mg"}
    assert preview.warnings and "暂未接通" in preview.warnings[0]


def test_registry_constructs_all_four_lines_without_any_network_request():
    def forbidden(*_args, **_kwargs):
        pytest.fail("provider construction fetched a URL")
    registry = S.SourceRegistry("music", fetch=forbidden)
    providers = registry.providers()
    assert [provider.info.id for provider in providers][:4] == ["qing_kg", "qing_tx", "qing_wy", "qing_kw"]
    assert all(provider.info.kind == "music" for provider in providers)


def test_store_default_inventory_contains_the_qing_lines_enabled(tmp_path):
    store = S.SourceStore(tmp_path / "app")
    rows = {row["id"]: row for row in store.load()}
    for source_id in Q.LINE_IDS:
        row = rows["qing_" + source_id]
        assert row["enabled"] and row["status"] == "ready" and row["provider"] == "qingmusic"
        assert row["config"]["source_id"] == source_id

def test_gateway_signature_is_the_observed_hmac_contract():
    from cozone.core.qing_gateway import SIGN_SECRET, signed_headers
    body = b'{"a":1}'
    nonce = "00112233445566778899aabbccddeeff"
    headers = signed_headers("POST", "/v1/gateway/ticket", body, ticket="ticket-value",
                             timestamp=1700000000000, nonce=nonce)
    message = "\n".join(("qingmusic-desktop", "1700000000000", nonce, "POST", "/v1/gateway/ticket",
                         hashlib.sha256(body).hexdigest()))
    expected = hmac.new(SIGN_SECRET.encode(), message.encode(), hashlib.sha256).hexdigest()
    assert headers["X-Qing-Sign"] == expected
    assert headers["X-Qing-Nonce"] == nonce and headers["X-Qing-Ts"] == "1700000000000"
    assert headers["Authorization"] == "Bearer ticket-value"
    assert headers["X-Qing-Device-Id"] == ""


def test_gateway_ladder_is_used_before_local_matching_and_keeps_real_formats():
    gateway = FakeGateway({
        "lossless": "https://cdn.example.test/song.flac",
        "exhigh": "https://cdn.example.test/song-320.mp3",
        "standard": "https://cdn.example.test/song-128.mp3",
    })
    probe = FakeProbe()
    fetch = Fetch()
    provider = _provider("tx", fetch, gateway=gateway, probe=probe)
    item = CatalogItem("qing_tx", "0039MnYb0qxYhV", "music", "Fixture", creators=("Fixture Artist",))
    options = provider.detail(item)
    assert [option.format for option in options] == ["FLAC", "MP3", "MP3"]
    assert [option.quality.bitrate for option in options] == [None, 320000, 128000]
    assert options[0].quality.lossless is True and options[0].size_bytes == 123456
    assert options[0].downloadable and options[0].recording_id == "gw:qq:0039MnYb0qxYhV"
    assert gateway.calls == [("qq", "0039MnYb0qxYhV", "lossless"),
                             ("qq", "0039MnYb0qxYhV", "exhigh"),
                             ("qq", "0039MnYb0qxYhV", "standard")]
    assert all(call[0] != "music.163.com" for call in fetch.calls)
    assert probe.calls == ["https://cdn.example.test/song.flac"]


def test_gateway_lossless_candidate_is_rejected_when_bytes_are_not_flac():
    gateway = FakeGateway({"lossless": "https://cdn.example.test/song.flac",
                           "exhigh": "https://cdn.example.test/song-320.mp3"})
    provider = _provider("wy", Fetch(), gateway=gateway, probe=FakeProbe(prefix=b"ID3\x03"))
    item = CatalogItem("qing_wy", "123", "music", "Fixture")
    options = provider.detail(item)
    assert [option.format for option in options] == ["MP3"]
    assert options[0].quality.lossless is False


def test_gateway_failure_falls_back_to_the_local_resolver():
    gateway = FakeGateway(error=Q.QingGatewayError("该曲目在青听音乐网关没有可用完整文件"))
    fetch = Fetch()
    provider = _provider("tx", fetch, gateway=gateway)
    item = CatalogItem("qing_tx", "0039MnYb0qxYhV", "music", "Fixture Song",
                       creators=("Fixture Artist",))
    options = provider.detail(item)
    assert options[0].format == "FLAC"
    assert any(call[0] == "music.163.com" for call in fetch.calls)
    assert len(gateway.calls) == 6
    assert [call[2] for call in gateway.calls] == ["lossless", "lossless", "exhigh", "exhigh",
                                                   "standard", "standard"]

def test_qq_search_falls_back_to_the_legacy_catalogue_after_a_blocked_mobile_response():
    def fetch(url, **kwargs):
        parts = urlsplit(url)
        if parts.hostname == "u.y.qq.com":
            return MetadataResponse(url, b'{"req_0":{"code":2001,"data":{"body":{"song":{"list":[]}}}}}',
                                    "application/json")
        if parts.hostname == "c.y.qq.com" and "client_search_cp" in parts.path:
            body = {"data": {"song": {"list": [{
                "songname": "晴天", "songmid": "0039MnYb0qxYhV", "albummid": "000MkMni19ClKG",
                "albumname": "叶惠美", "interval": 269,
                "singer": [{"name": "周杰伦"}],
            }]}}}
            return MetadataResponse(url, json.dumps(body).encode(), "application/json")
        raise AssertionError("unexpected request: " + url)
    page = _provider("tx", fetch).search("晴天", limit=5)
    assert len(page.items) == 1
    item = page.items[0]
    assert (item.title, item.creators, item.item_id) == ("晴天", ("周杰伦",), "0039MnYb0qxYhV")


def test_music_page_declares_artist_and_source_filters():
    from cozone.gui.music_workspace import MusicWorkspace
    assert MusicWorkspace.FILTERS == (("artist", "歌手"), ("source", "来源"))

def test_qing_quality_size_ladder_matches_the_desktop_dialog():
    sizes = {"data": {"qualities": [
        {"level": "standard", "quality": "标准音质MP3", "size": "4.12MB", "size_bytes": 4317292, "available": True},
        {"level": "exhigh", "quality": "超高音质MP3", "size": "10.29MB", "size_bytes": 10792943, "available": True},
        {"level": "lossless", "quality": "无损音质FLAC", "size": "52.83MB", "size_bytes": 55397039, "available": True},
        {"level": "atmos", "quality": "臻品音质FLAC", "size": "29.72MB", "size_bytes": 31168013, "available": True},
        {"level": "sur", "quality": "臻品全景声FLAC", "size": "76.71MB", "size_bytes": 80437198, "available": True},
        {"level": "jymaster", "quality": "臻品母带FLAC", "size": "178.32MB", "size_bytes": 186980254, "available": True},
    ]}}
    gateway = FakeGateway({
        "standard": "https://cdn.example.test/M500.mp3",
        "exhigh": "https://cdn.example.test/M800.mp3",
        "lossless": "https://cdn.example.test/F000.flac",
        "atmos": "https://cdn.example.test/A000.flac",
        "sur": "https://cdn.example.test/Q001.flac",
        "jymaster": "https://cdn.example.test/AI001.flac",
    })
    provider = _provider("tx", Fetch(sizes=sizes), gateway=gateway)
    item = CatalogItem("qing_tx", "0039MnYb0qxYhV", "music", "晴天", creators=("周杰伦",), duration=269)
    options = provider.detail(item)
    assert [option.quality.label for option in options] == [
        "标准音质 MP3", "超高音质 MP3", "无损音质 FLAC",
        "2.0 蝰蛇全景声 FLAC", "2.0 沉浸臻品 2.0", "超清母带 Master"]
    assert [option.size_bytes for option in options] == [
        4317292, 10792943, 55397039, 31168013, 80437198, 186980254]
    assert all(option.downloadable and option.availability == "public" for option in options)
    assert options[0].quality.bitrate == 128000 and options[1].quality.bitrate == 320000
    assert all(option.quality.lossless is True for option in options[2:])
