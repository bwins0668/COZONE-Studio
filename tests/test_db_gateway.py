"""Offline unit tests for the JavDB API gateway endpoints (B3).

Everything is served by a local fake gateway that reproduces the envelope
shapes from research-v089 (A00 §4 plus A01/A02/A03 details):

- success envelope ``{"success": 1, "action": None, "message": "", "data": {...}}``
  with flat keys inside ``data`` (``data.reviews`` / ``data.magnets`` /
  ``data.lists`` / ``data.user``);
- error envelopes ``{"success": 0, "action": ..., "message": ...}`` including
  the with/without-token ``JWTVerificationError`` branch (A00 §3);
- reviews carry no pagination metadata: the last page is detected by
  ``len(rows) < limit`` (A01).

The fake gateway replaces ``client._session`` directly (same offline pattern
as tests/test_javdb_api.py), so no request ever leaves this process and the
real jdforrepam.com host is never contacted.
"""

from __future__ import annotations

import json
import re
from dataclasses import FrozenInstanceError
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from requests.cookies import RequestsCookieJar

from cozone.core.javdb_api import (
    JavdbApiClient,
    JavdbApiError,
    enrich_detail_result,
    magnet_records_to_magnets,
    related_list_records_to_related_lists,
    review_records_to_reviews,
    user_record_to_user_info,
)
from cozone.core.javdb_models import (
    JavdbDetailResult,
    JavdbMagnet,
    JavdbPageState,
    JavdbRelatedList,
    JavdbReview,
    JavdbUserInfo,
)

_SIG_RE = re.compile(r"^\d+\.[a-z0-9]{10}\.[0-9a-f]{32}$")

_TOKEN = "tok-1"

# --------------------------------------------------------------------- fixtures
def _ok(data: dict[str, Any]) -> dict[str, Any]:
    return {"success": 1, "action": None, "message": "", "data": data}


def _err(action: str, message: str) -> dict[str, Any]:
    return {"success": 0, "action": action, "message": message, "data": None}


def _review(idx: int, **overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": 1000 + idx,
        "user_id": 2000 + idx,
        "username": f"用户{idx:02d}",
        "watched_count": 3,
        "status": "watched",
        "status_title": "看過",
        "score": "4.5",
        "content": f"評論內容 {idx}",
        "likes_count": idx,
        "liked": None,
        "created_at": 1767225600 + idx * 3600,
    }
    row.update(overrides)
    return row


_MAGNET_CN = {
    "name": "ABW-359-C 中文組織版",
    "hash": "0e1a2b3c4d5e6f7089a0b1c2d3e4f5061728394a",
    "size": 5120,
    "cnsub": True,
    "hd": True,
    "files_count": 3,
    "created_at": "2026-03-15T12:34:56+08:00",
    "pikpak_url": None,
}
_MAGNET_4K = {
    "name": "ABW-359 4K無字幕",
    "hash": "ABCDEF0123456789ABCDEF0123456789ABCDEF01",
    "size": 20480,
    "cnsub": False,
    "hd": False,
    "files_count": 1,
    "created_at": "2026-03-14",
    "pikpak_url": "https://www.pikpak.com/s/abc123",
}
# A02 §5.4 drift shapes: string numbers and numeric booleans.
_MAGNET_DRIFT = {
    "name": "ABW-359 磁力變體",
    "hash": "ffffffffffffffffffffffffffffffffffffffff",
    "size": "10240",
    "cnsub": 1,
    "hd": "0",
    "files_count": "2",
    "created_at": 1767225600,
    "pikpak_url": "",
}

_LIST_CARD_MAIN = {
    "id": 12345,
    "name": "宮下玲奈作品合集",
    "description": "個人向片單，持續更新",
    "movies_count": 12,
    "views_count": 8900,
    "collections_count": 45,
    "is_default": False,
    "created_at": "2026-02-01",
}
_LIST_CARD_2026 = {
    "id": "67890",
    "name": "2026 高分榜",
    "description": "",
    "movies_count": 30,
    "views_count": 120000,
    "collections_count": 900,
}

