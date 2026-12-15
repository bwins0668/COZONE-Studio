"""Offline loopback tests for cozone.core.vhub_p5_client (v1.1.1)."""
from __future__ import annotations

import ast
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from pathlib import Path
import socket
import threading
from typing import Any

import pytest

from cozone.core import vhub_p5_client as p5
from cozone.core.vhub_p5_client import (
    DEFAULT_P5_HOSTS,
    IV_DEFAULT,
    KEY_DEFAULT,
    P5AccountInfo,
    P5VodClient,
    P5_CATEGORIES,
    P5_SITE_KEY,
    P5_STATE_FILENAME,
    P5_UA,
    mask_oauth_id,
    p5_decrypt_payload,
    p5_encrypt_payload,
)

ROOT = Path(__file__).resolve().parents[1]
CLIENT_SRC_PATH = ROOT / "cozone" / "core" / "vhub_p5_client.py"

_SAMPLE_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
_SAMPLE_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"
_SAMPLE_WEBP = b"RIFF\x18\x00\x00\x00WEBPVP8 \x0c\x00\x00\x00\x00\x00\x00\x00"
_SAMPLE_GIF = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9"


def _xor_bytes(data: bytes, mask: bytes) -> bytes:
    return bytes(b ^ mask[i % len(mask)] for i, b in enumerate(data))


class _LoopbackP5Server:
    """In-process encrypted P5 mock API + cover server on 127.0.0.1."""

    def __init__(self, handler_fn: Any) -> None:
        self._handler_fn = handler_fn
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()

        parent = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _dispatch(self, method: str) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw_body = self.rfile.read(length) if length > 0 else b""
                decoded_body: Any = None
                if method == "POST" and raw_body:
                    try:
                        plain = p5_decrypt_payload(raw_body.decode("utf-8"))
                        decoded_body = json.loads(plain)
                    except Exception:  # noqa: BLE001
                        decoded_body = raw_body.decode("utf-8", errors="replace")
                rec = {
                    "method": method,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "raw_body": raw_body,
                    "body": decoded_body,
                }
                with parent._lock:
                    parent.requests.append(rec)

                status, resp_headers, resp_bytes = parent._handler_fn(rec)
                self.send_response(status)
                has_cl = False
                for k, v in (resp_headers or {}).items():
                    if k.lower() == "content-length":
                        has_cl = True
                    self.send_header(k, v)
                if not has_cl:
                    self.send_header("Content-Length", str(len(resp_bytes)))
                self.end_headers()
                if resp_bytes:
                    self.wfile.write(resp_bytes)

            def do_POST(self) -> None:  # noqa: N802
                self._dispatch("POST")

            def do_GET(self) -> None:  # noqa: N802
                self._dispatch("GET")

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2.0)


def _enc_json_resp(
    data_obj: Any,
    *,
    code: int = 200,
    message: str = "ok",
    status: int = 200,
    encrypt_data: bool = True,
) -> tuple[int, dict[str, str], bytes]:
    payload: dict[str, Any] = {"code": code, "message": message}
    if data_obj is not None:
        if encrypt_data:
            payload["data"] = p5_encrypt_payload(json.dumps(data_obj, ensure_ascii=False))
        else:
            payload["data"] = data_obj
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return status, {"Content-Type": "application/json;charset=UTF-8"}, raw


def _unused_loopback_url() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return f"http://127.0.0.1:{port}"


