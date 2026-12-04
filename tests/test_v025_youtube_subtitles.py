"""Real worker/SDK/loopback subtitle intent; no YouTube/account requests."""
from pathlib import Path

import pytest
import yt_local as YT

from cozone.core.models import TaskSpec

VID = "subtitle001"
URL = "https://www.youtube.com/watch?v=" + VID
VTT = b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nOwned subtitle fixture\n"


def intent():
    return {"video_id": VID, "tracks": [{"language": "en", "source": "manual"},
                                       {"language": "zh-Hans", "source": "translated"}]}


@pytest.fixture
def world(monkeypatch, og_tmp, fresh_appdata):
    value = YT.World(monkeypatch, og_tmp)
    yield value
    value.close()


def test_serialized_explicit_subtitle_choice_survives_without_signed_urls(world):
    spec = world.spec(URL)
    document = spec.to_dict()
    document["options"]["youtube_subtitles"] = intent()
    restored = TaskSpec.from_dict(document)
    assert getattr(restored.options, "youtube_subtitles", None) == intent()
    assert "http" not in str(restored.to_dict()["options"]["youtube_subtitles"])


def test_real_worker_can_add_two_missing_subtitles_without_downloading_existing_video_again(world):
    info = world.video(VID)
    world.gv.add("subtitle-en", VTT)
    world.gv.add("subtitle-zh", VTT.replace(b"Owned", b"Translated"))
    info["subtitles"] = {"en": [{"ext": "vtt", "name": "English", "url": world.gv.url("subtitle-en", 0)}]}
    info["automatic_captions"] = {"zh-Hans": [{"ext": "vtt", "name": "Chinese",
        "url": world.gv.url("subtitle-zh", 0) + "&tlang=zh-Hans"}]}
    first = world.run(URL)
    media = Path(first.files("ok")[0][1])
    assert media.exists() and not list(media.parent.glob("*.vtt"))
    media_requests = len(world.gv.gets())
    spec = world.spec(URL)
    spec.options.youtube_subtitles = intent()
    result = world.run(spec)
    assert not result.errors
    assert media.with_name(media.stem + ".sub.manual.en.vtt").read_bytes() == VTT
    assert media.with_name(media.stem + ".sub.translated.zh-Hans.vtt").read_bytes().startswith(b"WEBVTT")
    assert [key for _, key, *_ in world.gv.gets()[media_requests:]] == ["subtitle-en", "subtitle-zh"]
    assert len(list(media.parent.glob("*.mp4"))) == 1


def test_default_off_keeps_original_optional_serialization_and_captions_meaning(world):
    spec = world.spec(URL, captions=True)
    assert "youtube_subtitles" not in spec.to_dict()["options"]
    assert spec.options.captions is True
    spec.options.youtube_subtitles = {"video_id": VID, "tracks": [
        {"language": "en", "source": "manual", "url": "https://signed.example/?secret=owned"}]}
    assert "signed.example" not in spec.to_json() and "secret" not in spec.to_json()


def test_catalog_keeps_all_returned_languages_sources_and_non_vtt_but_excludes_chat():
    from cozone.core.youtube_subtitles import catalog
    info = {"id": VID, "subtitles": {"en": [{"name": "<English>", "ext": "vtt", "url": "https://fixture.example/en"}],
            "live_chat": [{"ext": "json", "url": "https://fixture.example/chat"}],
            "ja": [{"name": "日本語", "ext": "json3", "url": "https://fixture.example/ja"}]},
            "automatic_captions": {"en": [{"name": "English original", "ext": "vtt", "url": "https://fixture.example/a"},
                {"name": "English translated", "ext": "vtt", "url": "https://fixture.example/b?tlang=en"}],
                **{f"x-{n}": [{"name": f"Language {n}", "ext": "vtt", "url": "https://fixture.example/sub"}]
                   for n in range(150)}}}
    rows = catalog(info, VID)
    assert len(rows) == 154 and {r.source for r in rows if r.language == "en"} == {"manual", "automatic", "translated"}
    assert next(r for r in rows if r.language == "en" and r.source == "manual").name == "<English>"
    assert not next(r for r in rows if r.language == "ja").vtt
    assert not any(r.language == "live_chat" for r in rows)
    assert "fixture.example" not in str(rows)