_USER_RECORD = {
    "id": 99,
    "username": "tester",
    "email": "tester@example.com",
    "is_vip": True,
    "vip_expired_at": "2026-12-31",
    "want_watch_count": 18,
    "watched_count": 42,
    "share_url": "https://javdb.com/users/99",
    "promotion_code": "PC1",
    "checkin_days": 3,
    "last_checkin_at": "2026-03-01",
}


class _FakeResponse:
    """Minimal requests.Response stand-in (same shape as tests/test_javdb_api.py)."""

    def __init__(self, payload: Any, status_code: int = 200) -> None:
        self.status_code = status_code
        self._content = json.dumps(payload).encode("utf-8")

    @property
    def content(self) -> bytes:
        return self._content

    def close(self) -> None:
        return None


class _FakeGateway:
    """Local stand-in for the signed JavDB API gateway (offline, no real network).

    Routes reproduce A00 §4:
        GET /api/v1/movies/{id}/reviews   -> data.reviews (paged server-side)
        GET /api/v1/movies/{id}/magnets   -> data.magnets
        GET /api/v1/lists/related?movie_id=... -> data.lists (+ current_page)
        GET /api/v1/users                 -> data.user (token gated)
    Unknown movie ids answer with a ResourceNotFound error envelope; per-path
    ``failures``/``http_status`` force error envelopes / raw HTTP statuses; the
    jdsignature header is validated like the real signed route.
    """

    def __init__(self) -> None:
        self.reviews: dict[str, list[dict[str, Any] | None]] = {}
        self.magnets: dict[str, list[dict[str, Any] | None]] = {}
        self.lists: dict[str, list[dict[str, Any]]] = {}
        self.users_payload: dict[str, Any] | None = None
        self.failures: dict[str, dict[str, Any]] = {}
        self.http_status: dict[str, int] = {}
        self.token_required: set[str] = {"/api/v1/users"}
        self.calls: list[dict[str, Any]] = []
        self.cookies = RequestsCookieJar()
        self.trust_env = False

    # ---------------------------------------------- requests.Session interface
    def request(self, method: str, url: str, **kwargs: Any) -> _FakeResponse:
        split = urlsplit(url)
        path = split.path
        query = {key: values[0] for key, values in parse_qs(split.query).items()}
        headers = kwargs.get("headers") or {}
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "verify": kwargs.get("verify"),
                "allow_redirects": kwargs.get("allow_redirects"),
                "params": kwargs.get("params"),
                "timeout": kwargs.get("timeout"),
            }
        )
        if not _SIG_RE.match(headers.get("jdsignature", "")):
            return _FakeResponse(_err("InvalidSignature", "簽名缺失或格式錯誤"))
        if path in self.failures:
            return _FakeResponse(self.failures[path])
        if path in self.http_status:
            return _FakeResponse(_err("ResourceNotFound", "資源不存在"), status_code=self.http_status[path])
        if path in self.token_required and not headers.get("authorization"):
            return _FakeResponse(_err("JWTVerificationError", "請登錄帳號"))

        if path == "/api/v1/users":
            return _FakeResponse(_ok(self.users_payload or {}))
        if path == "/api/v1/lists/related":
            movie_id = query.get("movie_id", "")
            if movie_id not in self.lists:
                return _FakeResponse(_err("ResourceNotFound", "影片不存在"))
            return _FakeResponse(_ok({"lists": self.lists.get(movie_id, []), "current_page": 1}))
        if path.endswith("/reviews"):
            movie_id = path.split("/")[4]
            rows = self.reviews.get(movie_id)
            if rows is None:
                return _FakeResponse(_err("ResourceNotFound", "影片不存在"))
            page = max(1, int(query.get("page", "1")))
            limit = max(1, int(query.get("limit", "20")))
            start = (page - 1) * limit
            return _FakeResponse(_ok({"reviews": rows[start : start + limit]}))
        if path.endswith("/magnets"):
            movie_id = path.split("/")[4]
            rows = self.magnets.get(movie_id)
            if rows is None:
                return _FakeResponse(_err("ResourceNotFound", "影片不存在"))
            return _FakeResponse(_ok({"magnets": rows}))
        raise AssertionError(f"unexpected gateway request: {method} {url}")

    def close(self) -> None:
        return None


