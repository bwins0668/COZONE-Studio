"""v1.0.4 TDD regression tests for D03: separated BT capability reporting & native component probe."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

from cozone import __main__ as main_mod
from cozone.core import bt_policy

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _reset_bt_override():
    bt_policy.override_bt_enabled(None)
    yield
    bt_policy.override_bt_enabled(None)


def test_d03_four_capability_states_separated_clearly(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Component present & loadable & settings enabled -> ready, built_in_bt_download=True, transfer_verified=False
    bt_policy.override_bt_enabled(True)
    monkeypatch.setattr(bt_policy, "bt_component_present", lambda: True)
    monkeypatch.setattr(bt_policy, "_try_load_libtorrent", lambda: (True, "2.0.15.0", ""))
    cap_ready = bt_policy.bt_capability_status()
    assert cap_ready["component_present"] is True
    assert cap_ready["component_loadable"] is True
    assert cap_ready["settings_enabled"] is True
    assert cap_ready["transfer_verified"] is False
    assert cap_ready["built_in_bt_download"] is True
    assert cap_ready["state"] == "ready"
    assert "就绪" in bt_policy.bt_status_summary(cap_ready)

    # 2. Component present, settings disabled -> disabled, built_in_bt_download=False, never loads native module
    bt_policy.override_bt_enabled(False)
    monkeypatch.setattr(
        bt_policy,
        "_try_load_libtorrent",
        lambda: (_ for _ in ()).throw(AssertionError("must not load libtorrent when disabled")),
    )
    cap_disabled = bt_policy.bt_capability_status()
    assert cap_disabled["component_present"] is True
    assert cap_disabled["component_loadable"] is None
    assert cap_disabled["settings_enabled"] is False
    assert cap_disabled["transfer_verified"] is False
    assert cap_disabled["built_in_bt_download"] is False
    assert cap_disabled["state"] == "disabled"
    assert "未启用" in bt_policy.bt_status_summary(cap_disabled)

    # 3. Component missing -> missing, built_in_bt_download=False
    bt_policy.override_bt_enabled(True)
    monkeypatch.setattr(bt_policy, "bt_component_present", lambda: False)
    cap_missing = bt_policy.bt_capability_status()
    assert cap_missing["component_present"] is False
    assert cap_missing["component_loadable"] is False
    assert cap_missing["settings_enabled"] is True
    assert cap_missing["transfer_verified"] is False
    assert cap_missing["built_in_bt_download"] is False
    assert cap_missing["state"] == "missing"
    assert "不含" in bt_policy.bt_status_summary(cap_missing)

    # 4. Component present, load fails -> load_failed, built_in_bt_download=False, error captured
    bt_policy.override_bt_enabled(True)
    monkeypatch.setattr(bt_policy, "bt_component_present", lambda: True)
    monkeypatch.setattr(bt_policy, "_try_load_libtorrent", lambda: (False, "", "ImportError: DLL load failed"))
    cap_broken = bt_policy.bt_capability_status()
    assert cap_broken["component_present"] is True
    assert cap_broken["component_loadable"] is False
    assert cap_broken["settings_enabled"] is True
    assert cap_broken["transfer_verified"] is False
    assert cap_broken["built_in_bt_download"] is False
    assert cap_broken["state"] == "load_failed"
    assert "DLL load failed" in cap_broken["error"]
    assert "失败" in bt_policy.bt_status_summary(cap_broken)


def test_d03_selfcheck_and_native_probe_exit_codes_across_four_states(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    # Seed healthy non-BT probes
    monkeypatch.setattr(main_mod, "_probe_webengine", lambda: None)
    monkeypatch.setattr(main_mod, "_probe_multimedia", lambda: "ffmpeg")
    monkeypatch.setattr(main_mod, "_qt_version", lambda: "6.12.0")
    monkeypatch.setattr(main_mod, "_ffmpeg_path", lambda: r"C:\x\ffmpeg.exe")
    monkeypatch.setattr(main_mod, "_pkg_version", lambda name: "1.0")
    monkeypatch.setattr(main_mod, "_dist_version", lambda project: "0.8.0")
    monkeypatch.setattr(
        main_mod,
        "_js_runtime",
        lambda: {"runtime": "deno", "version": "2.9.8", "exe": True, "scripts": True, "ok": True},
    )
    monkeypatch.setattr(
        main_mod,
        "_media_capabilities",
        lambda **_kw: {
            "static_media_discovery": True,
            "browser_media_capture": True,
            "media_types": list(main_mod.MEDIA_TYPES),
            "media_discovery": {
                "assets": {k: {"bytes": 1, "sha256": "a" * 64, "valid": True} for k in main_mod.MEDIA_ASSET_SHA256},
                "checks": {},
                "issues": [],
                "scope": "unit",
            },
        },
    )
    monkeypatch.setattr(
        main_mod,
        "_collection_capabilities",
        lambda: {
            "music_aggregation": True,
            "ebook_aggregation": True,
            "lossless_selection": True,
            "collection_capabilities": {},
        },
    )
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    (tmp_path / main_mod.VARIANT_MARKER).write_text("full", encoding="utf-8")

    # State 1: Full build + present + loadable + enabled -> exit 0, built_in_bt_download=True
    bt_policy.override_bt_enabled(True)
    monkeypatch.setattr(bt_policy, "bt_component_present", lambda: True)
    monkeypatch.setattr(bt_policy, "_try_load_libtorrent", lambda: (True, "2.0.15.0", ""))
    info, rc = main_mod.selfcheck()
    assert rc == 0
    assert info["built_in_bt_download"] is True
    assert info["bt_capabilities"]["component_present"] is True
    assert info["bt_capabilities"]["component_loadable"] is True
    assert info["bt_capabilities"]["settings_enabled"] is True
    assert info["bt_capabilities"]["transfer_verified"] is False

    # State 2: Full build + present + disabled -> exit 0, built_in_bt_download=False; native-probe bt -> exit 2
    bt_policy.override_bt_enabled(False)
    info_off, rc_off = main_mod.selfcheck()
    assert rc_off == 0
    assert info_off["built_in_bt_download"] is False
    assert info_off["bt_capabilities"]["settings_enabled"] is False
    assert main_mod.native_probe_main(["bt"]) == 2
    probe_off = json.loads(capsys.readouterr().out.strip())
    assert probe_off["ok"] is False and probe_off["settings_enabled"] is False

    # State 3: Lite build + missing + enabled -> selfcheck exit 0 (built_in_bt_download=False); native-probe bt -> exit 6
    (tmp_path / main_mod.VARIANT_MARKER).write_text("lite", encoding="utf-8")
    bt_policy.override_bt_enabled(True)
    monkeypatch.setattr(bt_policy, "bt_component_present", lambda: False)
    info_lite, rc_lite = main_mod.selfcheck()
    assert rc_lite == 0
    assert info_lite["built_in_bt_download"] is False
    assert info_lite["bt_capabilities"]["state"] == "missing"
    assert main_mod.native_probe_main(["bt"]) == main_mod.SELFCHECK_NO_BT == 6
    probe_missing = json.loads(capsys.readouterr().out.strip())
    assert probe_missing["ok"] is False and probe_missing["state"] == "missing"

    # State 4: Full build + present + load_failed -> selfcheck exit 6 & native-probe bt exit 6
    (tmp_path / main_mod.VARIANT_MARKER).write_text("full", encoding="utf-8")
    monkeypatch.setattr(bt_policy, "bt_component_present", lambda: True)
    monkeypatch.setattr(bt_policy, "_try_load_libtorrent", lambda: (False, "", "ImportError: broken pyd"))
    info_bad, rc_bad = main_mod.selfcheck()
    assert rc_bad == main_mod.SELFCHECK_NO_BT == 6
    assert info_bad["built_in_bt_download"] is False
    assert "broken pyd" in info_bad["error"]
    assert main_mod.native_probe_main(["bt"]) == 6
    probe_bad = json.loads(capsys.readouterr().out.strip())
    assert probe_bad["ok"] is False and probe_bad["state"] == "load_failed"


def test_d03_real_subprocess_selfcheck_and_native_probes(tmp_path: Path) -> None:
    import os

    env = dict(os.environ)
    for k in ("APPDATA", "LOCALAPPDATA", "USERPROFILE", "HOME", "TEMP", "TMP"):
        p = tmp_path / k.lower()
        p.mkdir(parents=True, exist_ok=True)
        env[k] = str(p)

    # Real subprocess --selfcheck with default enabled BT
    p_sc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-m", "cozone", "--selfcheck"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert p_sc.returncode == 0, p_sc.stderr
    sc_data = json.loads(p_sc.stdout.strip())
    assert sc_data["built_in_bt_download"] is True
    assert sc_data["bt_capabilities"]["component_present"] is True
    assert sc_data["bt_capabilities"]["component_loadable"] is True
    assert sc_data["bt_capabilities"]["settings_enabled"] is True
    assert sc_data["bt_capabilities"]["transfer_verified"] is False

    # Real subprocess --native-probe bt verifies libtorrent binding offline without live peer transfer
    p_bt = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-m", "cozone", "--native-probe", "bt"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert p_bt.returncode == 0, p_bt.stderr
    bt_data = json.loads(p_bt.stdout.strip())
    assert bt_data["probe"] == "bt" and bt_data["ok"] is True
    assert bt_data["component_present"] is True and bt_data["component_loadable"] is True
    assert bt_data["settings_enabled"] is True and bt_data["transfer_verified"] is False
    assert bt_data["version"].startswith("2.0.")

    # Real subprocess --native-probe js still works unmodified
    p_js = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-m", "cozone", "--native-probe", "js"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert p_js.returncode == 0, p_js.stderr
    js_data = json.loads(p_js.stdout.strip())
    assert js_data["probe"] == "js" and js_data["ok"] is True