def test_real_metadata_sdk_returns_catalog_only_and_rejects_cancel_before_any_request(world):
    from cozone.core.youtube_subtitles import read_catalog, SubtitleCancelled
    info = world.video(VID)
    info["subtitles"] = {"en": [{"ext": "vtt", "name": "English", "url": world.gv.url("not-downloaded", 0)}]}
    result = read_catalog(URL)
    assert result[0] == VID and result[1][0].language == "en"
    assert world.gv.gets() == []
    before = list(world.fake.calls)
    with pytest.raises(SubtitleCancelled):
        read_catalog(URL, cancelled=lambda: True)
    assert world.fake.calls == before


def test_stale_video_intent_and_playlist_are_refused_before_extraction(world):
    spec = world.spec("https://www.youtube.com/watch?v=other000001")
    spec.options.youtube_subtitles = intent()
    result = world.run(spec)
    assert result.errors and world.fake.calls == [] and world.gv.gets() == []
    spec.url, spec.kind = "https://www.youtube.com/playlist?list=PLowned", "collection"
    result = world.run(spec)
    assert result.errors and world.fake.calls == []


def test_requested_language_missing_is_explicit_error_not_complete_success(world):
    world.video(VID)
    spec = world.spec(URL)
    spec.options.youtube_subtitles = intent()
    result = world.run(spec)
    assert result.errors and any("当前没有所选字幕" in e["msg"] for e in result.errors)
    assert result.done["incomplete"] is True
    assert not list(world.folder().glob("*.vtt"))


def test_youtube_never_reads_owned_cookie_file_even_for_subtitle_backfill(world, monkeypatch, og_tmp):
    import builtins
    cookie = og_tmp / "must-not-read-cookie.txt"
    cookie.write_text("owned sentinel credentials must never be opened", encoding="utf-8")
    old_open = builtins.open
    reads = []
    def guarded(file, *args, **kwargs):
        if str(file) == str(cookie):
            reads.append(str(file))
            raise AssertionError("YouTube attempted Cookie access")
        return old_open(file, *args, **kwargs)
    monkeypatch.setattr(builtins, "open", guarded)
    for name in ("exists", "stat", "open"):
        original_method = getattr(Path, name)
        def no_cookie_path(self, *args, _method=original_method, _name=name, **kwargs):
            if self == cookie:
                reads.append(_name)
                raise AssertionError("YouTube attempted Cookie path access")
            return _method(self, *args, **kwargs)
        monkeypatch.setattr(Path, name, no_cookie_path)
    info = world.video(VID)
    world.gv.add("subtitle-en", VTT)
    info["subtitles"] = {"en": [{"ext": "vtt", "url": world.gv.url("subtitle-en", 0)}]}
    spec = world.spec(URL)
    spec.cookies = {"file": str(cookie)}
    spec.options.youtube_subtitles = {"video_id": VID, "tracks": [{"language": "en", "source": "manual"}]}
    result = world.run(spec)
    assert not result.errors and reads == []
    assert spec.cookies == {"file": str(cookie)}
    assert len(list(world.folder().glob("*.vtt"))) == 1


def test_actual_control_cancels_real_subtitle_transfer_and_never_requests_second_language(world, monkeypatch):
    import io
    from cozone.core import worker
    from cozone.core.events import Emitter
    from cozone.engines.base import MediaDownloader
    info = world.video(VID)
    world.run(URL)
    world.gv.add("subtitle-en", VTT + b"x" * (256 * 1024))
    world.gv.add("subtitle-zh", VTT)
    info["subtitles"] = {"en": [{"ext": "vtt", "url": world.gv.url("subtitle-en", 0)}]}
    info["automatic_captions"] = {"zh-Hans": [{"ext": "vtt", "url": world.gv.url("subtitle-zh", 0) + "&tlang=zh-Hans"}]}
    monkeypatch.setattr(MediaDownloader, "BLOCK", 32768)
    stream = io.StringIO()
    em = Emitter(stream)
    original = em.bytes
    observed = []
    def cancel_after_real_bytes(name, n, total):
        original(name, n, total)
        if ".subtitle-tmp" in str(name) and n > 0:
            observed.append(n)
            em.control.put({"op": "stop", "why": "cancel"})
    em.bytes = cancel_after_real_bytes
    spec = world.spec(URL)
    spec.options.youtube_subtitles = intent()
    before = len(world.gv.gets())
    worker.run_worker(spec, em)
    result = YT.Result(stream.getvalue())
    assert observed and observed[0] < 256 * 1024
    assert result.done.get("stopped") is True and result.done["incomplete"] is True
    assert not list(world.folder().glob("*.vtt")) and not list(world.folder().glob("*.subtitle-tmp"))
    assert {key for _, key, *_ in world.gv.gets()[before:]} == {"subtitle-en"}