def _make_server() -> _FakeGateway:
    server = _FakeGateway()
    # A01 mock001: 35 comments -> page1 = 20 (full), page2 = 15 (last), page3 = 0.
    server.reviews["mock001"] = [_review(i) for i in range(35)]
    server.reviews["mock002"] = []  # A01 mock002: no comments yet
    server.reviews["mock003"] = [_review(0), None, _review(2), None, _review(4)]  # null rows mixed in
    server.reviews["mock004"] = [  # A01 mock004 boundary shapes
        _review(0, score=0, content="", created_at="2026-01-02", liked=False)
    ]
    server.reviews["mock006"] = [
        _review(0, liked=True),
        _review(1, liked=1),
        _review(2, liked="true"),
        _review(3, liked="0"),
    ]
    # A02 mock002 magnets; mock003 mixes a null row; mock004 uses drift shapes.
    server.magnets["mock001"] = [dict(_MAGNET_CN), dict(_MAGNET_4K)]
    server.magnets["mock002"] = []
    server.magnets["mock003"] = [None, dict(_MAGNET_CN)]
    server.magnets["mock004"] = [dict(_MAGNET_DRIFT)]
    # A03 mock001: two list cards; mock002: none.
    server.lists["mock001"] = [dict(_LIST_CARD_MAIN), dict(_LIST_CARD_2026)]
    server.lists["mock002"] = []
    server.users_payload = {"user": dict(_USER_RECORD)}
    return server


def _make_client(server: _FakeGateway) -> JavdbApiClient:
    client = JavdbApiClient()
    client._session = server
    return client


# ------------------------------------------------------------------ movie_reviews
def test_reviews_page1_returns_full_page_and_request_shape() -> None:
    server = _make_server()
    client = _make_client(server)
    reviews = client.movie_reviews("mock001")
    assert len(reviews) == 20
    assert all(isinstance(review, JavdbReview) for review in reviews)
    assert reviews[0].id == "1000" and reviews[19].id == "1019"
    call = server.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == "https://jdforrepam.com/api/v1/movies/mock001/reviews?page=1&limit=20"
    assert _SIG_RE.match(call["headers"]["jdsignature"])
    assert call["headers"]["accept"] == "application/json"
    assert call["verify"] is True
    assert call["allow_redirects"] is False
    assert call["params"] is None


def test_reviews_page2_is_partial_last_page() -> None:
    server = _make_server()
    client = _make_client(server)
    reviews = client.movie_reviews("mock001", page=2)
    # A01: no pagination metadata — a short page (len < limit) marks the last one.
    assert 0 < len(reviews) < 20
    assert len(reviews) == 15
    assert reviews[0].id == "1020" and reviews[-1].id == "1034"
    assert server.calls[0]["url"].endswith("page=2&limit=20")


def test_reviews_page_beyond_end_returns_empty() -> None:
    server = _make_server()
    client = _make_client(server)
    assert client.movie_reviews("mock001", page=3) == ()
    assert client.movie_reviews("mock001", page=99) == ()


def test_reviews_custom_limit_slices_server_side() -> None:
    server = _make_server()
    client = _make_client(server)
    reviews = client.movie_reviews("mock001", page=2, limit=5)
    assert [review.id for review in reviews] == ["1005", "1006", "1007", "1008", "1009"]
    assert server.calls[0]["url"].endswith("page=2&limit=5")


def test_reviews_null_rows_are_filtered() -> None:
    server = _make_server()
    client = _make_client(server)
    reviews = client.movie_reviews("mock003")
    assert [review.id for review in reviews] == ["1000", "1002", "1004"]


def test_reviews_created_at_unix_seconds_converted_to_iso() -> None:
    server = _make_server()
    client = _make_client(server)
    reviews = client.movie_reviews("mock001")
    assert reviews[0].created_at == "2026-01-01 00:00:00"
    assert reviews[1].created_at == "2026-01-01 01:00:00"


