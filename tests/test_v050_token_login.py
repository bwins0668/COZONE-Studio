"""v0.50 令牌登录：pan123/aliyun 凭据解析、login_meta 持久化、阿里续期回写（禁网，单元向量）。"""
from __future__ import annotations

import json
from types import SimpleNamespace

from cozone.core import cookies as CK
from cozone.engines import aliyun_engine as AE


def test_parse_pan123_token_normalizes():
    jwt = "eyJhbGciOiJIUzI1NiJ9.payload.sig"
    assert CK.parse_pan123_token(jwt) == jwt
    assert CK.parse_pan123_token(f'"{jwt}"') == jwt
    assert CK.parse_pan123_token(f"Bearer {jwt}") == jwt
    assert CK.parse_pan123_token(f'"Bearer {jwt}"') == jwt
    assert CK.parse_pan123_token("  ") == ""
    assert CK.parse_pan123_token(None) == ""


def test_parse_aliyun_token_json():
    raw = json.dumps({"refresh_token": "r1", "access_token": "a1", "nick_name": "小明"})
    assert CK.parse_aliyun_token(raw) == {"refresh_token": "r1", "access_token": "a1", "nickname": "小明"}
    camel = json.dumps({"refreshToken": "r2", "accessToken": "a2", "user_name": "小红"})
    assert CK.parse_aliyun_token(camel) == {"refresh_token": "r2", "access_token": "a2", "nickname": "小红"}
    no_refresh = json.dumps({"access_token": "a3"})
    assert CK.parse_aliyun_token(no_refresh) == {}


def test_parse_aliyun_token_bare_and_invalid():
    bare = "a" * 32
    assert CK.parse_aliyun_token(bare) == {"refresh_token": bare, "access_token": "", "nickname": ""}
    assert CK.parse_aliyun_token("short") == {}
    assert CK.parse_aliyun_token("x" * 200) == {}
    assert CK.parse_aliyun_token("has space and punctuation!") == {}
    assert CK.parse_aliyun_token("") == {}


def test_login_meta_persists_token_fields(tmp_path, monkeypatch):
    monkeypatch.setattr(CK, "login_meta_file", lambda platform: tmp_path / f"{platform}.meta.json")
    CK.write_login_meta("pan123", replace=True, nickname="用户", authorToken="TOKEN123")
    assert CK.read_login_meta("pan123").get("authorToken") == "TOKEN123"
    CK.write_login_meta("aliyun", replace=True, access_token="ACC", refresh_token="REF")
    meta = CK.read_login_meta("aliyun")
    assert meta.get("access_token") == "ACC" and meta.get("refresh_token") == "REF"
    CK.write_login_meta("aliyun", access_token="ACC2", refresh_token="REF2")
    meta = CK.read_login_meta("aliyun")
    assert meta.get("access_token") == "ACC2" and meta.get("refresh_token") == "REF2"


def test_aliyun_persist_tokens_writes_only_changed(monkeypatch):
    calls = []
    monkeypatch.setattr(AE, "write_login_meta", lambda key, **fields: calls.append((key, fields)))
    engine = AE.AliyunEngine()
    engine._persist_tokens(SimpleNamespace(access_token="ACC", refresh_token="REF"), "ACC", "REF")
    assert calls == []                                   # unchanged: no write
    engine._persist_tokens(SimpleNamespace(access_token="ACC2", refresh_token="REF2"), "ACC", "REF")
    assert calls == [("aliyun", {"access_token": "ACC2", "refresh_token": "REF2"})]
    engine._persist_tokens(SimpleNamespace(access_token="", refresh_token=""), "ACC", "REF")
    assert len(calls) == 1                               # empty tokens never clobber the store