def test_bad_vtt_body_is_not_finalized_and_requested_missing_vtt_does_not_silently_convert(world):
    info = world.video(VID)
    world.gv.add("bad-subtitle", b"<html>owned response is not subtitles</html>")
    info["subtitles"] = {"en": [{"ext": "vtt", "url": world.gv.url("bad-subtitle", 0)}]}
    spec = world.spec(URL)
    spec.options.youtube_subtitles = {"video_id": VID, "tracks": [{"language": "en", "source": "manual"}]}
    result = world.run(spec)
    assert result.errors and result.done["incomplete"]
    assert not list(world.folder().glob("*.vtt"))
    info["subtitles"] = {"en": [{"ext": "json3", "url": world.gv.url("bad-subtitle", 0)}]}
    before = len(world.gv.gets())
    result = world.run(spec)
    assert result.errors and "没有可用 VTT" in result.errors[-1]["msg"]
    assert len(world.gv.gets()) == before


@pytest.mark.parametrize("tracks", [[{"language": "fr", "source": "manual"}], []], ids=["manual-fr-only", "explicit-none"])
def test_real_sdk_fragment_fallback_never_downloads_unselected_default_auto_english(world, tracks):
    data = YT.media("h264")
    world.gv.add("subtitle-fragment-video", data)
    world.gv.add("unselected-auto-en", VTT)
    world.gv.add("selected-manual-fr", VTT)
    half = len(data) // 2
    fragments = [{"url": world.gv.url("subtitle-fragment-video", 18) + f"&range=0-{half - 1}"},
                 {"url": world.gv.url("subtitle-fragment-video", 18) + f"&range={half}-{len(data) - 1}"}]
    fmt = {"format_id": "18", "url": fragments[0]["url"], "ext": "mp4", "vcodec": "avc1.42001E",
           "acodec": "mp4a.40.2", "width": 320, "height": 180, "protocol": "http_dash_segments",
           "fragments": fragments, "filesize": len(data)}
    info = YT.video_info(VID, [fmt])
    info["subtitles"] = {"fr": [{"ext": "vtt", "url": world.gv.url("selected-manual-fr", 0)}]}
    info["automatic_captions"] = {"en": [{"ext": "vtt", "url": world.gv.url("unselected-auto-en", 0)}]}
    world.fake.videos[VID] = info
    spec = world.spec(URL)
    spec.options.youtube_subtitles = {"video_id": VID, "tracks": tracks}
    result = world.run(spec)
    assert not result.errors
    assert world.gv.gets("unselected-auto-en") == [], "SDK fallback must not substitute default English"
    vtts = list(world.folder().glob("*.vtt"))
    assert len(vtts) == len(tracks)
    assert all(".sub.manual.fr.vtt" in p.name for p in vtts)


def test_retry_reextracts_fresh_signed_subtitle_url_and_keeps_existing_video(world):
    from cozone.core.models import TaskSpec
    info = world.video(VID)
    world.gv.add("expired-subtitle", VTT)
    world.gv.add("fresh-subtitle", VTT + b"fresh")
    world.gv.deny("expired-subtitle", status=403, times=1)
    info["subtitles"] = {"en": [{"ext": "vtt", "url": world.gv.url("expired-subtitle", 0) + "&signed=never-persist"}]}
    spec = world.spec(URL)
    spec.options.youtube_subtitles = {"video_id": VID, "tracks": [{"language": "en", "source": "manual"}]}
    encoded = spec.to_json()
    first = world.run(spec)
    assert first.errors and first.done["incomplete"] and not list(world.folder().glob("*.vtt"))
    assert "never-persist" not in encoded and "never-persist" not in first.text()
    media_gets = len([g for g in world.gv.gets() if g[1].startswith(VID)])
    info["subtitles"]["en"][0]["url"] = world.gv.url("fresh-subtitle", 0)
    again = world.run(TaskSpec.from_json(encoded))
    assert not again.errors and len(world.gv.gets("expired-subtitle")) == 1
    assert len(world.gv.gets("fresh-subtitle")) == 1
    assert len([g for g in world.gv.gets() if g[1].startswith(VID)]) == media_gets
    assert next(world.folder().glob("*.vtt")).read_bytes() == VTT + b"fresh"


