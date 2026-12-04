"""Known and response-only ebook sizes share the structural validator budget."""
from __future__ import annotations

from dataclasses import replace
import io

import pytest

from cozone.core import ebook_validation as E, media_transport as T
from cozone.core.collection_admission import create_collection_spec
from cozone.core.errors import UnsupportedError
from cozone.core.events import Emitter
from cozone.core.models import TaskOptions
from cozone.engines import base
from cozone.engines.media_direct import MediaDirectEngine
from tests.test_v028_collection_admission import pair
from tests.test_v028_ebook_validation import epub_bytes, pdf_bytes


@pytest.mark.parametrize("format", ("pdf", "epub"))
def test_known_oversized_ebook_is_rejected_before_queue_or_io(tmp_path, format):
    item, option = pair(kind="ebooks", format=format)
    option = replace(option, size_bytes=E.ebook_file_size_limit(format) + 1)
    with pytest.raises(UnsupportedError, match="格式的大小验证上限"):
        create_collection_spec(item, option, str(tmp_path / "not-created"), selected=True)
    assert not (tmp_path / "not-created").exists()


def test_real_688_megabyte_pdf_size_is_admissible_but_format_is_checked_first(tmp_path, monkeypatch):
    item, option = pair(kind="ebooks", format="pdf")
    spec = create_collection_spec(item, replace(option, size_bytes=688078860), str(tmp_path / "unused"), selected=True)
    assert spec.options.media["candidate"]["size_bytes"] == 688078860
    monkeypatch.setattr(E, "ebook_file_size_limit", lambda _format: pytest.fail("invalid format selected a budget"))
    with pytest.raises(UnsupportedError, match="不支持"):
        create_collection_spec(item, replace(option, format="fb2", size_bytes=688078860),
                               str(tmp_path / "unused"), selected=True)
    assert not (tmp_path / "unused").exists()


@pytest.mark.parametrize("format", ("pdf", "epub"))
def test_oversized_response_is_rejected_before_body_download(tmp_path, monkeypatch, format):
    item, option = pair(kind="ebooks", format=format)
    spec = create_collection_spec(item, option, str(tmp_path / "unused"), selected=True)
    raw = pdf_bytes() if format == "pdf" else epub_bytes()
    monkeypatch.setattr(base, "DRY_RUN", False)
    monkeypatch.setattr(T, "probe_media", lambda *_a, **_kw: T.ResponseInfo(
        option.url, option.mime, E.ebook_file_size_limit(format) + 1, 200, {}, raw[:4096]))
    monkeypatch.setattr(T, "download_to", lambda *_a, **_kw: pytest.fail("oversized response body was requested"))
    emitter = Emitter(io.StringIO())
    MediaDirectEngine().run(spec, emitter)
    assert emitter.skip == 1 and emitter.ok == 0
    assert not (tmp_path / "unused").exists()


@pytest.mark.parametrize("format,user_mb", (("pdf", 0), ("epub", 0), ("pdf", 1)))
def test_missing_response_size_still_passes_effective_cap_to_transport(tmp_path, monkeypatch, format, user_mb):
    item, option = pair(kind="ebooks", format=format)
    spec = create_collection_spec(item, option, str(tmp_path / "selected"), selected=True,
                                  options=TaskOptions(max_file_mb=user_mb))
    raw = pdf_bytes() if format == "pdf" else epub_bytes()
    expected = min(E.ebook_file_size_limit(format), user_mb * 1024**2) if user_mb else E.ebook_file_size_limit(format)
    monkeypatch.setattr(base, "DRY_RUN", False)
    monkeypatch.setattr(T, "probe_media", lambda *_a, **_kw: T.ResponseInfo(
        option.url, option.mime, None, 200, {}, raw[:4096]))
    observed = []

    def stop_at_budget(_url, _target, **kwargs):
        observed.append(kwargs["max_bytes"])
        raise T.MediaTransportError("媒体超过大小上限")

    monkeypatch.setattr(T, "download_to", stop_at_budget)
    emitter = Emitter(io.StringIO())
    MediaDirectEngine().run(spec, emitter)
    assert observed == [expected] and emitter.skip == 1 and emitter.ok == 0
    assert not [entry for entry in (tmp_path / "selected").rglob("*") if entry.is_file()]