def test_reviews_created_at_string_form_passes_through() -> None:
    server = _make_server()
    client = _make_client(server)
    reviews = client.movie_reviews("mock004")
    assert reviews[0].created_at == "2026-01-02"


def test_reviews_score_is_kept_as_text() -> None:
    server = _make_server()
    client = _make_client(server)
    assert client.movie_reviews("mock001")[0].score == "4.5"
    assert isinstance(client.movie_reviews("mock001")[0].score, str)
    assert client.movie_reviews("mock004")[0].score == "0"


def test_reviews_field_mapping() -> None:
    server = _make_server()
    client = _make_client(server)
    review = client.movie_reviews("mock001")[0]
    assert review.id == "1000"
    assert review.user_id == "2000"
    assert review.username == "用户00"
    assert review.content == "評論內容 0"
    assert review.likes_count == 0
    assert review.liked is False  # null liked (not logged in) -> False
    assert review.status_title == "看過"


def test_reviews_liked_loose_boolean_shapes() -> None:
    server = _make_server()
    client = _make_client(server)
    reviews = client.movie_reviews("mock006")
    assert [review.liked for review in reviews] == [True, True, True, False]


def test_reviews_empty_movie_returns_empty_tuple() -> None:
    server = _make_server()
    client = _make_client(server)
    assert client.movie_reviews("mock002") == ()


def test_reviews_unknown_movie_maps_network_error() -> None:
    server = _make_server()
    client = _make_client(server)
    with pytest.raises(JavdbApiError) as excinfo:
        client.movie_reviews("mock005")
    assert excinfo.value.state == JavdbPageState.NETWORK_ERROR
    assert excinfo.value.action == "ResourceNotFound"


def test_reviews_parameter_invalid_envelope_maps_network_error() -> None:
    server = _make_server()
    server.failures["/api/v1/movies/mock001/reviews"] = _err("ParameterInvalid", "參數錯誤")
    client = _make_client(server)
    with pytest.raises(JavdbApiError) as excinfo:
        client.movie_reviews("mock001")
    assert excinfo.value.state == JavdbPageState.NETWORK_ERROR
    assert excinfo.value.action == "ParameterInvalid"
    assert excinfo.value.message == "參數錯誤"


def test_reviews_jwt_error_without_token_maps_unauthenticated() -> None:
    server = _make_server()
    server.failures["/api/v1/movies/mock001/reviews"] = _err("JWTVerificationError", "請登錄帳號")
    client = _make_client(server)
    with pytest.raises(JavdbApiError) as excinfo:
        client.movie_reviews("mock001")
    assert excinfo.value.state == JavdbPageState.UNAUTHENTICATED


def test_reviews_jwt_error_with_token_maps_session_expired() -> None:
    server = _make_server()
    server.failures["/api/v1/movies/mock001/reviews"] = _err("JWTVerificationError", "請登錄帳號")
    client = _make_client(server)
    client.set_token(_TOKEN)
    with pytest.raises(JavdbApiError) as excinfo:
        client.movie_reviews("mock001")
    assert excinfo.value.state == JavdbPageState.SESSION_EXPIRED


@pytest.mark.parametrize("bad_id", ["", "bad/id", "id with space", "x" * 65])
def test_reviews_invalid_movie_id_rejected_before_request(bad_id: str) -> None:
    server = _make_server()
    client = _make_client(server)
    with pytest.raises(JavdbApiError) as excinfo:
        client.movie_reviews(bad_id)
    assert excinfo.value.state == JavdbPageState.NETWORK_ERROR
    assert excinfo.value.message == "无效的影片 ID"
    assert server.calls == []  # never reaches the transport


# ------------------------------------------------------------------ movie_magnets
def test_magnets_returns_entries_with_all_fields() -> None:
    server = _make_server()
    client = _make_client(server)
    magnets = client.movie_magnets("mock001")
    assert len(magnets) == 2
    assert all(isinstance(magnet, JavdbMagnet) for magnet in magnets)
    first = magnets[0]
    assert first.name == "ABW-359-C 中文組織版"
    assert first.hash == "0e1a2b3c4d5e6f7089a0b1c2d3e4f5061728394a"
    assert first.size == 5120
    assert first.cnsub is True
    assert first.hd is True
    assert first.files_count == 3
    assert first.created_at == "2026-03-15T12:34:56+08:00"  # verbatim, no truncation
    assert first.pikpak_url == ""  # null -> empty text


