"""Native diagnostics retain the offline JS solver and reject retired BT probes.

The real source JS child still uses the installed deno and yt-dlp-ejs scripts.
Cold subprocess import-denial coverage lives in test_v0262_no_bt_packaging.py;
the frozen builds are checked by test_frozen_smoke.py with --frozen.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

import native_deps
from cozone import __main__ as main_mod
from cozone.core.bt_policy import BT_REMOVED_MESSAGE

ROOT = Path(__file__).resolve().parents[1]


def _probe(env: dict, *parts: str, timeout: float = 300) -> tuple[dict, int, str]:
    p = subprocess.run([sys.executable, "-X", "utf8", "-m", "cozone", "--native-probe", *parts], cwd=str(ROOT),
                       env=env, capture_output=True, timeout=timeout)
    out = p.stdout.decode("utf-8", "replace")
    lines = [ln for ln in out.splitlines() if ln.strip()]
    assert len(lines) == 1, f"--native-probe must print exactly one line:\n{out}\n{p.stderr.decode('utf-8', 'replace')}"
    assert lines[0].isascii()
    return json.loads(lines[0]), p.returncode, p.stderr.decode("utf-8", "replace")


@native_deps.requires_deno_ejs
def test_js_runs_the_deno_with_the_ejs_scripts(og_tmp, child_env):
    import importlib.metadata as md

    appdata = og_tmp / "appdata"
    appdata.mkdir()
    info, rc, err = _probe(child_env(appdata), "js")
    assert rc == 0 and info["ok"] is True, (info, err)
    assert info["probe"] == "js" and info["deno"] == md.version("deno") and info["ejs"] == md.version("yt-dlp-ejs")
    assert info["source"] == "python package", "the scripts come from the yt-dlp-ejs package, never a download"
    assert Path(info["path"]) == native_deps.deno_exe() and info["in_bundle"] is None
    assert not list(appdata.iterdir()), "nothing of %APPDATA% is touched"


@pytest.mark.parametrize("parts", [("bt",), ("bt", "js"), ("js", "bt"), ("bt", "bt")])
def test_bt_is_explicitly_unsupported_before_any_native_probe(monkeypatch, capsys, parts):
    from cozone.core import bt_policy

    def forbidden(*args, **kwargs):
        pytest.fail("a native probe ran while BT policy gate was closed")

    bt_policy.override_bt_enabled(False)
    try:
        monkeypatch.setattr(main_mod, "_probe_js", forbidden)
        monkeypatch.setattr(main_mod, "_probe_bt", forbidden, raising=False)
        monkeypatch.setattr(bt_policy, "_try_load_libtorrent", forbidden)
        monkeypatch.setattr(subprocess, "run", forbidden)
        assert main_mod.native_probe_main(list(parts)) == 2
        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == 1 and lines[0].isascii()
        payload = json.loads(lines[0])
        assert payload["probe"] == "bt" and payload["ok"] is False and payload["supported"] is False
        assert payload["built_in_bt_download"] is False and payload["settings_enabled"] is False
        assert payload["transfer_verified"] is False and payload["note"] == BT_REMOVED_MESSAGE
    finally:
        bt_policy.override_bt_enabled(None)


def test_an_unknown_part_is_refused(child_env):
    info, rc, _ = _probe(child_env(), "media")
    assert rc == 2 and info["ok"] is False and "media" in info["note"]


@pytest.mark.parametrize("ok, code", [(True, 0), (False, 7)])
def test_default_and_explicit_js_share_the_original_exit_code_without_a_child(monkeypatch, capsys, ok, code):
    calls = []

    def js():
        calls.append("js")
        return {"probe": "js", "ok": ok, "note": ""}

    def no_child(*args, **kwargs):
        pytest.fail("the single JS probe spawned a wrapper child")

    monkeypatch.setattr(main_mod, "_probe_js", js)
    monkeypatch.setattr(subprocess, "run", no_child)
    assert main_mod.native_probe_main(["js"]) == code
    assert main_mod.native_probe_main([]) == code
    assert calls == ["js", "js"]
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert lines == [{"probe": "js", "ok": ok, "note": ""}] * 2


@pytest.mark.parametrize("res, note", [
    ({"ok": True, "source": "builtin"}, "not the yt-dlp-ejs package"),
    ({"ok": False, "source": "", "note": "没有找到 deno"}, "没有找到 deno"),
])
def test_js_needs_the_package_scripts(monkeypatch, res, note):
    from cozone.core import updater

    base = {"ok": False, "deno": "2.9.8", "path": "x", "ejs": "0.8.0", "source": "", "seconds": 0.1, "note": ""}
    monkeypatch.setattr(updater, "js_selftest", lambda deno="": {**base, **res})
    out = main_mod._probe_js()
    assert out["ok"] is False and note in out["note"]


def test_a_frozen_js_probe_wants_the_bundled_deno(monkeypatch, og_tmp):
    from cozone.core import updater

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(og_tmp), raising=False)
    good = {"ok": True, "deno": "2.9.8", "path": str(og_tmp / "deno" / "deno.exe"), "ejs": "0.8.0",
            "source": "python package", "seconds": 0.1, "note": ""}
    monkeypatch.setattr(updater, "js_selftest", lambda deno="": dict(good))
    assert main_mod._probe_js()["ok"] is True
    monkeypatch.setattr(updater, "js_selftest", lambda deno="": {**good, "path": r"C:\Program Files\deno\deno.exe"})
    out = main_mod._probe_js()
    assert out["ok"] is False and "not the bundled one" in out["note"]
    assert main_mod._in_bundle(og_tmp / "runtime" / "MSVCP140.dll") is True
    assert main_mod._in_bundle(r"C:\Windows\System32\MSVCP140.dll") is False


@pytest.mark.parametrize("extra, expected_calls, expected_code", [(False, 1, 19), (True, 0, 2)])
def test_media_transport_dispatches_before_application_bootstrap(child_env, extra, expected_calls, expected_code):
    """Cold dispatcher witness; the transport producer owns its actual protocol tests."""
    script = r'''
import importlib.abc,json,sys,types
sys.path.insert(0,sys.argv[1])
blocked=[]
class Guard(importlib.abc.MetaPathFinder):
    def find_spec(self,fullname,path=None,target=None):
        if fullname.startswith(('PySide6','cozone.gui')) or fullname in (
            'cozone.core.settings','cozone.core.updater','cozone.core.logsetup'):
            blocked.append(fullname)
            raise AssertionError('early media transport loaded '+fullname)
sys.meta_path.insert(0,Guard())
from cozone import __main__ as entry
worker=types.ModuleType('cozone.core.media_transport')
calls=[]
def worker_main():
    calls.append('worker')
    return 19
worker.worker_main=worker_main
sys.modules[worker.__name__]=worker
sys.argv=['COZONE','--media-transport-worker']+(['unexpected'] if sys.argv[2]=='1' else [])
code=entry.main()
print(json.dumps(dict(code=code,calls=len(calls),blocked=blocked)))
'''
    process = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", script,
                              str(ROOT), "1" if extra else "0"], env=child_env(),
                             capture_output=True, timeout=30)
    assert process.returncode == 0, process.stderr.decode("utf-8", "replace")
    assert json.loads(process.stdout) == {"code": expected_code, "calls": expected_calls, "blocked": []}
