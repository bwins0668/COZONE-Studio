"""Renew expiring public leases by immutable identity, never by stale CDN URL."""

from __future__ import annotations

from dataclasses import replace
import json
from types import ModuleType, SimpleNamespace
import sys
from urllib.parse import parse_qs, urlsplit

import pytest

from cozone.core import collection_refresh as R
from cozone.core.aggregation_models import CatalogItem, DownloadOption
from cozone.core.audio_quality import AudioQuality
from cozone.core.collection_admission import create_collection_spec
from cozone.core.collection_intent import collection_identity
from cozone.core.errors import UnsupportedError
from cozone.core.media_admission import candidate_from_spec, create_media_spec
from cozone.core.media_discovery import MediaCandidate
from cozone.core.media_transport import MediaCancelled, MediaCleanupError, MediaTransportError
from cozone.core.models import TaskSpec


def make(provider="netease_music", *, quality=None, recording=None, format=None, lossless=False):
    bili = provider == "bilibili_music"
    item_id = "BV1abcdefghj" if bili else "12345"
    page = "https://www.bilibili.com/video/" + item_id if bili else "https://music.163.com/song?id=" + item_id
    item = CatalogItem(provider, item_id, "music", "Approved recording", source_url=page)
    option = DownloadOption(
        provider,
        item_id,
        "cid111-audio-30216" if bili else "mp3-128000",
        title="Approved track",
        url="https://media.example.test/audio?expired_token=old&expires=1200",
        format=format or ("m4a" if bili else "mp3"),
        mime="audio/mp4" if bili else "audio/mpeg",
        quality=quality
        or AudioQuality(
            codec="aac" if bili else "mp3", container="m4a" if bili else "mp3", lossless=False, bitrate=128000
        ),
        availability="public",
        source_url=page,
        recording_id=(item_id + ":111" if bili else item_id) if recording is None else recording,
        evidence=("source:public_full_audio",),
    )
    spec = create_collection_spec(
        item, option, "C:/owned-not-created", selected=True, lossless_only=lossless, proxy="http://127.0.0.1:18888"
    )
    return spec, candidate_from_spec(spec), option


class Provider:
    def __init__(self, options, provider="netease_music", action=None):
        self.info = SimpleNamespace(id=provider, kind="music")
        self.options = options
        self.action = action
        self.calls = []
        self.closed = 0

    def search(self, *_a, **_k):
        pytest.fail("A saved queue task must not perform a new catalogue search")

    def detail(self, item, **kwargs):
        self.calls.append((item, kwargs))
        if self.action:
            return self.action(item, kwargs)
        return self.options

    def close(self):
        self.closed += 1


def install(monkeypatch, options, provider="netease_music", action=None):
    instance = Provider(options, provider, action)
    calls = []

    def factory(identifier):
        calls.append(identifier)
        return instance

    monkeypatch.setattr(R, "_create_provider", factory)
    return instance, calls


@pytest.mark.parametrize("provider", ["bilibili_music", "netease_music"])
def test_refresh_uses_stable_identity_explicit_proxy_and_keeps_approval_unchanged(monkeypatch, provider):
    spec, original, option = make(provider)
    approved, identity = spec.to_json(), collection_identity(spec)
    fresh = replace(option, url="https://media.example.test/audio?fresh_token=new&expires=2500", size_bytes=456)
    resolver, factories = install(monkeypatch, (fresh,), provider)
    result = R.refresh_collection_candidate(spec, original)
    assert result.url == fresh.url and result.url != original.url and result.size_bytes == 456
    assert spec.to_json() == approved and spec.url == original.url and collection_identity(spec) == identity
    item, kwargs = resolver.calls[0]
    assert (item.provider_id, item.item_id, item.kind, item.title) == (
        provider,
        option.item_id,
        "music",
        "Approved recording",
    )
    assert "expired_token" not in repr((item, kwargs)) and factories == [provider]
    assert kwargs["proxy"] == spec.proxy and 0 < kwargs["timeout"] <= 25 and callable(kwargs["cancel"])
    assert resolver.closed == 1


