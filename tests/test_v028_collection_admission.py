"""Fixed collection intent survives serialization without changing legacy media."""
from __future__ import annotations

import copy
from dataclasses import replace
import io
from pathlib import Path

import pytest

from cozone.core.aggregation_models import CatalogItem, DownloadOption
from cozone.core.audio_quality import AudioQuality
from cozone.core.collection_admission import create_collection_spec
from cozone.core.collection_intent import collection_from_spec, collection_identity, validate_collection
from cozone.core.errors import UnsupportedError
from cozone.core.events import Emitter, parse_line
from cozone.core.media_admission import candidate_from_spec, create_media_spec
from cozone.core.media_discovery import MediaCandidate
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines.media_direct import MediaDirectEngine, prepare_output


def pair(*, kind="music", format="flac", url="https://media.example.invalid/audio.flac?signature=fixture-a",
         quality=None):
    item = CatalogItem("fixture", "recording-1", kind, "Owned title", source_url="https://example.invalid/item/one",
                       evidence=("api:owned-fixture",))
    option = DownloadOption("fixture", item.item_id, "original-" + format, url=url, format=format,
                            availability="public", quality=quality,
                            mime={"flac": "audio/flac", "epub": "application/epub+zip", "pdf": "application/pdf"}.get(
                                format, "audio/wav"), recording_id="track-1" if kind == "music" else "")
    return item, option


def admitted(out, **kwargs):
    item, option = pair(**kwargs)
    return create_collection_spec(item, option, str(out), selected=True)


def test_explicit_selection_copies_only_shared_policy_and_preserves_identity(tmp_path, monkeypatch):
    item, option = pair(quality=AudioQuality(codec="flac", container="flac", lossless=True))
    choices = TaskOptions(images=True, videos=True, audios=False, documents=True, max_file_mb=9, min_free_mb=3,
                          speed_limit_kb=31, bt={"removed": True}, yt={"codec": "best"})
    before = copy.deepcopy(choices)
    monkeypatch.setattr(Path, "mkdir", lambda *_a, **_kw: pytest.fail("admission wrote files"))
    spec = create_collection_spec(item, option, str(tmp_path / "not-created"), selected=True,
                                  lossless_only=True, options=choices)
    assert choices == before and spec.options is not choices
    assert spec.platform == "sites" and spec.kind == "single" and spec.url == option.url and spec.cookies is None
    assert spec.options.audios and not (spec.options.images or spec.options.videos or spec.options.documents)
    assert (spec.options.max_file_mb, spec.options.min_free_mb, spec.options.speed_limit_kb) == (9, 3, 31)
    assert spec.options.bt is spec.options.yt is spec.options.youtube_subtitles is None
    restored = TaskSpec.from_json(spec.to_json())
    assert restored.options.media == spec.options.media and collection_identity(restored) == collection_identity(spec)
    assert collection_from_spec(restored)["recording_id"] == "track-1"
    assert candidate_from_spec(restored).url == option.url


@pytest.mark.parametrize("selected", [False, 0, 1, None, "yes"])
def test_selection_is_not_inferred_from_a_candidate(tmp_path, selected):
    with pytest.raises(UnsupportedError, match="明确选择"):
        create_collection_spec(*pair(), str(tmp_path), selected=selected)


@pytest.mark.parametrize("change", ["provider", "item", "preview", "login", "protected", "redacted-item",
                                    "redacted-option", "kind", "fb2", "lossless-unknown"])
def test_unavailable_or_mismatched_catalog_choices_never_admit(tmp_path, change):
    item, option = pair()
    kwargs = {}
    if change == "provider":
        option = replace(option, provider_id="another")
    elif change == "item":
        option = replace(option, item_id="another")
    elif change == "preview":
        option = replace(option, availability="preview")
    elif change == "login":
        option = replace(option, availability="needs_auth", url="https://example.invalid/login")
    elif change == "protected":
        option = replace(option, drm=True)
    elif change == "redacted-item":
        item = replace(item, redacted=True)
    elif change == "redacted-option":
        option = replace(option, redacted=True)
    elif change == "kind":
        kwargs["lossless_only"] = "yes"
    elif change == "fb2":
        item, option = pair(kind="ebooks", format="fb2")
    else:
        kwargs["lossless_only"] = True
    with pytest.raises(UnsupportedError):
        create_collection_spec(item, option, str(tmp_path / "untouched"), selected=True, **kwargs)
    assert not (tmp_path / "untouched").exists()


