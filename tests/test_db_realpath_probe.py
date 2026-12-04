"""tools/db_realpath_probe: the skeleton only (offline; the network walk is a manual gate)."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

_PATH = Path(__file__).resolve().parents[1] / "tools" / "db_realpath_probe.py"
_spec = importlib.util.spec_from_file_location("db_realpath_probe", _PATH)
probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe)


def test_exit_codes_are_distinct_and_nonzero():
    codes = list(probe.EXIT_CODES.values())
    assert len(set(codes)) == len(codes) and 0 not in codes


def test_first_failure_decides_exit_code(tmp_path):
    rep = probe.Report("x")
    assert rep.exit_code == probe.EXIT_CODES["setup"]  # nothing walked is no success
    rep.add("setup", True)
    assert rep.exit_code == 0
    rep.add("detail_geometry", False)
    rep.add("detail_state", False)
    assert rep.exit_code == probe.EXIT_CODES["detail_geometry"]
    rep.write(tmp_path / "a" / "r.json")
    data = json.loads((tmp_path / "a" / "r.json").read_text(encoding="utf-8"))
    assert data["exit_code"] == 16 and data["steps"][0]["step"] == "setup"


def test_unknown_step_and_stop():
    rep = probe.Report("x")
    with pytest.raises(KeyError):
        rep.add("nope", True)
    with pytest.raises(probe.ProbeStop):
        rep.add("catalog", False, stop=True)


def test_wait_until():
    now = [0.0]
    kw = dict(sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0])
    pumped = []
    assert probe.wait_until(lambda: now[0] >= 0.1, 1, lambda: pumped.append(1), **kw)
    assert len(pumped) >= 5
    assert not probe.wait_until(lambda: False, 0.5, **kw)
    assert probe.wait_until(lambda: True, 0, **kw)


def test_fill_ratio_catches_the_orphan_host():
    assert probe.fill_ratio((100, 30), (1300, 850)) < 0.01
    assert probe.fill_ratio((1280, 790), (1300, 850)) > 0.6
    assert probe.fill_ratio((1, 1), (0, 0)) == 0.0


def test_isolate_profile_redirects_every_root():
    env = {"APPDATA": "real", "LOCALAPPDATA": "real", "USERPROFILE": "real"}
    base = probe.isolate_profile(env)
    assert {env["APPDATA"], env["LOCALAPPDATA"], env["USERPROFILE"]} == {str(base)}
    assert base.is_dir()
    base.rmdir()


def test_visible_in_window_rejects_clipped_child():
    from PySide6.QtWidgets import QApplication, QLabel, QWidget

    app = QApplication.instance() or QApplication([])
    win = QWidget()
    win.resize(300, 200)
    shown, clipped = QLabel("a", win), QLabel("b", win)
    shown.setGeometry(0, 0, 50, 20)
    clipped.setGeometry(400, 400, 50, 20)
    win.show()
    app.processEvents()
    try:
        assert probe.visible_in_window(shown)
        assert not probe.visible_in_window(clipped)
    finally:
        win.close()


def _fake_run(code, payload):
    def run(cmd, *, stdout, stderr, timeout):
        stdout.write(json.dumps(payload).encode())
        return SimpleNamespace(returncode=code)

    return run


def test_probe_exe(tmp_path):
    exe = tmp_path / "COZONE.exe"
    exe.write_bytes(b"\0".join(m.encode() for m in probe.BUNDLED_MODULES))
    rep = probe.Report("exe")
    probe.probe_exe(exe, rep, run=_fake_run(0, {"version": "0.89.1", "variant": "full"}))
    assert rep.exit_code == 0 and "0.89.1" in rep.steps[1]["detail"]

    exe.write_bytes(b"old build")
    rep = probe.Report("exe")
    probe.probe_exe(exe, rep, run=_fake_run(0, {"version": "0.89.0"}))
    assert rep.exit_code == probe.EXIT_CODES["exe_modules"]

    rep = probe.Report("exe")
    probe.probe_exe(exe, rep, run=_fake_run(1, {}))
    assert rep.exit_code == probe.EXIT_CODES["exe_selfcheck"]


def test_main_exe_missing(tmp_path):
    out = tmp_path / "r.json"
    code = probe.main(["--exe", str(tmp_path / "none.exe"), "--json", str(out)])
    assert code == probe.EXIT_CODES["exe_missing"]
    assert json.loads(out.read_text(encoding="utf-8"))["mode"] == "exe"


def test_modes_are_exclusive():
    with pytest.raises(SystemExit):
        probe.build_parser().parse_args(["--anonymous", "--interactive-login"])