@pytest.mark.parametrize("provider", ["commons_music", "archive_music", "incompetech_music", "custom", "netease_other"])
def test_stable_or_imported_sources_add_no_resolution_or_current_settings_access(monkeypatch, provider):
    spec, candidate, _ = make(provider)
    monkeypatch.setattr(R, "_create_provider", lambda *_: pytest.fail("Unexpected source/store access"))
    result = R.refresh_collection_candidate(spec, candidate, cancel=lambda: pytest.fail("Unneeded extra work"))
    assert result is candidate


def test_legacy_captured_media_adds_no_resolution(monkeypatch):
    candidate = MediaCandidate("https://media.example.test/direct.wav", "audio", evidence=("fixture:observed",))
    spec = create_media_spec(candidate, "C:/owned-not-created", selected=True)
    monkeypatch.setattr(R, "_create_provider", lambda *_: pytest.fail("Unexpected network"))
    assert R.refresh_collection_candidate(spec, candidate) is candidate


def test_closed_factory_names_are_lazy_and_have_no_source_store_input(monkeypatch):
    constructed = []
    for provider_id, module_name, class_name in (
        ("bilibili_music", "bilibili_music_provider", "BilibiliMusicProvider"),
        ("netease_music", "netease_music_provider", "NetEaseMusicProvider"),
    ):
        module = ModuleType("cozone.core." + module_name)

        def factory(identifier=provider_id):
            constructed.append(identifier)
            return SimpleNamespace(info=SimpleNamespace(id=identifier))

        setattr(module, class_name, factory)
        monkeypatch.setitem(sys.modules, module.__name__, module)
        assert R._create_provider(provider_id).info.id == provider_id
    assert constructed == ["bilibili_music", "netease_music"]
    with pytest.raises(UnsupportedError):
        R._create_provider("import.module.from.user.config")


def test_old_lease_expiry_and_saved_queue_restart_resolve_new_lease_without_mutation(monkeypatch):
    clock = SimpleNamespace(now=1300.0)
    monkeypatch.setattr(R, "_now", lambda: clock.now)
    spec, original, option = make()
    saved = spec.to_json()
    restarted = TaskSpec.from_json(saved)
    fresh_url = "https://media.example.test/audio?expires=2500&lease=fresh"

    def detail(item, kwargs):
        assert not kwargs["cancel"]()
        assert item.item_id == option.item_id
        return (replace(option, url=fresh_url),)

    resolver, _ = install(monkeypatch, (), action=detail)
    result = R.refresh_collection_candidate(restarted, candidate_from_spec(restarted))
    assert float(parse_qs(urlsplit(original.url).query)["expires"][0]) < clock.now
    assert float(parse_qs(urlsplit(result.url).query)["expires"][0]) > clock.now
    assert restarted.to_json() == saved and restarted.id == spec.id
    assert len(resolver.calls) == 1


def test_retry_resolves_every_time_instead_of_caching_previous_signed_url(monkeypatch):
    spec, original, option = make()
    sequence = iter(("first", "second"))

    def detail(_item, _kwargs):
        return (replace(option, url="https://media.example.test/audio?lease=" + next(sequence)),)

    resolver, _ = install(monkeypatch, (), action=detail)
    first = R.refresh_collection_candidate(spec, original)
    second = R.refresh_collection_candidate(spec, original)
    assert first.url.endswith("first") and second.url.endswith("second") and len(resolver.calls) == 2
    assert spec.url == original.url


@pytest.mark.parametrize(
    "mutation",
    [
        {"provider_id": "other"},
        {"item_id": "other-song"},
        {"option_id": "mp3-320000"},
        {"recording_id": "different-recording"},
        {"recording_id": ""},
        {"format": "m4a", "mime": "audio/mp4"},
        {"mime": "application/octet-stream"},
        {"source_url": "https://music.163.com/song?id=other"},
        {"availability": "preview"},
        {"availability": "needs_auth"},
        {"availability": "unavailable"},
        {"drm": True, "availability": "protected"},
        {"redacted": True},
    ],
)
def test_refresh_refuses_track_recording_quality_format_permission_or_diagnostic_substitution(monkeypatch, mutation):
    spec, original, option = make()
    before = spec.to_json()
    fresh = replace(option, url="https://media.example.test/new.mp3", **mutation)
    install(monkeypatch, (fresh,))
    with pytest.raises(UnsupportedError):
        R.refresh_collection_candidate(spec, original)
    assert spec.to_json() == before


