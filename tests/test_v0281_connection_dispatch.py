"""Connection intents never become anonymous media tasks on dispatch failure."""
from __future__ import annotations

import time

import pytest

from cozone.core.collection_connection import ConnectionSelection, create_connection_spec
from cozone.core.errors import PermanentError
from cozone.engines.sites_engine import SitesEngine


def spec_at(path):
    selection = ConnectionSelection("ebooks", "archive_books", "one", "pdf", "Source file", "pdf",
        mime="application/pdf", source_url="https://archive.org/details/one", origin="https://archive.org",
        connection_id="a" * 32, grant_id="b" * 32, spec_id="c" * 32,
        request_id=1, generation=1, expires_at=time.monotonic() + 60)
    return create_connection_spec(selection, path, selected=True)


def test_session_intent_dispatches_dedicated_engine_without_anonymous_candidate(monkeypatch, tmp_path):
    from cozone.engines.collection_connection_engine import CollectionConnectionEngine
    from cozone.engines.media_direct import MediaDirectEngine

    seen = []
    monkeypatch.setattr(CollectionConnectionEngine, "run", lambda self, spec, em: seen.append(spec.id))
    monkeypatch.setattr(MediaDirectEngine, "run", lambda *args: pytest.fail("anonymous fallback"))
    chosen = spec_at(tmp_path)
    assert SitesEngine._media(chosen, object()) is True
    assert seen == [chosen.id]


def test_malformed_session_marker_is_permanent_and_never_anonymous(monkeypatch, tmp_path):
    from cozone.engines.collection_connection_engine import CollectionConnectionEngine
    from cozone.engines.media_direct import MediaDirectEngine

    monkeypatch.setattr(CollectionConnectionEngine, "run", lambda *args: pytest.fail("malformed connection ran"))
    monkeypatch.setattr(MediaDirectEngine, "run", lambda *args: pytest.fail("anonymous fallback"))
    chosen = spec_at(tmp_path)
    chosen.options.media["connection"]["version"] = 2
    with pytest.raises(PermanentError):
        SitesEngine._media(chosen, object())
