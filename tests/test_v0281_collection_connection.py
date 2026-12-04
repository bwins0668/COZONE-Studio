from dataclasses import FrozenInstanceError, replace
import json
import time

import pytest

from cozone.core.audio_quality import AudioQuality
from cozone.core.collection_connection import (
    ConnectionSelection, connection_from_spec, connection_identity, connection_intent_digest,
    connection_output_path, connection_presets, create_connection_spec, validate_connection_intent,
    connection_file_allowed, connection_file_policy_digest,
)
from cozone.core.errors import UnsupportedError
from cozone.core.models import TaskOptions, TaskSpec


def selection(**changes):
    fields = dict(kind="ebooks", provider_id="archive_books", item_id="sample", option_id="epub",
                  title="公开测试书", format="epub", mime="application/epub+zip", source_url="https://archive.org/details/sample",
                  origin="https://archive.org", connection_id="1" * 32, grant_id="2" * 32,
                  request_id=3, generation=4, expires_at=time.monotonic() + 900, spec_id="a" * 32)
    fields.update(changes)
    return ConnectionSelection(**fields)


def test_explicit_spec_roundtrip_is_pure_and_keeps_fixed_id(tmp_path, monkeypatch):
    chosen = selection()
    monkeypatch.setattr(type(tmp_path), "mkdir", lambda *a, **k: pytest.fail("admission created a directory"))
    options = TaskOptions(captions=True, max_file_mb=12, min_free_mb=77)
    spec = create_connection_spec(chosen, tmp_path / "not-created", selected=True, options=options)
    restored = TaskSpec.from_dict(json.loads(spec.to_json()))
    assert restored.id == chosen.spec_id and restored.cookies is None and restored.proxy is None
    assert connection_from_spec(restored) == connection_from_spec(spec)
    assert connection_from_spec(spec)["mime"] == "application/epub+zip"
    assert not options.media and restored.options.media
    assert restored.options.min_free_mb == 77 and restored.options.max_file_mb == 12
    assert restored.options.documents and not restored.options.audios
    assert connection_output_path(spec).parent == tmp_path / "not-created" / "ebooks" / "archive_books"
    assert connection_output_path(spec).suffix == ".epub"


def test_selection_and_presets_frozen_and_kind_specific():
    chosen = selection()
    with pytest.raises(FrozenInstanceError):
        chosen.title = "changed"
    music, books = connection_presets("music"), connection_presets("ebooks")
    assert [p.id for p in music] == ["archive-music-account", "commons-music-account", "musopen-account"]
    assert {p.id for p in books} == {"archive-books-account", "zlibrary-account"}
    assert not next(p for p in books if p.id == "zlibrary-account").identity_verified
    assert next(p for p in books if p.id == "zlibrary-account").requires_login
    with pytest.raises(ValueError):
        connection_presets("video")


def test_work_identity_ignores_title_grant_session_expiry_but_digest_does_not(tmp_path):
    first = selection()
    other = replace(first, title="新标题", grant_id="3" * 32, connection_id="4" * 32, expires_at=first.expires_at + 1)
    assert connection_identity(first) == connection_identity(other)
    assert connection_intent_digest(first) != connection_intent_digest(other)
    assert connection_output_path(create_connection_spec(first, tmp_path, selected=True)) == connection_output_path(create_connection_spec(other, tmp_path, selected=True))
    assert connection_identity(replace(first, option_id="pdf", format="pdf")) != connection_identity(first)


@pytest.mark.parametrize("changes", [
    {"origin": "https://archive.org/"}, {"source_url": "https://other.invalid/book"},
    {"source_url": "https://user:secret@archive.org/book"},
    {"source_url": "https://archive.org/book?access_token=private"},
    {"provider_id": "../../outside"}, {"provider_id": "1Bad"},
    {"kind": "video"}, {"format": "exe"}, {"size_bytes": True},
    {"size_bytes": 2 ** 31}, {"lossless_only": True}, {"request_id": True},
    {"generation": -1}, {"expires_at": float("nan")}, {"expires_at": True},
    {"spec_id": "arbitrary"}, {"connection_id": "0" * 31},
])
def test_invalid_selection_data_cannot_become_intent(changes):
    with pytest.raises(ValueError):
        selection(**changes)


def test_music_requires_explicit_source_lossless_claim_not_verified_file():
    quality = AudioQuality(codec="flac", lossless=True, verified=False)
    chosen = selection(kind="music", provider_id="archive_music", format="flac", mime="audio/flac", quality=quality, lossless_only=True)
    assert chosen.quality is quality
    with pytest.raises(ValueError):
        replace(chosen, quality=replace(quality, verified=True))
    with pytest.raises(ValueError):
        replace(chosen, quality=None)


def test_cancelled_consent_expiry_proxy_or_speed_never_admits(tmp_path):
    with pytest.raises(UnsupportedError):
        create_connection_spec(selection(), tmp_path)
    with pytest.raises(UnsupportedError):
        create_connection_spec(selection(expires_at=0.0001), tmp_path, selected=True)
    for proxy in ("", "http://127.0.0.1:8080"):
        with pytest.raises(UnsupportedError):
            create_connection_spec(selection(), tmp_path, selected=True, proxy=proxy)
    with pytest.raises(UnsupportedError):
        create_connection_spec(selection(), tmp_path, selected=True, options=TaskOptions(speed_limit_kb=1))


def test_malformed_connection_marker_is_not_anonymous_fallback(tmp_path):
    spec = create_connection_spec(selection(), tmp_path, selected=True)
    for altered in ({}, None, {"version": True}, {"version": 2}):
        spec.options.media = {"version": 1, "connection": altered}
        with pytest.raises(ValueError):
            connection_from_spec(spec)
    spec.options.media = {"version": 1, "connection": dict(version=1, **selection().to_dict()), "candidate": {}}
    with pytest.raises(ValueError):
        connection_from_spec(spec)


