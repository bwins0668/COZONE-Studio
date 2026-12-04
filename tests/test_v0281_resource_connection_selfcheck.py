"""Source-only ownership guard; actual cold dispatch lives in the resource test."""

from __future__ import annotations

import json
import subprocess

import pytest

from cozone.core.resource_connection_selfcheck import run_connection_case


def test_connection_selfcheck_rejects_unowned_scope_before_qt_network_or_worker(og_tmp, monkeypatch):
    from cozone.core.media_transport import MediaTransportError

    def forbidden(*_args, **_kwargs):
        pytest.fail("unowned connection selfcheck launched a process")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    with pytest.raises(MediaTransportError):
        run_connection_case(og_tmp)
    assert not tuple(og_tmp.iterdir())


def test_connection_metadata_refuses_json_escaped_private_pipe_in_nested_values_or_keys(og_tmp):
    from cozone.core.resource_connection_selfcheck import _write_json

    pipe = r"\\.\pipe\og-collection-" + "a" * 32
    for value in ({"nested": [{"endpoint": pipe}]}, {pipe: "value"}, {"frame": json.dumps({"endpoint": pipe})}):
        with pytest.raises(AssertionError, match="private fixture capability"):
            _write_json(og_tmp / "must-not-exist.json", value, [pipe])
    assert not tuple(og_tmp.iterdir())