def test_stable_collection_path_ignores_signed_urls_but_not_options(tmp_path):
    item, option = pair()
    first = create_collection_spec(item, option, str(tmp_path), selected=True)
    second = create_collection_spec(item, replace(option, url=option.url.replace("fixture-a", "fixture-b")),
                                    str(tmp_path), selected=True)
    assert first.id != second.id and first.url != second.url
    assert collection_identity(first) == collection_identity(second)
    assert prepare_output(first, candidate_from_spec(first)) == prepare_output(second, candidate_from_spec(second))
    assert prepare_output(first, candidate_from_spec(first)).parent == tmp_path / "music" / "fixture"
    name = prepare_output(first, candidate_from_spec(first)).name
    assert "signature" not in name and name.startswith(item.title + "-")  # readable: title first
    third = create_collection_spec(item, replace(option, option_id="different-quality"), str(tmp_path), selected=True)
    assert collection_identity(third) != collection_identity(first)
    assert prepare_output(third, candidate_from_spec(third)) != prepare_output(first, candidate_from_spec(first))


def test_books_use_fixed_namespace_and_user_title_is_not_a_relative_path(tmp_path):
    item, option = pair(kind="ebooks", format="epub", url="https://example.invalid/book.epub")
    item = replace(item, provider_id="con", title="../../CON\nBook")
    option = replace(option, provider_id="con")
    spec = create_collection_spec(item, option, str(tmp_path), selected=True)
    path = prepare_output(spec, candidate_from_spec(spec), create=True, extension=".epub")
    assert path.parent == (tmp_path / "ebooks" / "_con").resolve()
    assert path.suffix == ".epub" and path.parent.resolve().is_relative_to(tmp_path.resolve())
    assert "/" not in path.name and "\\" not in path.name and "\n" not in path.name
    with pytest.raises(UnsupportedError):
        prepare_output(spec, candidate_from_spec(spec), extension="../../outside")


@pytest.mark.parametrize("field,value", [
    ("version", True), ("version", 2), ("kind", "../escape"), ("provider_id", "../escape"),
    ("item_id", ""), ("option_id", "x\ninvalid"), ("lossless_only", 1), ("availability", "preview"),
    ("drm", 0), ("format", "../../x"), ("source_url", "https://user:secret@example.invalid/"),
    ("recording_id", "r\ninvalid"), ("quality", {"sample_rate": True}), ("item_id", "\ud800"),
])
def test_worker_rejects_tampered_collection_before_network_or_paths(tmp_path, monkeypatch, field, value):
    spec = admitted(tmp_path / "untouched")
    spec.options.media["collection"][field] = value
    spec = TaskSpec.from_json(spec.to_json())
    from cozone.core import media_transport

    monkeypatch.setattr(Path, "mkdir", lambda *_a, **_kw: pytest.fail("invalid intent wrote files"))
    monkeypatch.setattr(media_transport, "probe_media", lambda *_a, **_kw: pytest.fail("invalid intent did network"))
    with pytest.raises(UnsupportedError):
        MediaDirectEngine().run(spec, Emitter(io.StringIO()))


@pytest.mark.parametrize("block", [None, {}, False, [], "invalid"])
def test_explicit_bad_collection_is_not_downgraded_after_json(tmp_path, block):
    spec = admitted(tmp_path)
    spec.options.media["collection"] = block
    restored = TaskSpec.from_json(spec.to_json())
    with pytest.raises(UnsupportedError):
        candidate_from_spec(restored)
    with pytest.raises(ValueError):
        collection_identity(restored)


def test_unexpected_collection_keys_refuse_and_ordinary_media_shape_is_unchanged(tmp_path):
    spec = admitted(tmp_path)
    intent = collection_from_spec(spec)
    assert validate_collection(intent) == intent
    with pytest.raises(ValueError):
        validate_collection(dict(intent, output_path="../escape"))
    media = create_media_spec(MediaCandidate("https://example.invalid/a.mp3", "audio", evidence=("fixture",)),
                              str(tmp_path), selected=True)
    assert collection_identity(media) is None and collection_from_spec(media) is None
    assert prepare_output(media, candidate_from_spec(media)).parent == tmp_path / "sites" / "media"
    assert "collection" not in media.to_dict()["options"]["media"]


def test_dry_run_unknown_music_format_keeps_fixed_namespace_without_io(tmp_path, monkeypatch):
    item, option = pair(format="", url="https://example.invalid/opaque")
    option = replace(option, mime="audio/x-unknown")
    spec = create_collection_spec(item, option, str(tmp_path / "not-created"), selected=True,
                                  options=TaskOptions(dry_run=True))
    from cozone.core import media_transport

    monkeypatch.setattr(Path, "mkdir", lambda *_a, **_kw: pytest.fail("dry run created directories"))
    monkeypatch.setattr(media_transport, "probe_media", lambda *_a, **_kw: pytest.fail("dry run did network"))
    output = io.StringIO()
    emitter = Emitter(output)
    MediaDirectEngine().run(spec, emitter)
    rows = [event for line in output.getvalue().splitlines() if (event := parse_line(line))]
    files = [event for event in rows if event["t"] == "file"]
    assert len(files) == 1 and Path(files[0]["path"]).parent == tmp_path / "not-created" / "music" / "fixture"
    assert emitter.ok == 1 and not (tmp_path / "not-created").exists()
