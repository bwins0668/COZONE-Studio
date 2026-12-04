"""Finite direct-menu guard tests; actual public workflow uses cold dispatch."""

from __future__ import annotations

import subprocess

import pytest

from cozone.core.resource_direct_selfcheck import (
    DirectDownloadPreparationPending,
    _run_for_version,
    _version_gate,
    run_collection_direct_download_case,
)


def test_direct_menu_case_denies_unowned_profiles_before_qt_or_worker(og_tmp, monkeypatch):
    from cozone.core.media_transport import MediaTransportError

    def forbidden(*_args, **_kwargs):
        pytest.fail("an unowned direct-menu case launched a process")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    with pytest.raises(MediaTransportError):
        _run_for_version(og_tmp, "0.29.0")
    assert not tuple(og_tmp.iterdir())


def test_direct_menu_case_rejects_old_product_version_without_side_effects(og_tmp, monkeypatch):
    import cozone

    monkeypatch.setattr(cozone, "__version__", "0.28.1")
    with pytest.raises(DirectDownloadPreparationPending, match="integrated producer/version"):
        run_collection_direct_download_case(og_tmp)
    assert not tuple(og_tmp.iterdir())


def test_direct_menu_version_whitelist_is_exact():
    for minor in range(29, 67):
        assert _version_gate(f"0.{minor}.0") is None
    for rejected in (None, True, 29, ["0.29.0"], "0.28.1", "0.67.0", "0.29", "0.29.1", "0.029.0", "0.30.0 "):
        with pytest.raises(DirectDownloadPreparationPending, match="integrated producer/version"):
            _version_gate(rejected)


def test_future_version_standin_still_reaches_real_ownership_guard(og_tmp, monkeypatch):
    from cozone.core.media_transport import MediaTransportError

    def forbidden(*_args, **_kwargs):
        pytest.fail("a future-version stand-in launched a process")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    with pytest.raises(MediaTransportError):
        _run_for_version(og_tmp, "0.38.0")
    assert not tuple(og_tmp.iterdir())
