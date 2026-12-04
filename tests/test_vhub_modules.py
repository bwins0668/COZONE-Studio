"""vhub_modules: legacy 13-module table, compliance URL guard, and override persistence.

``app_dir()`` is already redirected to the session temp home by conftest, so
``save_override`` here never touches the real ``%APPDATA%\\COZONE``.
"""
from __future__ import annotations

import json

import pytest

from cozone.core import vhub_modules as vt


def test_default_table_shape() -> None:
    mods = vt.default_modules()
    assert len(mods) == 13
    keys = [m.key for m in mods]
    assert len(set(keys)) == 13
    assert keys[0] == "missav"
    assert set(keys) == {
        "missav",
        "p91",
        "av91",
        "dsp91",
        "insav",
        "mmav",
        "mw",
        "yhub",
        "mdtv",
        "djr",
        "aijav",
        "one",
        "txvlog",
    }


def test_default_levels_and_insav_unlocked() -> None:
    mods = {m.key: m for m in vt.default_modules()}
    # 3 of the original 13 modules are verified active playable sources
    assert mods["missav"].level == vt.LEVEL_FULL
    assert mods["missav"].entry_url == "https://missav.live/"
    assert mods["p91"].level == vt.LEVEL_FULL
    assert mods["p91"].entry_url == "https://91porn.com/"
    assert mods["mw"].level == vt.LEVEL_FULL
    assert mods["mw"].entry_url == "https://madou.club/"

    archived_keys = ("av91", "dsp91", "insav", "mmav", "yhub", "mdtv", "djr", "aijav", "one", "txvlog")
    for key in archived_keys:
        assert mods[key].level == vt.LEVEL_OFF, key
        assert mods[key].reason, f"{key} must carry a reason"
    assert {m.key for m in vt.ARCHIVED_LEGACY_MODULES} == set(archived_keys)
    # v0.95.0 retired the mistaken insav key lock in favor of URL-level compliance validation
    assert "insav" not in vt.LOCKED_OFF_KEYS
    assert "与 Instagram 无关" in mods["insav"].reason


def test_url_compliance_guard_enforced_on_every_key() -> None:
    # Independent public video URL for insav is allowed
    vt.save_override("insav", entry_url="https://insav.example.org/list")
    mods = {m.key: m for m in vt.load_modules()}
    assert mods["insav"].level == vt.LEVEL_BROWSER
    assert mods["insav"].entry_url == "https://insav.example.org/list"

    # Instagram, darknet, forbidden tokens, non-http(s), and SSRF IPs are rejected on ANY key
    for bad in (
        "https://instagram.com/reel/123",
        "https://scontent.cdninstagram.com/v/1.mp4",
        "https://instagr.am/p/abc",
        "http://example123.onion/",
        "https://51cg1.com/archives/1",
        "https://haijiao.example/post/1",
        "https://lclf.cc/",
        "javascript:alert(1)",
        "http://127.0.0.1:8080/",
        "http://192.168.1.1/",
    ):
        with pytest.raises(ValueError):
            vt.save_override("insav", entry_url=bad)
        with pytest.raises(ValueError):
            vt.save_override("mw", entry_url=bad)

    with pytest.raises(KeyError):
        vt.save_override("nope", entry_url="https://example.org/")


def test_override_roundtrip() -> None:
    if vt.override_path().exists():
        vt.override_path().unlink()
    assert vt.load_modules() == vt.default_modules()

    vt.save_override("av91", entry_url="https://av91.example.org/videos")
    mods = {m.key: m for m in vt.load_modules()}
    assert mods["av91"].level == vt.LEVEL_BROWSER
    assert mods["av91"].entry_url == "https://av91.example.org/videos"
    assert mods["missav"].level == vt.LEVEL_FULL
    assert len(mods) == 13

    vt.save_override("av91", enabled=False)
    mods = {m.key: m for m in vt.load_modules()}
    assert mods["av91"].level == vt.LEVEL_OFF
    assert mods["av91"].entry_url == ""

    vt.save_override("yhub", note="私有接口，等公开站")
    mods = {m.key: m for m in vt.load_modules()}
    assert mods["yhub"].level == vt.LEVEL_OFF
    assert "私有接口" in mods["yhub"].reason


def test_override_file_is_plain_json() -> None:
    vt.save_override("one", entry_url="https://one.example.org/")
    raw = vt.override_path().read_text(encoding="utf-8")
    data = json.loads(raw)
    assert isinstance(data, dict)
    assert data["one"]["entry_url"] == "https://one.example.org/"


def test_broken_and_tampered_override_file_is_guarded() -> None:
    vt.override_path().parent.mkdir(parents=True, exist_ok=True)
    vt.override_path().write_text("{ not json", encoding="utf-8")
    mods = vt.load_modules()
    assert [m.key for m in mods] == [m.key for m in vt.default_modules()]

    # Manually tampered JSON containing forbidden/non-HTTP URLs degrades cleanly to LEVEL_OFF
    tampered = {
        "mdtv": {"entry_url": "javascript:alert(1)", "enabled": True},
        "djr": {"entry_url": "https://instagram.com/p/1", "enabled": True},
        "aijav": {"entry_url": "http://127.0.0.1:8080/", "enabled": True},
    }
    vt.override_path().write_text(json.dumps(tampered), encoding="utf-8")
    loaded = {m.key: m for m in vt.load_modules()}
    assert loaded["mdtv"].level == vt.LEVEL_OFF
    assert loaded["djr"].level == vt.LEVEL_OFF
    assert loaded["aijav"].level == vt.LEVEL_OFF


def test_module_label() -> None:
    assert vt.module_label("missav") == "MissAV"
    assert vt.module_label("nope") == "nope"