def test_magnets_magnet_uri_is_assembled_client_side() -> None:
    server = _make_server()
    client = _make_client(server)
    magnets = client.movie_magnets("mock001")
    assert magnets[0].magnet_uri == "magnet:?xt=urn:btih:0e1a2b3c4d5e6f7089a0b1c2d3e4f5061728394a"
    # Mixed-case hash is preserved verbatim (urn:btih is case-insensitive).
    assert magnets[1].magnet_uri == "magnet:?xt=urn:btih:ABCDEF0123456789ABCDEF0123456789ABCDEF01"


def test_magnets_request_has_no_query_and_full_path() -> None:
    server = _make_server()
    client = _make_client(server)
    client.movie_magnets("mock001")
    call = server.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == "https://jdforrepam.com/api/v1/movies/mock001/magnets"
    assert _SIG_RE.match(call["headers"]["jdsignature"])


def test_magnets_size_stays_raw_mib_value() -> None:
    server = _make_server()
    client = _make_client(server)
    magnets = client.movie_magnets("mock001")
    assert magnets[0].size == 5120  # MiB unit per A02, never multiplied/converted
    assert magnets[1].size == 20480
    drift = client.movie_magnets("mock004")[0]
    assert drift.size == 10240  # "10240" string drift still parses to the raw value


def test_magnets_loose_boolean_and_count_shapes() -> None:
    server = _make_server()
    client = _make_client(server)
    drift = client.movie_magnets("mock004")[0]
    assert drift.cnsub is True  # numeric 1
    assert drift.hd is False  # string "0"
    assert drift.files_count == 2  # string "2"


def test_magnets_null_rows_are_filtered() -> None:
    server = _make_server()
    client = _make_client(server)
    magnets = client.movie_magnets("mock003")
    assert len(magnets) == 1
    assert magnets[0].hash == _MAGNET_CN["hash"]


def test_magnets_empty_movie_returns_empty_tuple() -> None:
    server = _make_server()
    client = _make_client(server)
    assert client.movie_magnets("mock002") == ()


def test_magnets_unknown_movie_maps_network_error() -> None:
    server = _make_server()
    client = _make_client(server)
    with pytest.raises(JavdbApiError) as excinfo:
        client.movie_magnets("mock005")
    assert excinfo.value.state == JavdbPageState.NETWORK_ERROR
    assert excinfo.value.action == "ResourceNotFound"


def test_magnets_http_error_status_maps_network_error() -> None:
    server = _make_server()
    server.http_status["/api/v1/movies/mock001/magnets"] = 404
    client = _make_client(server)
    with pytest.raises(JavdbApiError) as excinfo:
        client.movie_magnets("mock001")
    assert excinfo.value.state == JavdbPageState.NETWORK_ERROR
    assert excinfo.value.message == "JavDB API HTTP 404"
    assert excinfo.value.status_code == 404


def test_magnets_pikpak_url_string_is_kept() -> None:
    server = _make_server()
    client = _make_client(server)
    assert client.movie_magnets("mock001")[1].pikpak_url == "https://www.pikpak.com/s/abc123"


def test_magnets_invalid_movie_id_rejected_before_request() -> None:
    server = _make_server()
    client = _make_client(server)
    with pytest.raises(JavdbApiError):
        client.movie_magnets("../escape")
    assert server.calls == []


# ------------------------------------------------------------------ related_lists
def test_related_lists_returns_cards_with_all_fields() -> None:
    server = _make_server()
    client = _make_client(server)
    cards = client.related_lists("mock001")
    assert len(cards) == 2
    assert all(isinstance(card, JavdbRelatedList) for card in cards)
    main = cards[0]
    assert main.id == "12345"  # numeric id normalized to text
    assert main.name == "宮下玲奈作品合集"
    assert main.description == "個人向片單，持續更新"
    assert main.movies_count == 12
    assert main.views_count == 8900
    assert main.collections_count == 45
    assert cards[1].id == "67890"
    assert cards[1].description == ""