def test_intent_rejects_arbitrary_headers_and_task_binding_change(tmp_path):
    spec = create_connection_spec(selection(), tmp_path, selected=True)
    intent = connection_from_spec(spec)
    with pytest.raises(ValueError):
        validate_connection_intent(dict(intent, Cookie="secret"))
    for field, value in (("id", "b" * 32), ("url", "https://archive.org/details/other"), ("cookies", {})):
        changed = replace(spec, **{field: value})
        with pytest.raises(ValueError):
            connection_from_spec(changed)


def test_regular_tasks_remain_unclaimed_and_no_live_urls_or_secrets_in_intent(tmp_path):
    ordinary = TaskSpec("https://archive.org/details/sample", "sites", "single", str(tmp_path))
    assert connection_from_spec(ordinary) is None and connection_identity(ordinary) is None
    chosen = selection()
    text = json.dumps(chosen.to_dict())
    assert "payload_url" not in text and "cookie" not in text and "authorization" not in text
    assert ConnectionSelection.from_dict(chosen.to_dict()) == chosen


@pytest.mark.parametrize("key", ["session", "sessionid", "sid", "X-Amz-Signature", "X-Goog-Signature", "nonce", "%20TOKEN%20"])
def test_source_page_cannot_serialize_session_or_signed_download_queries(key):
    with pytest.raises(ValueError):
        selection(source_url="https://archive.org/details/sample?" + key + "=private")


def test_explicit_public_catalogue_queries_remain_data():
    chosen = selection(source_url="https://archive.org/search?q=sample&page=2&lang=zh")
    assert "q=sample" in chosen.to_dict()["source_url"]


def test_fixed_archive_file_hosts_use_dot_boundaries_and_secure_port():
    preset = connection_presets("music")[0]
    for url in ("https://archive.org/download/a/file.flac", "https://ia800100.us.archive.org/file.flac", "https://ia800100.us.archive.org:443/file.flac"):
        assert connection_file_allowed(preset, url)
    for url in ("https://evilarchive.org/file", "https://archive.org.evil.org/file", "http://ia800100.us.archive.org/file", "https://ia800100.us.archive.org:8443/file", "https://secret@ia800100.us.archive.org/file", "https://127.0.0.1/file", "https://localhost/file", "file:///C:/private"):
        assert not connection_file_allowed(preset, url)


def test_commons_upload_host_is_exact_and_other_account_has_no_guessed_cdn():
    presets = {p.id: p for p in connection_presets("music")}
    commons = presets["commons-music-account"]
    assert connection_file_allowed(commons, "https://upload.wikimedia.org/wikipedia/commons/a/audio.flac")
    assert not connection_file_allowed(commons, "https://x.upload.wikimedia.org/audio.flac")
    assert not connection_file_allowed(commons, "https://upload.wikimedia.org.evil.org/audio.flac")
    assert connection_file_allowed(presets["musopen-account"], "https://musopen.org/music/file")
    assert not connection_file_allowed(presets["musopen-account"], "https://cdn.musopen.org/file")


@pytest.mark.parametrize("hosts", [("*.org",), ("evil.org",), ("https://archive.org",), ("archive.org:443",), ("localhost",), ("127.0.0.1",), ("user@archive.org",)])
def test_runtime_preset_cannot_invent_file_host_permissions(hosts):
    changed = replace(connection_presets("music")[0], file_hosts=hosts)
    assert not connection_file_allowed(changed, "https://archive.org/file")
    with pytest.raises(ValueError):
        connection_file_policy_digest(changed)


def test_file_policy_is_bound_in_intent_digest_and_real_spec_roundtrip(tmp_path):
    preset = connection_presets("music")[0]
    first = selection()
    changed = replace(first, file_policy_digest=connection_file_policy_digest(preset))
    assert changed.file_policy_digest != first.file_policy_digest
    assert connection_identity(changed) == connection_identity(first)
    assert connection_intent_digest(changed) != connection_intent_digest(first)
    spec = create_connection_spec(changed, tmp_path, selected=True)
    assert connection_from_spec(TaskSpec.from_dict(json.loads(spec.to_json())))["file_policy_digest"] == changed.file_policy_digest
    with pytest.raises(ValueError):
        replace(first, file_policy_digest="arbitrary")


@pytest.mark.parametrize("value", [None, False, 0])
def test_file_policy_default_does_not_coerce_non_string_empty_values(value):
    with pytest.raises(ValueError):
        selection(file_policy_digest=value)


@pytest.mark.parametrize("path,expected", [
    ("/book/python-534152", "/book/python-534152"),
    ("/book/32484274-python-13", "/book/32484274-python-13"),
    ("/book/python-534152/extra", "/book/python-534152"),
    ("/book/python-534152?token=private", "/book/python-534152"),
    ("/book/12345/abcdef123", "/book/12345/abcdef123"),
    ("/login", "/"),
    ("/users/profile", "/"),
    ("/dl/private-hash", "/"),
    ("/book/", "/"),
    ("/book/../etc", "/"),
])
def test_zlib_source_page_keeps_current_book_slugs_and_hides_private_routes(path, expected):
    from cozone.gui.collection_connection_dialog import _safe_page

    assert _safe_page("https://z-lib.id" + path, "https://z-lib.id") == "https://z-lib.id" + expected
    with pytest.raises(ValueError):
        _safe_page("https://evil.example/book/python-534152", "https://z-lib.id")
