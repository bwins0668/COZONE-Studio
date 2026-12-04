"""Unit tests for the official JavDB mobile API client (offline, no live network)."""
from __future__ import annotations

import json
import re

import pytest
import requests

from cozone.core.javdb_api import (
    API_BASE_URL,
    JavdbApiClient,
    JavdbApiError,
    jd_signature,
    normalize_movie_detail,
    movie_record_to_item,
    records_to_catalog_result,
    detail_payload_to_detail_result,
    extract_play_candidates,
    extract_play_source_ids,
    preview_candidates_from_detail,
)
from cozone.core.javdb_models import JavdbPageState
from cozone.core.javdb_session import JavdbSessionStore


_SIG_RE = re.compile(r"^\d+\.[a-z0-9]{10}\.[0-9a-f]{32}$")


class _FakeResponse:
    def __init__(self, status_code: int = 200, payload: dict | None = None) -> None:
        self.status_code = status_code
        body = json.dumps(payload or {}).encode("utf-8")
        self._content = body

    @property
    def content(self) -> bytes:
        return self._content

    def close(self) -> None:  # minimal requests.Response stand-in
        pass


class _RecordingSession:
    """Stand-in for requests.Session that replays canned responses."""

    def __init__(self, responses: list[_FakeResponse]) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []
        self.cookies = requests.cookies.RequestsCookieJar()
        self.trust_env = False

    def request(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        if not self.responses:
            raise AssertionError("no canned response left")
        return self.responses.pop(0)

    def close(self):
        pass


def _make_client(responses: list[_FakeResponse]) -> tuple[JavdbApiClient, _RecordingSession]:
    client = JavdbApiClient()
    fake = _RecordingSession(responses)
    client._session = fake
    return client, fake


def test_jd_signature_shape() -> None:
    sig = jd_signature()
    assert _SIG_RE.match(sig) is not None
    # fresh signature differs (timestamp moves / digest changes)
    assert jd_signature() != ""


def test_success_envelope_returns_data() -> None:
    payload = {"success": 1, "action": None, "message": "", "data": {"movies": []}}
    client, fake = _make_client([_FakeResponse(payload=payload)])
    data = client.latest_movies()
    assert data == {"movies": []}
    call = fake.calls[0]
    assert call["method"] == "GET"
    assert call["url"].startswith(API_BASE_URL + "/api/")
    assert call["url"].startswith("https://jdforrepam.com/api/v1/movies/latest?")
    assert "jdsignature" in call["headers"] and call["headers"]["jdsignature"]
    assert call["verify"] is True
    assert call["allow_redirects"] is False


def test_error_envelope_maps_auth_state_without_token() -> None:
    payload = {"success": 0, "action": "JWTVerificationError", "message": "請登錄帳號", "data": None}
    client, _ = _make_client([_FakeResponse(payload=payload)])
    with pytest.raises(JavdbApiError) as excinfo:
        client.search("STARS")
    assert excinfo.value.state == JavdbPageState.UNAUTHENTICATED


def test_error_envelope_maps_expired_state_with_token() -> None:
    payload = {"success": 0, "action": "JWTVerificationError", "message": "請登錄帳號", "data": None}
    client, _ = _make_client([_FakeResponse(payload=payload)])
    client.set_token("tok")
    with pytest.raises(JavdbApiError) as excinfo:
        client.search("STARS")
    assert excinfo.value.state == JavdbPageState.SESSION_EXPIRED


def test_error_envelope_maps_vip_payment_wall() -> None:
    payload = {"success": 0, "action": "PermissionDeniedToPayment", "message": "需要VIP权限", "data": None}
    client, _ = _make_client([_FakeResponse(payload=payload)])
    with pytest.raises(JavdbApiError) as excinfo:
        client.play("D16Q5", source_id="1")
    assert excinfo.value.state == JavdbPageState.PERMISSION_DENIED


def test_error_envelope_maps_no_online_source_by_message() -> None:
    payload = {"success": 0, "action": "SomeAction", "message": "此影片不支持在线播放", "data": None}
    client, _ = _make_client([_FakeResponse(payload=payload)])
    with pytest.raises(JavdbApiError) as excinfo:
        client.play("D16Q5")
    assert excinfo.value.state == JavdbPageState.NO_ONLINE_SOURCE


def test_redirects_are_rejected() -> None:
    client, _ = _make_client([_FakeResponse(status_code=302, payload={})])
    with pytest.raises(JavdbApiError) as excinfo:
        client.startup()
    assert excinfo.value.state == JavdbPageState.NETWORK_ERROR


def test_login_sends_full_body_and_stores_token() -> None:
    payload = {"success": 1, "data": {"token": "tok123", "user": {"id": 1}}}
    follow_up = {"success": 1, "data": {"movies": []}}
    client, fake = _make_client([_FakeResponse(payload=payload), _FakeResponse(payload=follow_up)])
    client.set_device_uuid("dev-uuid-1")
    token, info = client.login("user@example.com", "secret-pw")
    assert token == "tok123"
    assert client.has_token
    login_call = fake.calls[0]
    assert login_call["method"] == "POST"
    assert login_call["url"].endswith("/api/v1/sessions")
    body = login_call["json"]
    assert body["username"] == "user@example.com"
    assert body["password"] == "secret-pw"
    assert body["device_uuid"] == "dev-uuid-1"
    for field in (
        "device_name",
        "device_model",
        "platform",
        "system_version",
        "app_version",
        "app_version_number",
        "app_channel",
    ):
        assert body[field]
    # the login request itself is anonymous; the NEXT request carries the raw
    # token as the authorization header (no Bearer prefix)
    client.latest_movies()
    auth_call = fake.calls[1]
    assert auth_call["headers"]["authorization"] == "tok123"


def test_login_without_token_in_response_raises() -> None:
    payload = {"success": 1, "data": {"user": {"id": 1}}}
    client, _ = _make_client([_FakeResponse(payload=payload)])
    with pytest.raises(JavdbApiError):
        client.login("u", "p")


def test_login_rejects_empty_credentials() -> None:
    client, _ = _make_client([])
    with pytest.raises(JavdbApiError):
        client.login("", "")
    with pytest.raises(JavdbApiError):
        client.login("user", "")


def test_invalid_path_and_closed_client() -> None:
    client, _ = _make_client([])
    with pytest.raises(JavdbApiError):
        client._request("GET", "/evil/path")
    client.close()
    with pytest.raises(JavdbApiError):
        client._request("GET", "/api/v1/startup")
    assert client.is_closed()


def test_movie_record_to_item_mapping() -> None:
    record = {
        "id": "e8Vr1p",
        "number": "MDVR-451",
        "title": "【VR】某影片",
        "cover_url": "https://tp.spfcas.com/rhe951l4q/covers/e8/e8Vr1p.jpg",
        "thumb_url": "https://tp.spfcas.com/rhe951l4q/small_covers/e8/e8Vr1p.jpg",
        "duration": 72,
        "can_play": True,
        "has_cnsub": False,
        "release_date": "2026-11-05",
    }
    item = movie_record_to_item(record)
    assert item.vod_id == "e8Vr1p"
    assert item.key == "javdb:e8Vr1p"
    assert item.source_id == "javdb"
    assert "MDVR-451" in item.title
    assert item.poster_url.startswith("https://tp.spfcas.com/")
    assert item.year == "2026"
    assert "72 分钟" in item.remarks
    assert "可在线播放" in item.remarks
    assert item.detail_url == "https://javdb.com/v/e8Vr1p"


def test_records_to_catalog_result() -> None:
    data = {"movies": [{"id": "a1", "number": "N-1", "title": "T", "duration": 60}] * 48}
    result = records_to_catalog_result(data, authenticated=True, account_hint="hint")
    assert result.state == JavdbPageState.OK
    assert len(result.items) == 48
    assert result.authenticated is True
    assert result.account_hint == "hint"
    assert result.has_next_page is True
    short = records_to_catalog_result({"movies": []})
    assert short.has_next_page is False


def test_extract_play_candidates_nested_urls() -> None:
    data = {
        "streams": [
            {"resolution": "720p", "url": "https://cdn.example.com/v/a/720/index.m3u8?tok=1"},
            {"resolution": "1080p", "url": "https://cdn.example.com/v/a/1080/index.m3u8?tok=2"},
        ],
        "extra": {"mp4": "https://cdn.example.com/v/a/720/file.mp4"},
        "bad": ["http://cdn.example.com/v/a/file.mp4", "https://evil.example.com/page"],
    }
    candidates = extract_play_candidates(data)
    urls = [c.url for c in candidates]
    assert len(urls) == 3
    assert all(u.startswith("https://") for u in urls)
    assert candidates[0].kind == "full"
    assert candidates[0].mime == "application/vnd.apple.mpegurl"
    assert candidates[0].quality == "720p"
    assert candidates[1].quality == "1080p"


def test_extract_play_source_ids_fallback_and_parsing() -> None:
    assert extract_play_source_ids({}) == ["1", "2", "4", "3", "5", "0"]
    ids = extract_play_source_ids({"play_online_sources": [{"source_id": "2"}, {"id": "5"}]})
    assert ids == ["2", "5"]


def test_preview_candidates_from_detail() -> None:
    data = {"preview_video_url": "https://tp.spfcas.com/preview/e8/vr.mp4"}
    candidates = preview_candidates_from_detail(data)
    assert len(candidates) == 1
    assert candidates[0].kind == "preview"
    assert candidates[0].label == "官方预告片"


def test_detail_payload_to_detail_result_full_and_preview() -> None:
    data = {
        "id": "e8Vr1p",
        "number": "MDVR-451",
        "title": "【VR】某影片",
        "duration": 72,
        "score": 4.6,
        "summary": "剧情简介",
        "actors": [{"name": "宮下玲奈"}],
        "tags": [{"name": "VR"}],
        "has_cnsub": True,
        "cover_url": "https://tp.spfcas.com/covers/e8/e8Vr1p.jpg",
        "release_date": "2026-11-05",
    }
    base = movie_record_to_item({"id": "e8Vr1p", "number": "MDVR-451", "title": "【VR】某影片"})
    full = extract_play_candidates({"url": "https://cdn.example.com/a/index.m3u8"})
    preview = preview_candidates_from_detail({"preview_video_url": "https://cdn.example.com/p.mp4"})
    detail = detail_payload_to_detail_result(data, base, full_candidates=full, preview_candidates=preview)
    assert detail.state == JavdbPageState.OK
    assert detail.has_full_stream is True
    assert detail.has_preview_only is False
    assert len(detail.streams) == 2
    assert "宮下玲奈" in detail.item.actor
    assert "VR" in detail.item.summary or detail.item.summary == "剧情简介"
    assert "评分 4.6" in detail.item.remarks
    assert "中文字幕" in detail.item.remarks

    preview_only = detail_payload_to_detail_result(data, base, preview_candidates=preview)
    assert preview_only.has_full_stream is False
    assert preview_only.has_preview_only is True

    empty = detail_payload_to_detail_result(data, base)
    assert empty.state == JavdbPageState.NO_ONLINE_SOURCE


def test_session_store_ram_token_lifecycle() -> None:
    store = JavdbSessionStore()
    assert not store.has_api_token()
    store.set_api_auth("tok", device_uuid="dev1", account_hint="user")
    assert store.api_token() == "tok"
    assert store.api_device_uuid() == "dev1"
    assert store.account_hint == "user"
    store.clear_api_auth()
    assert not store.has_api_token()
    assert store.api_token() == ""
    # device uuid survives token clear so the same "device" relogs in
    assert store.api_device_uuid() == "dev1"
    store.set_api_auth("tok2")
    store.clear()
    assert store.api_token() == ""
    assert store.api_device_uuid() == ""
    assert store.account_hint == ""


# ------------------------------------------------------------- real v4 shape (data.movie nested)
_TP = "https://tp.spfcas.com/x"


def _nested_payload() -> dict:
    row = {"id": "b2", "number": "R-1", "title": "相关", "cover_url": f"{_TP}/covers/b2.jpg",
           "thumb_url": f"{_TP}/small_covers/b2.jpg", "can_play": True}
    return {
        "share_info": {"url": "https://example.com/share"},
        "show_vip_banner": True,
        "movie": {
            "id": "a1", "number": "ABC-123", "number_letter": "ABC", "title": "标题",
            "origin_title": "原題", "summary": "简介", "release_date": "2026-12-01", "type": 0,
            "duration": 160, "score": "4.3", "cover_url": f"{_TP}/covers/a1.jpg",
            "thumb_url": f"{_TP}/small_covers/a1.jpg", "director_name": "导演", "maker_name": "片商",
            "publisher_name": "发行", "series_name": "系列", "has_cnsub": True, "can_play": True,
            "actors": [{"id": 1, "name": "演员甲"}, None, "演员乙"],
            "tags": [{"id": 2, "name": "剧情"}],
            "preview_video_url": "//cdn.example.com/p.mp4",
            "preview_images": [{"large_url": f"{_TP}/l_1.jpg", "thumb_url": f"{_TP}/s_1.jpg"},
                               f"{_TP}/2.jpg", {"url": f"{_TP}/3.jpg"}, None],
            "play_sources": [{"id": 4}, {"source_id": 0}],
            "relative_movies": [row, None, {"title": "no id"}],
            "actor_movies": [dict(row, id="c3")],
            "magnets_count": 3, "reviews_count": "18",
        },
    }


def test_normalize_nested_detail() -> None:
    d = normalize_movie_detail(_nested_payload())
    assert (d["id"], d["number"], d["number_letter"], d["title"]) == ("a1", "ABC-123", "ABC", "标题")
    assert d["release_date"] == "2026-12-01" and d["duration"] == 160 and d["score"] == "4.3"
    assert d["actors"] == ["演员甲", "演员乙"] and d["tags"] == ["剧情"]
    assert d["maker_name"] == "片商" and d["publisher_name"] == "发行" and d["series_name"] == "系列"
    assert d["preview_video_url"] == "https://cdn.example.com/p.mp4"
    assert d["preview_images"][0] == {"thumb_url": f"{_TP}/s_1.jpg", "large_url": f"{_TP}/l_1.jpg"}
    assert len(d["preview_images"]) == 3
    assert [r["id"] for r in d["related"]] == ["b2"]
    assert [r["id"] for r in d["actor_movies"]] == ["c3"]
    assert d["can_play"] is True and d["show_vip_banner"] is True and d["category"] == "有码"
    assert d["magnets_count"] == 3 and d["reviews_count"] == 18


def test_normalize_is_idempotent() -> None:
    once = normalize_movie_detail(_nested_payload())
    assert normalize_movie_detail(once) == once
    assert extract_play_source_ids(once) == ["4", "0"]


def test_normalize_keeps_objects_and_defaults_can_play() -> None:
    class Obj:
        name = "名"

    obj = Obj()
    d = normalize_movie_detail({"id": 7, "tags": [obj], "actors": (obj,), "related": [obj]})
    assert d["id"] == "7" and d["can_play"] is True
    assert d["tags"] == d["actors"] == ["名"] and d["related"] == [obj]
    assert normalize_movie_detail({"id": "a", "can_play": 0})["can_play"] is False


@pytest.mark.parametrize(
    "junk",
    [None, 1, 1.5, float("inf"), float("nan"), True, "x", b"x", [], [None], [[1]], {}, {"a": 1}, object()],
    ids=str,
)
def test_normalize_and_extractors_never_raise(junk) -> None:
    normalize_movie_detail(junk)
    extract_play_source_ids(junk)
    extract_play_candidates(junk)
    preview_candidates_from_detail(junk)
    keys = list(_nested_payload()["movie"]) + ["related", "sources", "director", "preview_url"]
    movie = {k: junk for k in keys}
    base = movie_record_to_item({"id": "a1", "type": junk})
    for payload in (movie, {"movie": movie}, {"movie": junk}):
        normalize_movie_detail(payload)
        extract_play_source_ids(payload)
        preview_candidates_from_detail(payload)
        detail_payload_to_detail_result(payload, base)


def test_empty_detail_is_falsy() -> None:
    assert normalize_movie_detail({}) == {}
    assert normalize_movie_detail({"movie": {}}) == {}


def test_extractors_unwrap_nested_movie() -> None:
    payload = _nested_payload()
    assert extract_play_source_ids(payload) == ["4", "0"]
    preview = preview_candidates_from_detail(payload)
    assert [c.url for c in preview] == ["https://cdn.example.com/p.mp4"]
    base = movie_record_to_item({"id": "a1"})
    result = detail_payload_to_detail_result(payload, base, preview_candidates=preview)
    assert result.item.title == "ABC-123 标题" and result.item.director == "导演"
    assert result.item.actor == "演员甲、演员乙" and result.item.category == "有码"
    assert result.release_date == "2026-12-01"
    assert result.preview_images[0] == f"{_TP}/l_1.jpg"
    assert [i.vod_id for i in result.related] == ["b2"]
    assert [i.vod_id for i in result.actor_movies] == ["c3"]


def test_preview_http_is_upgraded() -> None:
    got = preview_candidates_from_detail({"movie": {"preview_video_url": "http://cdn.example.com/p.mp4"}})
    assert got[0].url == "https://cdn.example.com/p.mp4"


def test_play_candidates_key_context() -> None:
    data = {
        "url": "https://cdn.example.com/signed/abc?x=1",
        "streams": {"720p": "//cdn.example.com/q/720"},
        "sources": ["https://cdn.example.com/q/list", "https://cdn.example.com/q/still.JPG?x=1"],
        "page": "https://example.com/about",
        "poster": {"url": "https://cdn.example.com/poster"},
        "cover_url": "https://cdn.example.com/c.mp4",
        "subtitle": [{"url": "https://cdn.example.com/s"}],
        "ads": [{"video_url": "https://ads.example.com/ad.mp4"}],
        "share_info": {"url": "https://example.com/share"},
        "video_url": "https://127.0.0.1/a.m3u8",
        "src": "https://cdn.example.com/a.vtt",
    }
    assert [c.url for c in extract_play_candidates(data)] == [
        "https://cdn.example.com/signed/abc?x=1",
        "https://cdn.example.com/q/720",
        "https://cdn.example.com/q/list",
    ]


@pytest.mark.parametrize("flag", [1, 1.0, True, "1", "true", "True"])
def test_success_flag_spellings(flag) -> None:
    client, _ = _make_client([_FakeResponse(payload={"success": flag, "data": {"k": 1}})])
    assert client.latest_movies() == {"k": 1}


@pytest.mark.parametrize("flag", [0, None, "false", "abc", [], {}, False], ids=str)
def test_failure_flag_spellings_map_to_api_error(flag) -> None:
    client, _ = _make_client([_FakeResponse(payload={"success": flag, "message": "m"})])
    with pytest.raises(JavdbApiError):
        client.latest_movies()


@pytest.mark.parametrize(
    ("status", "action", "token", "state"),
    [
        (401, "JWTVerificationError", "", JavdbPageState.UNAUTHENTICATED),
        (401, "JWTVerificationError", "t", JavdbPageState.SESSION_EXPIRED),
        (403, "PermissionDeniedToPayment", "t", JavdbPageState.PERMISSION_DENIED),
        (401, "", "", JavdbPageState.UNAUTHENTICATED),
        (401, "", "t", JavdbPageState.SESSION_EXPIRED),
        (403, "", "t", JavdbPageState.PERMISSION_DENIED),
        (500, "", "", JavdbPageState.NETWORK_ERROR),
    ],
)
def test_http_errors_map_to_states(status, action, token, state) -> None:
    client, _ = _make_client([_FakeResponse(status, {"success": 0, "action": action})])
    client.set_token(token)
    with pytest.raises(JavdbApiError) as excinfo:
        client.movie_detail("a1")
    assert excinfo.value.state == state
    assert excinfo.value.status_code == status


@pytest.mark.parametrize(("value", "label"), [(0, "有码"), (1, "无码"), (2, "欧美"), (3, "FC2"), ("1", "无码"), (9, "")])
def test_movie_type_label(value, label) -> None:
    assert movie_record_to_item({"id": "a", "type": value}).category == label