def test_related_lists_request_shape() -> None:
    server = _make_server()
    client = _make_client(server)
    client.related_lists("mock001")
    call = server.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == "https://jdforrepam.com/api/v1/lists/related?movie_id=mock001"
    assert _SIG_RE.match(call["headers"]["jdsignature"])


def test_related_lists_envelope_uses_lists_key_not_movie_family() -> None:
    # A03: the lists envelope must not be swallowed by the movie-record key
    # family ("movies"/"items"/...) — data only carries "lists" + "current_page".
    server = _make_server()
    client = _make_client(server)
    cards = client.related_lists("mock001")
    assert len(cards) == 2
    rows = related_list_records_to_related_lists(
        {"current_page": 1, "movies": [{"id": "m1", "title": "影片卡"}], "lists": [{"id": "L1", "name": "片单"}]}
    )
    assert [card.id for card in rows] == ["L1"]


def test_related_lists_empty_movie_returns_empty_tuple() -> None:
    server = _make_server()
    client = _make_client(server)
    assert client.related_lists("mock002") == ()


def test_related_lists_unknown_movie_maps_network_error() -> None:
    server = _make_server()
    client = _make_client(server)
    with pytest.raises(JavdbApiError) as excinfo:
        client.related_lists("mock005")
    assert excinfo.value.state == JavdbPageState.NETWORK_ERROR
    assert excinfo.value.action == "ResourceNotFound"


def test_related_lists_token_gate_without_and_with_token() -> None:
    server = _make_server()
    server.token_required.add("/api/v1/lists/related")
    client = _make_client(server)
    with pytest.raises(JavdbApiError) as excinfo:
        client.related_lists("mock001")
    assert excinfo.value.state == JavdbPageState.UNAUTHENTICATED
    client.set_token(_TOKEN)
    server.failures["/api/v1/lists/related"] = _err("JWTVerificationError", "請登錄帳號")
    with pytest.raises(JavdbApiError) as excinfo:
        client.related_lists("mock001")
    assert excinfo.value.state == JavdbPageState.SESSION_EXPIRED


def test_related_lists_parameter_invalid_envelope() -> None:
    server = _make_server()
    server.failures["/api/v1/lists/related"] = _err("ParameterInvalid", "參數錯誤")
    client = _make_client(server)
    with pytest.raises(JavdbApiError) as excinfo:
        client.related_lists("mock001")
    assert excinfo.value.state == JavdbPageState.NETWORK_ERROR
    assert excinfo.value.action == "ParameterInvalid"


def test_related_lists_invalid_movie_id_rejected_before_request() -> None:
    server = _make_server()
    client = _make_client(server)
    with pytest.raises(JavdbApiError):
        client.related_lists("no slash")
    assert server.calls == []


# --------------------------------------------------------------------- user_info
def test_user_info_with_token_returns_nested_user_profile() -> None:
    server = _make_server()
    client = _make_client(server)
    client.set_token(_TOKEN)
    info = client.user_info()
    assert isinstance(info, JavdbUserInfo)
    assert info.username == "tester"
    assert info.email == "tester@example.com"
    assert info.is_vip is True
    assert info.vip_expired_at == "2026-12-31"
    assert info.want_watch_count == 18
    assert info.watched_count == 42
    call = server.calls[0]
    assert call["url"] == "https://jdforrepam.com/api/v1/users"
    assert call["headers"]["authorization"] == _TOKEN
    assert _SIG_RE.match(call["headers"]["jdsignature"])


def test_user_info_without_token_maps_unauthenticated() -> None:
    server = _make_server()
    client = _make_client(server)
    with pytest.raises(JavdbApiError) as excinfo:
        client.user_info()
    assert excinfo.value.state == JavdbPageState.UNAUTHENTICATED
    assert excinfo.value.message == "請登錄帳號"
    assert excinfo.value.action == "JWTVerificationError"