@pytest.mark.parametrize(
    "field,old,new",
    [
        ("codec", "mp3", "aac"),
        ("container", "mp3", "m4a"),
        ("sample_rate", 44100, 48000),
        ("sample_rate", 44100, None),
        ("bit_depth", 24, 16),
        ("bit_depth", 24, None),
        ("channels", 2, 1),
        ("channels", 2, None),
        ("lossless", False, None),
        ("lossless", False, True),
        ("bitrate", 320000, 128000),
        ("bitrate", 320000, None),
    ],
)
def test_every_known_quality_fact_remains_bound_and_no_bitrate_downgrade(monkeypatch, field, old, new):
    # Known MP3 -> lossless=True is already rejected by AudioQuality. Use an
    # unspecified codec to exercise this helper's independent bound lossless
    # fact without constructing an impossible DTO before the actual check.
    quality = replace(
        AudioQuality(codec="" if field == "lossless" else "mp3", container="mp3", bitrate=128000, lossless=False),
        **{field: old},
    )
    spec, original, option = make(quality=quality)
    fresh = replace(option, url="https://media.example.test/new.mp3", quality=replace(quality, **{field: new}))
    install(monkeypatch, (fresh,))
    with pytest.raises(UnsupportedError):
        R.refresh_collection_candidate(spec, original)


def test_same_selected_option_can_return_equal_or_higher_bitrate_without_changing_approval(monkeypatch):
    spec, original, option = make("bilibili_music")
    before = spec.to_json()
    fresh = replace(
        option,
        url="https://media.example.test/new.m4a",
        quality=replace(option.quality, bitrate=128001, label="new source label"),
    )
    install(monkeypatch, (fresh,), "bilibili_music")
    assert R.refresh_collection_candidate(spec, original).url == fresh.url
    assert spec.to_json() == before


def test_missing_quality_cannot_erase_approved_known_facts(monkeypatch):
    spec, original, option = make()
    install(monkeypatch, (replace(option, quality=None),))
    with pytest.raises(UnsupportedError, match="音质"):
        R.refresh_collection_candidate(spec, original)


@pytest.mark.parametrize("options", [(), {}, None, ("bad",), "not-options", iter(())])
def test_invalid_or_missing_selection_never_falls_back_to_old_url(monkeypatch, options):
    spec, original, _ = make()
    install(monkeypatch, options)
    with pytest.raises(UnsupportedError):
        R.refresh_collection_candidate(spec, original)


def test_duplicate_selected_identity_is_not_first_match_wins(monkeypatch):
    spec, original, option = make()
    install(monkeypatch, (option, replace(option, url="https://media.example.test/other.mp3")))
    with pytest.raises(UnsupportedError, match="重复"):
        R.refresh_collection_candidate(spec, original)


@pytest.mark.parametrize("timeout", [0, -1, True, "25", float("inf"), float("nan"), 61])
def test_timeout_is_a_bounded_real_budget(monkeypatch, timeout):
    spec, original, _ = make()
    monkeypatch.setattr(R, "_create_provider", lambda *_: pytest.fail("Invalid budget starts no source"))
    with pytest.raises(UnsupportedError):
        R.refresh_collection_candidate(spec, original, timeout=timeout)


