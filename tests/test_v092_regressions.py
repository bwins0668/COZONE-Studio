"""v0.92: regressions of the defects found while the known failures were cleared."""
from __future__ import annotations

import hashlib
import logging
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]


def test_the_support_summary_matches_its_pin_with_lf_line_ends():
    from cozone.core import support_details as SD
    from cozone.gui.platform_support_provider import APP_REVIEWED_SUMMARY_SHA256

    data = (ROOT / "cozone/resources/support-summary.json").read_bytes()
    assert b"\r" not in data and hashlib.sha256(data).hexdigest() == APP_REVIEWED_SUMMARY_SHA256
    assert SD.read_shipped_summary(APP_REVIEWED_SUMMARY_SHA256)


def test_only_the_window_owns_ctrl_f():
    """Two owners of one key are ambiguous for Qt and neither fires."""
    owners = [p.name for p in (ROOT / "cozone/gui/studio").glob("page_*.py") if '"Ctrl+F"' in p.read_text("utf-8")]
    assert owners == []
    assert (ROOT / "cozone/gui/studio/window.py").read_text("utf-8").count('QKeySequence("Ctrl+F")') == 1


def test_a_portal_network_error_names_no_host_and_is_logged(monkeypatch, caplog):
    from cozone.core import javdb_api as J

    def refuse(*_a, **_kw):
        raise requests.ConnectionError("HTTPSConnectionPool(host='internal.example', port=443): Max retries")

    monkeypatch.setattr(requests.Session, "request", refuse)
    monkeypatch.setattr(requests.Session, "get", refuse)
    client = J.JavdbApiClient()
    with caplog.at_level(logging.INFO, logger="cozone.db"), pytest.raises(J.JavdbApiError) as err:
        client.latest_movies() if hasattr(client, "latest_movies") else client._request("GET", "/api/v1/movies/latest")
    assert "example" not in str(err.value) and "HTTPS" not in str(err.value) and "网络" in str(err.value)


@pytest.mark.parametrize("arguments", [["--resource-bt-probe"], ["--native-probe", "bt"]])
def test_bt_helpers_do_not_create_the_profile(arguments, tmp_path):
    import os
    import subprocess
    import sys

    env = dict(os.environ, APPDATA=str(tmp_path))
    subprocess.run([sys.executable, "-m", "cozone", *arguments], cwd=ROOT, env=env, input=b"", capture_output=True, timeout=60)
    assert list(tmp_path.iterdir()) == []


def test_the_gate_without_a_profile_reads_the_product_default(monkeypatch, tmp_path):
    from cozone.core import bt_policy
    from cozone.core.settings import Settings

    monkeypatch.setenv("APPDATA", str(tmp_path))
    bt_policy.override_bt_enabled(None)
    assert bt_policy.bt_enabled() is Settings.__dataclass_fields__["bt_enabled"].default
    assert list(tmp_path.iterdir()) == []