def test_user_info_with_token_jwt_error_maps_session_expired() -> None:
    server = _make_server()
    server.failures["/api/v1/users"] = _err("JWTVerificationError", "令牌已過期")
    client = _make_client(server)
    client.set_token(_TOKEN)
    with pytest.raises(JavdbApiError) as excinfo:
        client.user_info()
    assert excinfo.value.state == JavdbPageState.SESSION_EXPIRED


def test_user_info_flat_payload_fallback() -> None:
    server = _make_server()
    server.users_payload = {"username": "flatuser", "email": "flat@example.com", "is_vip": 0}
    client = _make_client(server)
    client.set_token(_TOKEN)
    info = client.user_info()
    assert info.username == "flatuser"
    assert info.email == "flat@example.com"
    assert info.is_vip is False


def test_user_info_parameter_invalid_envelope() -> None:
    server = _make_server()
    server.failures["/api/v1/users"] = _err("ParameterInvalid", "參數錯誤")
    client = _make_client(server)
    with pytest.raises(JavdbApiError) as excinfo:
        client.user_info()
    assert excinfo.value.state == JavdbPageState.NETWORK_ERROR
    assert excinfo.value.action == "ParameterInvalid"


# -------------------------------------------------------- JavdbDetailResult extras
def test_detail_result_new_fields_default_to_empty() -> None:
    result = JavdbDetailResult(state=JavdbPageState.OK)
    assert result.release_date == ""
    assert result.preview_images == ()
    assert result.related == ()
    assert result.actor_movies == ()


def test_enrich_detail_result_v4_nested_payload() -> None:
    base = JavdbDetailResult(state=JavdbPageState.OK, message="m0")
    payload = {
        "share_info": {"share_url": "https://javdb.com/v/qKm3Yv"},
        "show_vip_banner": True,
        "movie": {
            "id": "qKm3Yv",
            "number": "ABW-359",
            "title": "宮下玲奈 助初",
            "release_date": "2026-03-01",
            "preview_images": [
                {"large_url": "https://cdn.example.com/p1_large.jpg", "thumb_url": "https://cdn.example.com/p1_thumb.jpg"},
                "https://cdn.example.com/p2.jpg",
            ],
            "relative_movies": [
                {"id": "r1", "number": "ABW-100", "title": "相关一"},
                {"id": "r2", "title": "相关二", "cover_url": "https://cdn.example.com/r2.jpg"},
            ],
            "actor_movies": [{"id": "a1", "number": "MIDE-001", "title": "同演一"}],
        },
    }
    result = enrich_detail_result(base, payload)
    assert result.state is JavdbPageState.OK
    assert result.message == "m0"
    assert result.release_date == "2026-03-01"
    # dual form: dicts resolve to large_url, plain strings pass through
    assert result.preview_images == ("https://cdn.example.com/p1_large.jpg", "https://cdn.example.com/p2.jpg")
    # related/actor movies reuse the movie-list card mapping
    assert [item.vod_id for item in result.related] == ["r1", "r2"]
    assert result.related[0].key == "javdb:r1"
    assert result.related[0].title == "ABW-100 相关一"
    assert result.related[1].poster_url == "https://cdn.example.com/r2.jpg"
    assert [item.vod_id for item in result.actor_movies] == ["a1"]
    assert result.actor_movies[0].detail_url == "https://javdb.com/v/a1"
    # the base result stays untouched (frozen dataclass, new instance returned)
    assert base.preview_images == () and base.related == () and base.actor_movies == ()


def test_enrich_detail_result_flat_movie_payload() -> None:
    base = JavdbDetailResult(state=JavdbPageState.OK)
    result = enrich_detail_result(
        base,
        {"id": "x1", "release_date": "2025-12-31", "actor_movies": [{"id": "a1", "title": "T"}]},
    )
    assert result.release_date == "2025-12-31"
    assert result.preview_images == ()
    assert result.related == ()
    assert len(result.actor_movies) == 1