class _MockBackend:
    """Stateful P5 backend behavior shared across loopback tests."""

    def __init__(self, base_url_ref: list[str]) -> None:
        self.base_url_ref = base_url_ref
        self.users: dict[str, dict[str, Any]] = {}
        self.tokens: dict[str, str] = {}
        self.expired_tokens: set[str] = set()
        self.purchased_ids: set[str] = set()
        self.purchase_already_bought_500: set[str] = set()
        self.v2_empty_ids: set[str] = set()
        self.videos: dict[str, dict[str, Any]] = {}
        self.covers: dict[str, bytes] = {}
        self.cover_redirects: dict[str, str] = {}
        self.token_counter = 0

    @property
    def base_url(self) -> str:
        return self.base_url_ref[0]

    def _authed_oauth(self, req: dict[str, Any]) -> str | None:
        auth = req["headers"].get("authorization", "")
        if not auth.startswith("Bearer "):
            return None
        tok = auth[7:].strip()
        if tok in self.expired_tokens:
            return None
        return self.tokens.get(tok)

    def handle(self, req: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
        path = req["path"]
        body = req["body"] if isinstance(req["body"], dict) else {}

        if req["method"] == "GET":
            if path in self.cover_redirects:
                return 302, {"Location": self.cover_redirects[path]}, b""
            if path in self.covers:
                return 200, {"Content-Type": "application/octet-stream"}, self.covers[path]
            return 404, {"Content-Type": "text/plain"}, b"not found"

        if path == "/user/guest/register":
            oid = str(body.get("oauthId") or "")
            if oid and oid not in self.users:
                self.users[oid] = {
                    "oauth_id": oid,
                    "nickname": f"游客_{oid[:4]}",
                    "id": str(10000 + len(self.users)),
                    "totalCoin": 0,
                }
            return _enc_json_resp({"registered": True})

        if path == "/user/login/v2":
            oid = str(body.get("oauthId") or "")
            if oid not in self.users:
                return _enc_json_resp(None, code=404, message="账号不存在", status=404, encrypt_data=False)
            self.token_counter += 1
            tok = f"tok_{oid[:6]}_{self.token_counter:04d}_secretvalue"
            self.tokens[tok] = oid
            return _enc_json_resp({"token": tok})

        # Auth-gated endpoints below
        oid = self._authed_oauth(req)
        if oid is None:
            return _enc_json_resp(None, code=401, message="token expired", status=401, encrypt_data=False)

        user = self.users[oid]

        if path == "/user/userInfo":
            return _enc_json_resp(
                {
                    "id": user["id"],
                    "nickname": user["nickname"],
                    "totalCoin": user["totalCoin"],
                }
            )

        if path == "/video/list":
            is_free_only = body.get("isFree") == 1
            kw = str(body.get("title") or "").strip().casefold()
            page = int(body.get("page") or 1)
            page_size = int(body.get("pageSize") or 24)
            rows = []
            for vid, v in self.videos.items():
                if is_free_only and not v.get("isFree"):
                    continue
                if kw and kw not in str(v.get("title") or "").casefold():
                    continue
                rows.append(dict(v))
            total = len(rows)
            start = (page - 1) * page_size
            sliced = rows[start : start + page_size]
            pages = max(1, (total + page_size - 1) // page_size) if total else 1
            return _enc_json_resp({"list": sliced, "pages": pages, "total": total})

        if path == "/purchases/myVideo":
            page = int(body.get("page") or 1)
            page_size = int(body.get("pageSize") or 24)
            rows = []
            for vid in sorted(self.purchased_ids):
                v = self.videos.get(vid)
                if not v:
                    continue
                row = dict(v)
                row["videoLink"] = v.get("_purchased_link") or v.get("videoLink") or f"{self.base_url}/hls/{vid}/full.m3u8"
                rows.append(row)
            total = len(rows)
            start = (page - 1) * page_size
            sliced = rows[start : start + page_size]
            pages = max(1, (total + page_size - 1) // page_size) if total else 1
            return _enc_json_resp({"list": sliced, "pages": pages, "total": total})

        if path in ("/video/detail/v2", "/video/detail"):
            vid = str(body.get("id") or "")
            if path == "/video/detail/v2" and vid in self.v2_empty_ids:
                return _enc_json_resp({})
            v = self.videos.get(vid)
            if not v:
                return _enc_json_resp({})
            out = dict(v)
            if vid in self.purchased_ids and not out.get("videoLink") and not v.get("_hide_detail_link_when_purchased"):
                out["videoLink"] = v.get("_unlocked_link") or f"{self.base_url}/hls/{vid}/unlocked.m3u8"
            return _enc_json_resp(out)

        if path == "/purchases/purchase":
            vid = str(body.get("id") or "")
            if vid in self.purchase_already_bought_500:
                self.purchased_ids.add(vid)
                return _enc_json_resp(None, code=500, message="该视频已购买", status=500, encrypt_data=False)
            v = self.videos.get(vid) or {}
            cost = int(v.get("chargeAmount") or 0)
            if user["totalCoin"] < cost:
                return _enc_json_resp(None, code=500, message="余额不足", status=500, encrypt_data=False)
            user["totalCoin"] -= cost
            self.purchased_ids.add(vid)
            return _enc_json_resp({"purchased": True, "id": vid})

        return _enc_json_resp(None, code=404, message="unknown endpoint", status=404, encrypt_data=False)


@pytest.fixture
def mock_p5():
    base_ref = [""]
    backend = _MockBackend(base_ref)
    server = _LoopbackP5Server(backend.handle)
    base_ref[0] = server.base_url
    try:
        yield server, backend
    finally:
        server.close()


# ------------------------------------------------------------------ 1. Constants & Crypto
def test_constants_and_key_iv_dimensions():
    assert P5_SITE_KEY == "p5vod"
    assert P5_STATE_FILENAME == "db_p5_state.json"
    assert P5_UA == "okhttp/4.12.0"
    assert len(DEFAULT_P5_HOSTS) == 3
    assert all(h.startswith("https://") for h in DEFAULT_P5_HOSTS)
    assert len(KEY_DEFAULT) == 24
    assert len(IV_DEFAULT) == 16
    assert tuple(c.key for c in P5_CATEGORIES) == ("all", "free", "purchased")


@pytest.mark.parametrize(
    "sample",
    [
        "",
        "{}",
        "0123456789abcdef",  # exact 16-byte block boundary
        "0123456789abcdef0123456789abcdef",  # exact 32-byte boundary
        json.dumps({"title": "中文测试 ABC-123", "page": 1, "emoji": "🎬"}, ensure_ascii=False),
    ],
)
def test_aes192_cbc_pkcs7_roundtrip(sample: str):
    enc = p5_encrypt_payload(sample)
    raw = base64.b64decode(enc, validate=True)
    assert len(raw) >= 16 and len(raw) % 16 == 0
    assert p5_decrypt_payload(enc) == sample


def test_aes192_cbc_rejects_corrupt_ciphertext_and_bad_keys():
    with pytest.raises(ValueError):
        p5_decrypt_payload("")
    with pytest.raises(ValueError):
        p5_decrypt_payload("!!!not-base64!!!")
    with pytest.raises(ValueError):
        p5_decrypt_payload(base64.b64encode(b"short").decode("ascii"))
    # Flip last byte of valid ciphertext to break PKCS#7 padding
    enc = base64.b64decode(p5_encrypt_payload('{"ok":true}'))
    tampered = enc[:-1] + bytes([enc[-1] ^ 0xFF])
    with pytest.raises(ValueError):
        p5_decrypt_payload(base64.b64encode(tampered).decode("ascii"))
    with pytest.raises(ValueError):
        p5_encrypt_payload("{}", key=b"short", iv=IV_DEFAULT)
    with pytest.raises(ValueError):
        p5_encrypt_payload("{}", key=KEY_DEFAULT, iv=b"short")


# ------------------------------------------------------------------ 2. HTTP 500 business JSON
def test_call_api_parses_http_500_json_business_error(tmp_path: Path):
    def _handler(_req: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
        return _enc_json_resp(None, code=500, message="该视频已购买", status=500, encrypt_data=False)

    srv = _LoopbackP5Server(_handler)
    client = P5VodClient(
        hosts=(srv.base_url,),
        state_path=tmp_path / P5_STATE_FILENAME,
        allow_loopback_for_tests=True,
    )
    try:
        res = client.call_api("/purchases/purchase", {"id": 99, "type": 0})
        assert res["code"] == 500
        assert "已购买" in res["message"]
        assert srv.requests[0]["headers"]["user-agent"] == P5_UA
        assert "application/json" in srv.requests[0]["headers"]["content-type"]
        assert srv.requests[0]["body"] == {"id": 99, "type": 0}
    finally:
        client.close()
        srv.close()


# ------------------------------------------------------------------ 3. 3-Mirror Failover
def test_three_mirror_failover_network_and_undecryptable(tmp_path: Path):
    dead_host = _unused_loopback_url()

    def _corrupt_handler(_req: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
        raw = json.dumps({"code": 200, "data": "corrupt-not-valid-aes!!!"}).encode("utf-8")
        return 200, {"Content-Type": "application/json"}, raw

    def _healthy_handler(_req: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
        return _enc_json_resp({"ok": True, "mirror": 3})

    bad_srv = _LoopbackP5Server(_corrupt_handler)
    good_srv = _LoopbackP5Server(_healthy_handler)
    client = P5VodClient(
        hosts=(dead_host, bad_srv.base_url, good_srv.base_url),
        state_path=tmp_path / P5_STATE_FILENAME,
        timeout=(0.5, 1.0),
        allow_loopback_for_tests=True,
    )
    try:
        assert client.active_host == dead_host
        res = client.call_api("/ping", {"x": 1})
        assert res["data"] == {"ok": True, "mirror": 3}
        assert client.active_host == good_srv.base_url
        assert len(bad_srv.requests) == 1
        assert len(good_srv.requests) == 1
    finally:
        client.close()
        bad_srv.close()
        good_srv.close()


def test_call_api_no_retry_flag_does_not_rotate(tmp_path: Path):
    dead_host = _unused_loopback_url()
    good_srv = _LoopbackP5Server(lambda _r: _enc_json_resp({"ok": True}))
    client = P5VodClient(
        hosts=(dead_host, good_srv.base_url),
        state_path=tmp_path / P5_STATE_FILENAME,
        timeout=(0.4, 0.8),
        allow_loopback_for_tests=True,
    )
    try:
        with pytest.raises(RuntimeError):
            client.call_api("/ping", {}, _retry=False)
        assert client.active_host == dead_host
        assert len(good_srv.requests) == 0
    finally:
        client.close()
        good_srv.close()


# ------------------------------------------------------------------ 4. Guest Auth, Re-login & Persistence
def test_guest_auto_login_and_reuse_persisted_state(mock_p5, tmp_path: Path):
    srv, backend = mock_p5
    state_file = tmp_path / P5_STATE_FILENAME

    c1 = P5VodClient(hosts=(srv.base_url,), state_path=state_file, allow_loopback_for_tests=True)
    try:
        acct = c1.ensure_authenticated()
        assert len(acct.oauth_id) == 40
        assert acct.token
        assert acct.nickname.startswith("游客_")
        assert state_file.is_file()
        persisted = json.loads(state_file.read_text(encoding="utf-8"))
        assert persisted["schema"] == 1
        assert persisted["current_oauth"] == acct.oauth_id
        assert acct.oauth_id in persisted["accounts"]
        calls_after_login = len(srv.requests)

        # Second call reuses saved token without extra HTTP roundtrips
        acct2 = c1.ensure_authenticated()
        assert acct2.oauth_id == acct.oauth_id
        assert acct2.token == acct.token
        assert len(srv.requests) == calls_after_login
    finally:
        c1.close()

    # Fresh client instance reloads state atomically and reuses saved token
    c2 = P5VodClient(hosts=(srv.base_url,), state_path=state_file, allow_loopback_for_tests=True)
    try:
        before = len(srv.requests)
        acct3 = c2.ensure_authenticated()
        assert acct3.oauth_id == acct.oauth_id
        assert acct3.token == acct.token
        assert len(srv.requests) == before
    finally:
        c2.close()


def test_account_switch_delete_and_preferences_persist(mock_p5, tmp_path: Path):
    srv, backend = mock_p5
    state_file = tmp_path / P5_STATE_FILENAME
    hosts = (srv.base_url, "http://127.0.0.1:65432")
    client = P5VodClient(hosts=hosts, state_path=state_file, allow_loopback_for_tests=True)
    try:
        g1 = client.create_random_guest()
        # Reject short or whitespace oauth_id
        with pytest.raises(ValueError):
            client.switch_account("short123")
        with pytest.raises(ValueError):
            client.switch_account("has space 123456")

        custom_id = "customacct_1234567890"
        switched = client.switch_account(custom_id)
        assert switched.oauth_id == custom_id
        assert switched.token != g1.token
        saved_ids = [a.oauth_id for a in client.list_saved_accounts()]
        assert g1.oauth_id in saved_ids and custom_id in saved_ids

        # Update coin on server and verify refresh_account
        backend.users[custom_id]["totalCoin"] = "42.0"
        refreshed = client.refresh_account()
        assert refreshed.coin == 42

        # Preferences persist across reload
        client.set_auto_unlock(True)
        assert client.auto_unlock_enabled() is True
        client.set_preferred_host(hosts[1])
        assert client.active_host == hosts[1]

        # Delete current account falls back to remaining saved account
        assert client.remove_saved_account("nonexistent_id") is False
        assert client.remove_saved_account(custom_id) is True
        assert client.current_account is not None
        assert client.current_account.oauth_id == g1.oauth_id
        assert [a.oauth_id for a in client.list_saved_accounts()] == [g1.oauth_id]
    finally:
        client.close()

    reloaded = P5VodClient(hosts=hosts, state_path=state_file, allow_loopback_for_tests=True)
    try:
        assert reloaded.auto_unlock_enabled() is True
        assert reloaded.active_host == hosts[1]
        assert [a.oauth_id for a in reloaded.list_saved_accounts()] == [g1.oauth_id]
    finally:
        reloaded.close()


def test_auto_relogin_once_on_expired_token(mock_p5, tmp_path: Path):
    srv, backend = mock_p5
    backend.videos["101"] = {
        "id": 101,
        "title": "ABP-101 正常标题",
        "cover": "/img/101.jpg",
        "durationStr": "01:12:00",
        "isFree": 1,
        "chargeAmount": 0,
    }
    client = P5VodClient(
        hosts=(srv.base_url,),
        state_path=tmp_path / P5_STATE_FILENAME,
        allow_loopback_for_tests=True,
    )
    try:
        acct = client.ensure_authenticated()
        old_token = acct.token
        backend.expired_tokens.add(old_token)

        page, total_pages, total_count = client.fetch_catalog(mode="all")
        assert len(page.items) == 1
        assert total_pages == 1 and total_count == 1
        assert client.current_account is not None
        assert client.current_account.token != old_token
    finally:
        client.close()


# ------------------------------------------------------------------ 5. Token Redaction
def test_token_and_oauth_redaction(mock_p5, tmp_path: Path, caplog):
    srv, _backend = mock_p5
    assert mask_oauth_id("") == ""
    assert mask_oauth_id("abc") == "***"
    assert mask_oauth_id("12345678") == "12****78"
    long_oid = "abcdef1234567890fedcba0987654321deadbeef"
    masked = mask_oauth_id(long_oid)
    assert long_oid not in masked
    assert masked == "abcd****beef"

    info = P5AccountInfo(
        oauth_id=long_oid,
        token="super_secret_bearer_token_999",
        nickname="tester",
        user_id="77",
        coin=5,
        host=srv.base_url,
    )
    info_repr = repr(info)
    assert long_oid not in info_repr
    assert "super_secret_bearer_token_999" not in info_repr
    assert "abcd****beef" in info_repr

    client = P5VodClient(
        hosts=(srv.base_url,),
        state_path=tmp_path / P5_STATE_FILENAME,
        allow_loopback_for_tests=True,
    )
    try:
        with caplog.at_level(logging.DEBUG, logger=p5.__name__):
            acct = client.ensure_authenticated()
        joined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
        assert acct.oauth_id not in joined_logs
        assert acct.token not in joined_logs
    finally:
        client.close()


# ------------------------------------------------------------------ 6. Catalog Modes & Compliance Filtering
def test_catalog_all_free_purchased_modes_and_compliance_filter(mock_p5, tmp_path: Path):
    srv, backend = mock_p5
    backend.videos = {
        "1": {
            "id": 1,
            "title": "SSIS-001 免费测试影片",
            "cover": "/img/1.jpg",
            "durationStr": "45:20",
            "isFree": 1,
            "chargeAmount": 0,
            "videoLink": f"{srv.base_url}/hls/1/index.m3u8",
        },
        "2": {
            "id": 2,
            "title": "IPX-002 付费精品影片",
            "cover": f"{srv.base_url}/img/2.jpg",
            "duration": 3665,
            "isFree": 0,
            "chargeAmount": 12,
            "previewVideoLink": f"{srv.base_url}/hls/2/preview.m3u8",
        },
        "3": {
            "id": 3,
            "title": "MIDV-003 仅试看条目",
            "cover": "/img/3.jpg",
            "duration": 185,
            "isFree": 0,
            "chargeAmount": 0,
            "previewVideoLink": f"{srv.base_url}/hls/3/preview.m3u8",
        },
        "4": {
            "id": 4,
            "title": "违规标题偷拍内容应当被过滤",
            "cover": "/img/4.jpg",
            "isFree": 1,
            "chargeAmount": 0,
        },
    }
    backend.purchased_ids.add("2")

    client = P5VodClient(
        hosts=(srv.base_url,),
        state_path=tmp_path / P5_STATE_FILENAME,
        allow_loopback_for_tests=True,
    )
    try:
        # Mode: all (filters out trial-only id=3 and non-compliant id=4)
        page_all, pages_all, total_all = client.fetch_catalog(mode="all", page=1, page_size=24)
        assert page_all.site_key == P5_SITE_KEY
        assert pages_all == 1
        assert total_all == 4  # max(len(items)=2, server total=4)
        ids_all = [it.video_id for it in page_all.items]
        assert ids_all == ["1", "2"]
        by_id = {it.video_id: it for it in page_all.items}
        assert "3" not in by_id
        assert all(it.badge != "试看" for it in page_all.items)
        assert by_id["1"].badge == "免费"
        assert by_id["1"].code == "SSIS-001"
        assert by_id["1"].cover_url == f"{srv.base_url}/img/1.jpg"
        assert by_id["1"].direct_play_url == f"{srv.base_url}/hls/1/index.m3u8"
        assert by_id["2"].badge == "12币"
        assert by_id["2"].duration == "1:01:05"
        assert by_id["2"].code == "IPX-002"

        # Mode: free sends isFree=1 and keyword -> title
        page_free, _, _ = client.fetch_catalog(mode="free", keyword="SSIS-001")
        assert [it.video_id for it in page_free.items] == ["1"]
        last_list_req = [r for r in srv.requests if r["path"] == "/video/list"][-1]
        assert last_list_req["body"]["isFree"] == 1
        assert last_list_req["body"]["title"] == "SSIS-001"

        # Mode: purchased filters client-side by keyword.casefold()
        page_p1, _, _ = client.fetch_catalog(mode="purchased", keyword="ipx-002")
        assert len(page_p1.items) == 1
        assert page_p1.items[0].video_id == "2"
        assert page_p1.items[0].badge == "已购"

        page_p2, _, total_p2 = client.fetch_catalog(mode="purchased", keyword="does-not-match")
        assert len(page_p2.items) == 0
        assert total_p2 == 0
    finally:
        client.close()


def test_catalog_skips_all_trial_upstream_page_to_next_playable_page(mock_p5, tmp_path: Path):
    srv, backend = mock_p5
    backend.videos = {
        "10": {
            "id": 10,
            "title": "SSIS-010 仅试看 1",
            "cover": "/img/10.jpg",
            "durationStr": "17:39",
            "isFree": 0,
            "chargeAmount": 0,
        },
        "11": {
            "id": 11,
            "title": "MIAD-011 仅试看 2",
            "cover": "/img/11.jpg",
            "durationStr": "16:53",
            "isFree": 0,
            "chargeAmount": 0,
        },
        "12": {
            "id": 12,
            "title": "STARS-012 免费正片",
            "cover": "/img/12.jpg",
            "durationStr": "42:10",
            "isFree": 1,
            "chargeAmount": 0,
            "videoLink": f"{srv.base_url}/hls/12/full.m3u8",
        },
        "13": {
            "id": 13,
            "title": "SONE-013 金币正片",
            "cover": "/img/13.jpg",
            "durationStr": "1:06:36",
            "isFree": 0,
            "chargeAmount": 68,
        },
    }

    client = P5VodClient(
        hosts=(srv.base_url,),
        state_path=tmp_path / P5_STATE_FILENAME,
        allow_loopback_for_tests=True,
    )
    try:
        page_res, total_pages, _ = client.fetch_catalog(mode="all", page=1, page_size=2)
        assert page_res.page == 2
        assert total_pages == 2
        assert page_res.has_next is False
        assert [it.video_id for it in page_res.items] == ["12", "13"]
        assert [it.badge for it in page_res.items] == ["免费", "68币"]
        assert all(it.badge != "试看" for it in page_res.items)
    finally:
        client.close()


# ------------------------------------------------------------------ 7. Stream Resolution Priority
def test_resolve_stream_full_and_detail_v1_fallback(mock_p5, tmp_path: Path):
    srv, backend = mock_p5
    backend.videos["201"] = {
        "id": 201,
        "title": "STARS-201 完整直链",
        "videoLink": f"{srv.base_url}/hls/201/master.m3u8",
        "previewVideoLink": f"{srv.base_url}/hls/201/preview.m3u8",
    }
    backend.v2_empty_ids.add("201")  # Force /video/detail/v2 -> /video/detail fallback

    client = P5VodClient(
        hosts=(srv.base_url,),
        state_path=tmp_path / P5_STATE_FILENAME,
        allow_loopback_for_tests=True,
    )
    try:
        res, kind = client.resolve_stream("201")
        assert kind == "full"
        assert res.url == f"{srv.base_url}/hls/201/master.m3u8"
        assert res.preview_url == f"{srv.base_url}/hls/201/preview.m3u8"
        assert res.headers == {"User-Agent": P5_UA}
        assert res.is_hls is True
        assert res.code == "STARS-201"
        paths = [r["path"] for r in srv.requests]
        assert "/video/detail/v2" in paths and "/video/detail" in paths
    finally:
        client.close()


def test_resolve_stream_purchased_fallback(mock_p5, tmp_path: Path):
    srv, backend = mock_p5
    backend.videos["202"] = {
        "id": 202,
        "title": "PRED-202 已购兜底",
        "chargeAmount": 10,
        "videoLink": "",
        "previewVideoLink": f"{srv.base_url}/hls/202/preview.m3u8",
        "_hide_detail_link_when_purchased": True,
        "_purchased_link": f"{srv.base_url}/hls/202/purchased.m3u8",
    }
    backend.purchased_ids.add("202")

    client = P5VodClient(
        hosts=(srv.base_url,),
        state_path=tmp_path / P5_STATE_FILENAME,
        allow_loopback_for_tests=True,
    )
    try:
        res, kind = client.resolve_stream("202", allow_auto_unlock=False)
        assert kind == "purchased"
        assert res.url == f"{srv.base_url}/hls/202/purchased.m3u8"
        assert res.code == "PRED-202"
    finally:
        client.close()


def test_resolve_stream_auto_unlock_with_balance_and_500_already_bought(mock_p5, tmp_path: Path):
    srv, backend = mock_p5
    backend.videos["203"] = {
        "id": 203,
        "title": "CAWD-203 自动解锁",
        "chargeAmount": 15,
        "videoLink": "",
        "previewVideoLink": f"{srv.base_url}/hls/203/preview.m3u8",
        "_unlocked_link": f"{srv.base_url}/hls/203/unlocked.m3u8",
    }
    backend.videos["204"] = {
        "id": 204,
        "title": "SONE-204 服务端返回500已购买",
        "chargeAmount": 10,
        "videoLink": "",
        "_unlocked_link": f"{srv.base_url}/hls/204/unlocked.m3u8",
    }
    backend.purchase_already_bought_500.add("204")

    client = P5VodClient(
        hosts=(srv.base_url,),
        state_path=tmp_path / P5_STATE_FILENAME,
        allow_loopback_for_tests=True,
    )
    try:
        acct = client.ensure_authenticated()
        backend.users[acct.oauth_id]["totalCoin"] = 30

        res1, kind1 = client.resolve_stream("203", allow_auto_unlock=True)
        assert kind1 == "unlocked"
        assert res1.url == f"{srv.base_url}/hls/203/unlocked.m3u8"
        assert client.current_account is not None
        assert client.current_account.coin == 15

        # HTTP 500 with "已购买" is treated as already bought -> re-fetch detail -> unlocked
        res2, kind2 = client.resolve_stream("204", allow_auto_unlock=True)
        assert kind2 == "unlocked"
        assert res2.url == f"{srv.base_url}/hls/204/unlocked.m3u8"
    finally:
        client.close()


def test_resolve_stream_preview_when_insufficient_coin_or_disabled_and_empty_raises(mock_p5, tmp_path: Path):
    srv, backend = mock_p5
    backend.videos["205"] = {
        "id": 205,
        "title": "JUQ-205 余额不足试看",
        "chargeAmount": 50,
        "videoLink": "",
        "previewVideoLink": f"{srv.base_url}/hls/205/preview.m3u8",
    }
    backend.videos["206"] = {
        "id": 206,
        "title": "MIDE-206 无任何流地址",
        "chargeAmount": 0,
        "videoLink": "",
        "previewVideoLink": "",
    }

    client = P5VodClient(
        hosts=(srv.base_url,),
        state_path=tmp_path / P5_STATE_FILENAME,
        allow_loopback_for_tests=True,
    )
    try:
        acct = client.ensure_authenticated()
        backend.users[acct.oauth_id]["totalCoin"] = 5

        res, kind = client.resolve_stream("205", allow_auto_unlock=True)
        assert kind == "preview"
        assert res.url == f"{srv.base_url}/hls/205/preview.m3u8"
        assert res.candidates[0].label == "试看片段"
        assert not any(r["path"] == "/purchases/purchase" for r in srv.requests)

        with pytest.raises(RuntimeError, match="当前条目暂无可用在线流地址"):
            client.resolve_stream("206", allow_auto_unlock=False)
    finally:
        client.close()


# ------------------------------------------------------------------ 8. SSRF Protection
@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://127.0.0.1:8080/api",
        "http://10.0.0.1/internal",
        "http://192.168.1.10/admin",
        "http://169.254.169.254/latest/meta-data/",
        "https://instagram.com/video",
        "http://hidden.onion/api",
    ],
)
def test_ssrf_blocks_private_loopback_and_forbidden_hosts(tmp_path: Path, blocked_url: str):
    # allow_loopback_for_tests=False (production default) blocks loopback AND private IPs
    client = P5VodClient(
        hosts=(blocked_url,),
        state_path=tmp_path / P5_STATE_FILENAME,
        allow_loopback_for_tests=False,
    )
    try:
        with pytest.raises(ValueError):
            client.call_api("/video/list", {})
        with pytest.raises(ValueError):
            client.set_preferred_host(blocked_url)
        with pytest.raises(ValueError):
            client.fetch_cover(blocked_url)
    finally:
        client.close()


def test_ssrf_blocks_private_stream_url_and_cover_redirect(mock_p5, tmp_path: Path):
    srv, backend = mock_p5
    backend.videos["301"] = {
        "id": 301,
        "title": "SSRF-301 内网流地址",
        "videoLink": "http://10.20.30.40/secret.m3u8",
    }
    backend.cover_redirects["/img/ssrf.jpg"] = "http://169.254.169.254/latest/meta-data/"

    client = P5VodClient(
        hosts=(srv.base_url,),
        state_path=tmp_path / P5_STATE_FILENAME,
        allow_loopback_for_tests=True,
    )
    try:
        with pytest.raises(ValueError):
            client.resolve_stream("301")
        with pytest.raises(ValueError):
            client.fetch_cover(f"{srv.base_url}/img/ssrf.jpg")
    finally:
        client.close()


# ------------------------------------------------------------------ 9. Cover Fetch & Unmasking
@pytest.mark.parametrize("img_bytes", [_SAMPLE_JPEG, _SAMPLE_PNG, _SAMPLE_WEBP, _SAMPLE_GIF])
def test_fetch_cover_unmasks_all_supported_image_formats(mock_p5, tmp_path: Path, img_bytes: bytes):
    srv, backend = mock_p5
    mask = b"\x5a\xa5\x3c\xc3\x0f\xf0\x11\x22"
    masked_payload = _xor_bytes(img_bytes, mask)
    backend.covers["/img/masked.bin"] = masked_payload

    client = P5VodClient(
        hosts=(srv.base_url,),
        state_path=tmp_path / P5_STATE_FILENAME,
        allow_loopback_for_tests=True,
        cover_unmask_fn=lambda data: _xor_bytes(data, mask),
    )
    try:
        out = client.fetch_cover(f"{srv.base_url}/img/masked.bin")
        assert out == img_bytes
        get_reqs = [r for r in srv.requests if r["method"] == "GET"]
        assert get_reqs[-1]["headers"]["user-agent"] == P5_UA
    finally:
        client.close()


def test_fetch_cover_rejects_corrupt_bytes_and_caps_4mb(mock_p5, tmp_path: Path):
    srv, backend = mock_p5
    backend.covers["/img/corrupt.jpg"] = b"NOT_AN_IMAGE_PAYLOAD_123456"
    # Valid JPEG header followed by > 4 MB payload to verify streaming cap
    oversized = _SAMPLE_JPEG[:-2] + (b"\x00" * (4 * 1024 * 1024 + 128 * 1024))
    backend.covers["/img/huge.jpg"] = oversized

    client = P5VodClient(
        hosts=(srv.base_url,),
        state_path=tmp_path / P5_STATE_FILENAME,
        allow_loopback_for_tests=True,
        cover_unmask_fn=lambda data: data,
    )
    try:
        with pytest.raises(ValueError):
            client.fetch_cover(f"{srv.base_url}/img/corrupt.jpg")
        capped = client.fetch_cover(f"{srv.base_url}/img/huge.jpg")
        assert len(capped) == 4 * 1024 * 1024
        assert capped.startswith(b"\xff\xd8\xff")
    finally:
        client.close()


def test_fetch_cover_lazy_imports_vhub_p5_mask(mock_p5, tmp_path: Path, monkeypatch):
    srv, backend = mock_p5
    mask = b"\x77\x88\x99\xaa"
    backend.covers["/img/lazy.jpg"] = _xor_bytes(_SAMPLE_PNG, mask)

    import sys
    import types

    fake_mod = types.ModuleType("cozone.core.vhub_p5_mask")
    fake_mod.unmask_p5_cover_bytes = lambda data: _xor_bytes(data, mask)
    monkeypatch.setitem(sys.modules, "cozone.core.vhub_p5_mask", fake_mod)

    client = P5VodClient(
        hosts=(srv.base_url,),
        state_path=tmp_path / P5_STATE_FILENAME,
        allow_loopback_for_tests=True,
        cover_unmask_fn=None,
    )
    try:
        assert client.fetch_cover(f"{srv.base_url}/img/lazy.jpg") == _SAMPLE_PNG
    finally:
        client.close()


def test_fetch_cover_real_vhub_p5_mask_roundtrip(mock_p5, tmp_path: Path):
    from cozone.core.vhub_p5_mask import get_p5_cover_mask

    srv, backend = mock_p5
    real_mask = get_p5_cover_mask()
    masked = bytes(b ^ real_mask[i] for i, b in enumerate(_SAMPLE_JPEG))
    assert not masked.startswith(b"\xff\xd8\xff")
    backend.covers["/img/real_mask.jpg"] = masked

    client = P5VodClient(
        hosts=(srv.base_url,),
        state_path=tmp_path / P5_STATE_FILENAME,
        allow_loopback_for_tests=True,
        cover_unmask_fn=None,
    )
    try:
        assert client.fetch_cover(f"{srv.base_url}/img/real_mask.jpg") == _SAMPLE_JPEG
    finally:
        client.close()


def test_stop_callback_cancels_catalog_stream_and_cover(mock_p5, tmp_path: Path):
    srv, _backend = mock_p5
    client = P5VodClient(
        hosts=(srv.base_url,),
        state_path=tmp_path / P5_STATE_FILENAME,
        allow_loopback_for_tests=True,
    )
    try:
        with pytest.raises(RuntimeError, match="已取消"):
            client.fetch_catalog(stop=lambda: True)
        with pytest.raises(RuntimeError, match="已取消"):
            client.resolve_stream("1", stop=lambda: True)
        with pytest.raises(RuntimeError, match="已取消"):
            client.fetch_cover(f"{srv.base_url}/img/1.jpg", stop=lambda: True)
        assert len(srv.requests) == 0
    finally:
        client.close()


# ------------------------------------------------------------------ 10. Static AST Compliance & Dependency Audit
def test_ast_compliance_zero_coin_harvest_zero_pyside6_zero_pycryptodome():
    raw_bytes = CLIENT_SRC_PATH.read_bytes()
    assert b"\r\n" not in raw_bytes, "vhub_p5_client.py must use pure LF line endings"
    source = raw_bytes.decode("utf-8")
    tree = ast.parse(source, filename=str(CLIENT_SRC_PATH))

    # Zero PySide6 / pycryptodome imports
    forbidden_modules = {"PySide6", "Crypto", "Cryptodome", "pycryptodome"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0]
                assert top not in forbidden_modules, f"Forbidden import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            mod = (node.module or "").split(".", 1)[0]
            assert mod not in forbidden_modules, f"Forbidden from-import: {node.module}"

    # Zero forbidden coin-harvest endpoints, method names, or string literals
    forbidden_tokens = ("lottery", "farm", "刷币", "抽奖")
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            low_name = node.name.lower()
            for tok in forbidden_tokens:
                assert tok not in low_name, f"Forbidden symbol name: {node.name}"
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            low_val = node.value.lower()
            for tok in forbidden_tokens:
                assert tok not in low_val, f"Forbidden literal in vhub_p5_client.py: {node.value!r}"

    # Also verify runtime class attributes expose zero forbidden methods
    for attr in dir(P5VodClient):
        low_attr = attr.lower()
        for tok in forbidden_tokens:
            assert tok not in low_attr, f"Forbidden P5VodClient attribute: {attr}"
