"""Behavior contracts for observations, explicit admission, privacy and bounded work."""
from dataclasses import FrozenInstanceError, replace
import json
from pathlib import Path
import subprocess
import sys

import pytest

from cozone.core.media_discovery import (
    DiscoveryResult, MAX_CANDIDATES, MAX_OBSERVATIONS, MAX_URL_BYTES,
    MediaCandidate, make_candidate, merge_candidates, redact_url,
)


@pytest.mark.parametrize("suffix,kind", [
    ("x.mp4", "video"), ("x.webm", "video"), ("x.m4a", "audio"), ("x.aac", "audio"),
    ("x.flac", "audio"), ("x.opus", "audio"), ("x.wav", "audio"), ("x.vtt", "subtitle"),
    ("x.srt", "subtitle"), ("x.ttml", "subtitle"), ("x.pdf", "document"), ("x.epub", "document"),
    ("x.m3u8", "hls"), ("x.mpd", "dash"), ("x.avif", "image"), ("x.weird", "unknown"),
])
def test_types_beyond_pictures_and_videos_are_observations(suffix, kind):
    candidate = make_candidate("https://cdn.example/" + suffix + "?token=opaque")
    assert candidate.kind == kind
    assert candidate.downloadable is (kind != "unknown")
    assert candidate.url.endswith("?token=opaque")  # no signature mutation


@pytest.mark.parametrize("mime,kind", [
    ("audio/flac", "audio"), ("audio/aac", "audio"), ("video/mp4", "video"),
    ("image/avif", "image"), ("text/vtt; charset=utf-8", "subtitle"),
    ("application/ttml+xml", "subtitle"), ("application/pdf", "document"),
    ("application/epub+zip", "document"), ("application/dash+xml", "dash"),
    ("application/vnd.apple.mpegurl", "hls"),
])
def test_extensionless_urls_can_use_actual_mime_evidence(mime, kind):
    candidate = make_candidate("https://cdn.example/content?id=17", mime=mime, evidence=("http:content-type",))
    assert candidate.kind == kind and candidate.evidence == ("http:content-type",)


def test_explicit_dom_fact_is_kept_without_claiming_an_http_check():
    candidate = make_candidate("https://cdn.example/get?id=23", kind="audio", evidence=("dom:audio",))
    assert candidate.kind == "audio" and candidate.downloadable
    assert not hasattr(candidate, "http_status")  # no invented success status
    embed = replace(candidate, requires_resolution=True, note="嵌入页需要解析")
    assert not embed.downloadable
    with pytest.raises(FrozenInstanceError):
        candidate.kind = "video"


@pytest.mark.parametrize("url", [
    "blob:https://example.test/123", "data:audio/mpeg;base64,AAA", "file:///C:/private",
    "javascript:alert(1)", "magnet:?xt=urn:btih:" + "a" * 40, "//cdn.example/x.mp3",
    "https://user:password@cdn.example/x.mp3", "https://@cdn.example/x.mp3",
    "https://cdn.example:0/x.mp3", "https://cdn.example:65536/x.mp3",
    "https://cdn.example:bad/x.mp3", "https://[bad]/x.mp3",
    "https://cdn.example/x\n.mp3", "https://cdn.example\\evil/x.mp3", "https:///x.mp3",
    "https://bad..example/x.mp3", "https://cdn.example/a b.mp3",
])
def test_invalid_and_non_http_observations_do_not_become_downloads(url):
    assert make_candidate(url, kind="audio") is None
    with pytest.raises(ValueError):
        MediaCandidate.from_dict({"url": url, "kind": "audio"})


@pytest.mark.parametrize("kwargs", [
    {"kind": []}, {"kind": "invalid"}, {"drm": 1}, {"live": "false"}, {"redacted": 0},
    {"requires_resolution": None}, {"size_bytes": True}, {"size_bytes": -1}, {"bandwidth": 0},
    {"width": 1.2}, {"height": "1080"}, {"evidence": "dom:audio"}, {"evidence": [None]},
    {"title": "x\x00y"}, {"source_url": "file:///private"}, {"mime": "not-a-mime"},
])
def test_tampered_dto_fields_fail_before_any_downloader(kwargs):
    data = {"url": "https://cdn.example/a.mp3", "kind": "audio", **kwargs}
    with pytest.raises(ValueError):
        MediaCandidate.from_dict(data)


def test_signature_identity_and_internal_roundtrip_are_lossless():
    url = "https://CDN.example/%2Fprotected.M4A?token=A%2BB&token=C&sig=x%2fy#t=4,9"
    candidate = make_candidate(url, source_url="https://page.example/view?id=27", evidence=("dom:audio",))
    candidate = replace(candidate, size_bytes=0, quality="lossless", language="zh-Hans", codecs="flac")
    assert candidate.url == url
    assert MediaCandidate.from_dict(json.loads(json.dumps(candidate.to_dict()))) == candidate
    assert make_candidate(url.replace("sig=x", "sig=y")).key != candidate.key
    assert candidate.key.startswith("media:") and "token" not in candidate.key