def test_enrich_detail_result_keeps_empty_defaults_for_classic_payload() -> None:
    base = JavdbDetailResult(state=JavdbPageState.NO_ONLINE_SOURCE, message="classic")
    result = enrich_detail_result(base, {"id": "e8Vr1p", "title": "Classic shape"})
    assert result is not base
    assert result.state is JavdbPageState.NO_ONLINE_SOURCE
    assert result.message == "classic"
    assert result.release_date == ""
    assert result.preview_images == ()
    assert result.related == ()
    assert result.actor_movies == ()


def test_enrich_detail_result_preview_images_fallback_to_thumb() -> None:
    result = enrich_detail_result(
        JavdbDetailResult(state=JavdbPageState.OK),
        {"preview_images": [{"thumb_url": "https://cdn.example.com/t.jpg"}, ""]},
    )
    assert result.preview_images == ("https://cdn.example.com/t.jpg",)


def test_enrich_detail_result_skips_related_rows_without_id() -> None:
    result = enrich_detail_result(
        JavdbDetailResult(state=JavdbPageState.OK),
        {"relative_movies": [{"id": "ok1", "title": "有ID"}, {"title": "缺ID"}, None, "scalar"]},
    )
    assert len(result.related) == 1
    assert result.related[0].vod_id == "ok1"


# --------------------------------------------------------------- model contract
def test_gateway_models_defaults() -> None:
    assert JavdbReview() == JavdbReview(
        id="", user_id="", username="", content="", score="", likes_count=0, liked=False, created_at="", status_title=""
    )
    magnet = JavdbMagnet()
    assert magnet == JavdbMagnet(
        name="", hash="", size=0, cnsub=False, hd=False, files_count=0, created_at="", pikpak_url=""
    )
    assert magnet.magnet_uri == ""
    assert JavdbRelatedList() == JavdbRelatedList(
        id="", name="", description="", movies_count=0, views_count=0, collections_count=0
    )
    assert JavdbUserInfo() == JavdbUserInfo(
        username="", email="", is_vip=False, vip_expired_at="", want_watch_count=0, watched_count=0
    )


def test_gateway_models_are_frozen() -> None:
    with pytest.raises(FrozenInstanceError):
        JavdbMagnet(hash="x").hash = "y"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        JavdbReview(id="1").id = "2"  # type: ignore[misc]


def test_magnet_model_magnet_uri_property() -> None:
    magnet = JavdbMagnet(hash="0e1a2b3c4d5e6f7089a0b1c2d3e4f5061728394a", size=5120)
    assert magnet.magnet_uri == "magnet:?xt=urn:btih:0e1a2b3c4d5e6f7089a0b1c2d3e4f5061728394a"


# --------------------------------------------------------------- mapper contract
def test_gateway_mappers_tolerate_missing_or_malformed_keys() -> None:
    assert review_records_to_reviews({}) == []
    assert review_records_to_reviews({"reviews": None}) == []
    assert review_records_to_reviews({"reviews": "nope"}) == []
    assert review_records_to_reviews({"reviews": [None, 42, {}]}) == [JavdbReview()]
    assert magnet_records_to_magnets({"magnets": None}) == []
    assert magnet_records_to_magnets({"movies": [dict(_MAGNET_CN)]}) == []
    assert related_list_records_to_related_lists({}) == []
    assert user_record_to_user_info({}) == JavdbUserInfo()


def test_magnet_records_dual_created_at_forms() -> None:
    magnets = magnet_records_to_magnets(
        {"magnets": [{"hash": "abc", "created_at": 1767225600}, {"created_at": "2026-03-14"}]}
    )
    assert magnets[0].created_at == "2026-01-01 00:00:00"  # Unix seconds -> ISO text
    assert magnets[1].created_at == "2026-03-14"  # ISO text passes through


def test_review_records_normalize_numeric_ids_and_scores() -> None:
    reviews = review_records_to_reviews(
        {"reviews": [{"id": 7, "user_id": 8, "score": 4, "likes_count": "12", "created_at": 0}]}
    )
    assert reviews[0].id == "7"
    assert reviews[0].user_id == "8"
    assert reviews[0].score == "4"
    assert reviews[0].likes_count == 12
    assert reviews[0].created_at == ""  # non-positive timestamp -> empty