def test_one_total_deadline_includes_constructor_and_detail_and_rejects_late_success(monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(R, "_now", lambda: clock.now)
    spec, original, option = make()
    seen = []

    def detail(_item, kwargs):
        seen.append(kwargs["timeout"])
        assert not kwargs["cancel"]()
        clock.now = 126.0
        assert kwargs["cancel"]()
        return (replace(option, url="https://media.example.test/new.mp3"),)

    provider = Provider((), action=detail)

    def factory(_identifier):
        clock.now += 3
        return provider

    monkeypatch.setattr(R, "_create_provider", factory)
    with pytest.raises(MediaTransportError, match="超时"):
        R.refresh_collection_candidate(spec, original, timeout=25)
    assert seen == [22.0]


def test_deadline_triggered_transport_cancel_is_reported_as_timeout(monkeypatch):
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(R, "_now", lambda: clock.now)
    spec, original, _ = make()

    def detail(_item, kwargs):
        clock.now = 25
        assert kwargs["cancel"]()
        raise MediaCancelled("underlying deadline stop")

    install(monkeypatch, (), action=detail)
    with pytest.raises(MediaTransportError, match="超时"):
        R.refresh_collection_candidate(spec, original)


def test_user_cancel_before_source_resolution_never_contacts_source(monkeypatch):
    spec, original, _ = make()
    monkeypatch.setattr(R, "_create_provider", lambda *_: pytest.fail("Canceled task starts no source"))
    with pytest.raises(MediaCancelled):
        R.refresh_collection_candidate(spec, original, cancel=lambda: True)


def test_user_cancel_during_detail_remains_cancel_not_stale_success(monkeypatch):
    state = SimpleNamespace(canceled=False)
    spec, original, option = make()

    def detail(_item, kwargs):
        state.canceled = True
        assert kwargs["cancel"]()
        return (option,)

    install(monkeypatch, (), action=detail)
    with pytest.raises(MediaCancelled):
        R.refresh_collection_candidate(spec, original, cancel=lambda: state.canceled)


@pytest.mark.parametrize("error", [MediaTransportError("HTTP 403"), RuntimeError("unexpected source failure")])
def test_resolver_failure_has_no_old_url_fallback(monkeypatch, error):
    spec, original, _ = make()

    def detail(_item, _kwargs):
        raise error

    install(monkeypatch, (), action=detail)
    with pytest.raises(MediaTransportError):
        R.refresh_collection_candidate(spec, original)


def test_input_candidate_cannot_be_swapped_before_refresh(monkeypatch):
    spec, original, _ = make()
    monkeypatch.setattr(R, "_create_provider", lambda *_: pytest.fail("Invalid binding starts no source"))
    with pytest.raises(UnsupportedError, match="不一致"):
        R.refresh_collection_candidate(spec, replace(original, url="https://media.example.test/different.mp3"))


def test_invalid_explicit_collection_is_not_legacy_or_refresh_bypass(monkeypatch):
    spec, original, _ = make()
    spec.options.media["collection"] = None
    monkeypatch.setattr(R, "_create_provider", lambda *_: pytest.fail("Invalid snapshot starts no source"))
    with pytest.raises(UnsupportedError):
        R.refresh_collection_candidate(spec, original)


def test_snapshot_cookie_or_drm_tampering_fails_before_resolver(monkeypatch):
    spec, original, _ = make()
    spec.cookies = "DO-NOT-READ-NONEXISTENT-ACCOUNT-FILE"
    monkeypatch.setattr(R, "_create_provider", lambda *_: pytest.fail("Account-bearing input starts no source"))
    with pytest.raises(UnsupportedError):
        R.refresh_collection_candidate(spec, original)


def test_refresh_does_not_import_source_store_or_current_config(monkeypatch):
    spec, original, option = make()
    install(monkeypatch, (replace(option, url="https://media.example.test/current.mp3"),))
    blocked = ModuleType("cozone.core.aggregation_sources")

    def fail(_name):
        pytest.fail("Refresh must not inspect current source configuration")

    blocked.__getattr__ = fail
    monkeypatch.setitem(sys.modules, blocked.__name__, blocked)
    before = json.loads(spec.to_json())
    assert R.refresh_collection_candidate(spec, original).url.endswith("current.mp3")
    assert json.loads(spec.to_json()) == before


@pytest.mark.parametrize("path", ["identity", "detail_error", "cancel", "selection", "quality"])
def test_owned_provider_is_closed_on_every_refusal_or_cancel_path(monkeypatch, path):
    spec, original, option = make()
    state = SimpleNamespace(canceled=False)

    def detail(_item, _kwargs):
        if path == "detail_error":
            raise RuntimeError("source failure")
        if path == "cancel":
            state.canceled = True
        return () if path == "selection" else (replace(option, mime="audio/wav") if path == "quality" else option,)

    resolver, _ = install(monkeypatch, (), action=detail)
    if path == "identity":
        resolver.info.id = "unapproved_source"
    with pytest.raises((UnsupportedError, MediaTransportError, MediaCancelled)):
        R.refresh_collection_candidate(spec, original, cancel=lambda: state.canceled)
    assert resolver.closed == 1


@pytest.mark.parametrize("detail_error", [False, True])
def test_cleanup_failure_refuses_both_fresh_success_and_prior_resolution_error(monkeypatch, detail_error):
    spec, original, option = make()

    def detail(_item, _kwargs):
        if detail_error:
            raise RuntimeError("earlier source failure")
        return (option,)

    resolver, _ = install(monkeypatch, (), action=detail)

    def broken_close():
        resolver.closed += 1
        raise RuntimeError("cleanup uncertain token=must-not-leak")

    resolver.close = broken_close
    with pytest.raises(MediaCleanupError, match="清理未完成") as caught:
        R.refresh_collection_candidate(spec, original)
    assert "must-not-leak" not in str(caught.value) and resolver.closed == 1
    assert caught.value.cleanup_uncertain and caught.value.ownership["provider"] is resolver


def test_typed_cleanup_failure_preserves_actual_retained_ownership_without_error_secret(monkeypatch):
    spec, original, option = make()
    resolver, _ = install(monkeypatch, (option,))
    retained = {"process": object(), "handle": object(), "retained": True}

    def uncertain_close():
        raise MediaCleanupError("cleanup token=must-not-leak", ownership=retained)

    resolver.close = uncertain_close
    with pytest.raises(MediaCleanupError, match="清理未完成") as caught:
        R.refresh_collection_candidate(spec, original)
    assert caught.value.cleanup_uncertain and caught.value.ownership is retained
    assert "must-not-leak" not in str(caught.value)


@pytest.mark.parametrize("typed_close", [False, True])
def test_double_cleanup_failure_retains_resolution_and_close_ownership(monkeypatch, typed_close):
    spec, original, _ = make()
    primary_ownership = {"process": object(), "retained": True}
    close_ownership = {"handle": object(), "retained": True}
    primary = MediaCleanupError("resolution token=primary-secret", ownership=primary_ownership)

    def detail(_item, _kwargs):
        raise primary

    resolver, _ = install(monkeypatch, (), action=detail)

    def uncertain_close():
        if typed_close:
            raise MediaCleanupError("close token=close-secret", ownership=close_ownership)
        raise RuntimeError("close token=close-secret")

    resolver.close = uncertain_close
    with pytest.raises(MediaCleanupError, match="清理未完成") as caught:
        R.refresh_collection_candidate(spec, original)
    retained = caught.value.ownership
    assert caught.value.cleanup_uncertain and retained["resolution"] is primary_ownership
    assert retained["resolution_error"] is primary
    if typed_close:
        assert retained["close"] is close_ownership
    else:
        assert retained["close"]["provider"] is resolver
    assert "primary-secret" not in str(caught.value) and "close-secret" not in str(caught.value)


def test_cleanup_consumes_the_same_total_deadline(monkeypatch):
    spec, original, option = make()
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(R, "_now", lambda: clock.now)
    resolver, _ = install(monkeypatch, (option,))

    def slow_close():
        resolver.closed += 1
        clock.now += 26

    resolver.close = slow_close
    with pytest.raises(MediaTransportError, match="超时"):
        R.refresh_collection_candidate(spec, original, timeout=25)
    assert resolver.closed == 1