def test_default_export_callsite_can_redact_every_url_without_reenabling_it():
    url = "https://cdn.example/private-token/music.mp3?access_token=SECRET#hidden"
    source = "https://page.example/private-id?session=PRIVATE"
    candidate = make_candidate(url, source_url=source, evidence=("network:" + url,), title="see " + source)
    candidate = replace(candidate, note="resource " + url)
    exported = candidate.to_dict(redact=True)
    serialized = json.dumps(exported)
    assert all(secret not in serialized for secret in ("SECRET", "PRIVATE", "private-token", "private-id", "hidden"))
    assert candidate.url == url and candidate.downloadable
    restored = MediaCandidate.from_dict(exported)
    assert restored.redacted and not restored.downloadable
    assert redact_url("https://name:password@cdn.example/private?token=secret") == (
        "https://cdn.example/[redacted]"
    )
    assert redact_url("not a URL with secret") == "[redacted]"
    assert redact_url("https://[2001:db8::1]:444/private?secret=yes") == (
        "https://[2001:db8::1]:444/[redacted]"
    )


def test_merge_enriches_observations_but_never_erases_protection_or_resolution():
    url = "https://cdn.example/item?id=42"
    unknown = make_candidate(url, evidence=("network:request",))
    audio = make_candidate(url, kind="audio", title="sound", mime="audio/aac", evidence=("dom:audio",))
    protected = replace(audio, drm=True, live=True, requires_resolution=True, size_bytes=20)
    merged, = merge_candidates([unknown, audio, protected])
    assert merged.kind == "audio" and merged.title == "sound" and merged.mime == "audio/aac"
    assert merged.evidence == ("network:request", "dom:audio")
    assert merged.drm and merged.live and merged.requires_resolution and not merged.downloadable


def test_conflicting_types_require_resolution_but_manifest_container_is_not_a_conflict():
    direct = make_candidate("https://cdn.example/same", kind="audio")
    image = replace(direct, kind="image")
    assert not merge_candidates([direct, image])[0].downloadable
    hls = replace(direct, kind="hls")
    manifest = merge_candidates([replace(direct, kind="video"), hls])[0]
    assert manifest.kind == "hls" and not manifest.requires_resolution


def test_conflicting_numbers_remain_unknown_even_after_a_third_matching_observation():
    first = replace(make_candidate("https://cdn.example/a.mp3"), size_bytes=10, bandwidth=100)
    second = replace(first, size_bytes=20, bandwidth=200)
    merged, = merge_candidates([first, second, first])
    assert merged.size_bytes is None and merged.bandwidth is None


def test_merging_caps_both_distinct_results_and_duplicate_input_work():
    candidates = [make_candidate(f"https://cdn.example/{i}.mp3") for i in range(MAX_CANDIDATES + 7)]
    assert len(merge_candidates(candidates, limit=10_000)) == MAX_CANDIDATES
    assert len(merge_candidates(candidates, limit=2)) == 2
    assert merge_candidates(candidates, limit=0) == ()
    consumed = []

    def forever():
        while True:
            consumed.append(1)
            yield candidates[0]

    assert merge_candidates(forever()) == (candidates[0],)
    assert len(consumed) == MAX_OBSERVATIONS
    enriched = replace(candidates[0], drm=True)
    assert merge_candidates([candidates[0], candidates[1], enriched], limit=2)[0].drm


def test_strings_have_byte_budgets_and_results_signal_truncation():
    assert make_candidate("https://cdn.example/" + "x" * MAX_URL_BYTES, kind="audio") is None
    assert make_candidate("https://cdn.example/a.mp3", title="汉" * 400) is None
    candidate = make_candidate("https://cdn.example/a.mp3")
    result = DiscoveryResult([candidate] * (MAX_CANDIDATES + 1), ["warning"] * 65)
    assert len(result.candidates) == MAX_CANDIDATES and len(result.warnings) == 64 and result.truncated
    assert DiscoveryResult().candidates == () and not DiscoveryResult().truncated
    with pytest.raises(ValueError):
        merge_candidates([candidate], limit=True)
    with pytest.raises(ValueError):
        MediaCandidate.from_dict({"url": candidate.url})
    with pytest.raises(ValueError):
        DiscoveryResult(candidates=(None,))


def test_import_and_classification_do_not_load_qt_settings_or_download_sdks():
    repo = Path(__file__).resolve().parents[1]
    code = """
import importlib.abc,sys
sys.path.insert(0,sys.argv[1])
class Guard(importlib.abc.MetaPathFinder):
    def find_spec(self,fullname,path=None,target=None):
        if fullname.startswith(('PySide6','requests','gallery_dl','yt_dlp','cozone.core.settings')):
            raise AssertionError('forbidden import: '+fullname)
sys.meta_path.insert(0,Guard())
from cozone.core.media_discovery import make_candidate,merge_candidates,redact_url
candidate=make_candidate('https://cdn.example/get?sig=opaque',kind='audio')
assert merge_candidates([candidate])[0].url.endswith('sig=opaque')
assert 'opaque' not in redact_url(candidate.url)
"""
    result = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(repo)],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