def test_manual_and_automatic_same_language_save_distinct_content_and_skip_existing_sidecars(world):
    info = world.video(VID)
    world.gv.add("manual-en", VTT + b"manual")
    world.gv.add("automatic-en", VTT + b"automatic")
    info["subtitles"] = {"en": [{"ext": "vtt", "url": world.gv.url("manual-en", 0)}]}
    info["automatic_captions"] = {"en": [{"ext": "vtt", "url": world.gv.url("automatic-en", 0)}]}
    spec = world.spec(URL)
    spec.options.youtube_subtitles = {"video_id": VID, "tracks": [
        {"language": "en", "source": "manual"}, {"language": "en", "source": "automatic"}]}
    result = world.run(spec)
    assert not result.errors
    files = sorted(world.folder().glob("*.vtt"))
    assert len(files) == 2 and {p.read_bytes() for p in files} == {VTT + b"manual", VTT + b"automatic"}
    before = len(world.gv.gets())
    result = world.run(spec)
    assert not result.errors and len(world.gv.gets()) == before


def test_subtitle_429_stops_next_language_and_keeps_structured_rate_limit(world):
    info = world.video(VID)
    world.gv.add("limited-subtitle", VTT)
    world.gv.add("must-not-request", VTT)
    world.gv.deny("limited-subtitle", status=429, times=5)
    info["subtitles"] = {"en": [{"ext": "vtt", "url": world.gv.url("limited-subtitle", 0)}]}
    info["automatic_captions"] = {"zh-Hans": [{"ext": "vtt", "url": world.gv.url("must-not-request", 0) + "&tlang=zh-Hans"}]}
    spec = world.spec(URL)
    spec.options.youtube_subtitles = intent()
    result = world.run(spec)
    assert result.errors[-1]["kind"] == "rate_limited" and result.done["incomplete"]
    assert len(world.gv.gets("limited-subtitle")) == 1 and world.gv.gets("must-not-request") == []
    assert not list(world.folder().glob("*.vtt"))


def test_youtube_does_not_extract_browser_cookies_from_original_task(world, monkeypatch):
    from yt_dlp import cookies
    calls = []
    def forbidden(*args, **kwargs):
        calls.append(args)
        raise AssertionError("browser Cookie extraction forbidden")
    monkeypatch.setattr(cookies, "extract_cookies_from_browser", forbidden)
    world.video(VID)
    spec = world.spec(URL)
    spec.cookies = {"browser": "chrome"}
    result = world.run(spec)
    assert not result.errors and calls == [] and spec.cookies == {"browser": "chrome"}


@pytest.mark.parametrize("body", [b"WEBVTTgarbage\nnot a real header", b"\xefWEBVTT\npartial BOM"],
                         ids=["invalid-header-token", "partial-utf8-bom"])
def test_invalid_vtt_header_cannot_be_reported_as_complete_subtitles(world, body):
    info = world.video(VID)
    world.gv.add("invalid-vtt-header", body)
    info["subtitles"] = {"en": [{"ext": "vtt", "url": world.gv.url("invalid-vtt-header", 0)}]}
    spec = world.spec(URL)
    spec.options.youtube_subtitles = {"video_id": VID, "tracks": [{"language": "en", "source": "manual"}]}
    result = world.run(spec)
    assert result.errors and result.done["incomplete"]
    assert not list(world.folder().glob("*.vtt"))


@pytest.mark.parametrize("body", [b"\xef\xbb\xbfWEBVTT\r\n\r\n00:00:00.000 --> 00:00:01.000\r\nOwned\r\n",
                                  b"WEBVTT owned title\n\n00:00:00.000 --> 00:00:01.000\nOwned\n"],
                         ids=["complete-utf8-bom-crlf", "valid-header-title"])
def test_valid_vtt_header_variants_preserve_original_bytes(world, body):
    info = world.video(VID)
    world.gv.add("valid-vtt-header", body)
    info["subtitles"] = {"en": [{"ext": "vtt", "url": world.gv.url("valid-vtt-header", 0)}]}
    spec = world.spec(URL)
    spec.options.youtube_subtitles = {"video_id": VID, "tracks": [{"language": "en", "source": "manual"}]}
    result = world.run(spec)
    assert not result.errors and not result.done["incomplete"]
    assert next(world.folder().glob("*.vtt")).read_bytes() == body
