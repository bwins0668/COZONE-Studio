"""Cold CLI proof of the search-only product contract, with native BT imports denied.

The deny finder is installed inside each new interpreter before any product
module is loaded. A legacy default-probe wrapper child is also refused before
it can escape that finder. No old transfer or user resource is exercised.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

import native_deps
from cozone.core.bt_policy import BT_REMOVED_MESSAGE

ROOT = Path(__file__).resolve().parents[1]
AUDIT_MARKER = "@@OG_NATIVE_BT_IMPORT_AUDIT@@"
COLD_SCRIPT = r'''
import json
from pathlib import Path
import runpy
import subprocess
import sys

prefixes = ("libtorrent", "cozone.engines.bt_engine", "cozone.engines.bt_session")
attempts, children = [], []

class NativeBTImportDenied(BaseException):
    pass

class DenyNativeBT:
    def find_spec(self, fullname, path=None, target=None):
        if any(fullname == prefix or fullname.startswith(prefix + ".") for prefix in prefixes):
            attempts.append(fullname)
            raise NativeBTImportDenied(fullname)
        return None

class NoNativeProbeWrapper(subprocess.Popen):
    def __init__(self, args, *positional, **keywords):
        words = list(args) if isinstance(args, (list, tuple)) else str(args).split()
        if any(word in ("--native-probe", "--resource-bt-probe") for word in words):
            children.append([str(word) for word in words])
            raise NativeBTImportDenied("native probe wrapper child")
        super().__init__(args, *positional, **keywords)

subprocess.Popen = NoNativeProbeWrapper
sys.meta_path.insert(0, DenyNativeBT())
sys.path.insert(0, sys.argv[1])
sys.argv = ["cozone", *sys.argv[2:]]
code, failure = 0, ""
try:
    runpy.run_module("cozone", run_name="__main__")
except SystemExit as exc:
    code = exc.code if type(exc.code) is int else 1
except BaseException as exc:
    code, failure = 93, type(exc).__name__ + ": " + str(exc)
finally:
    loaded = sorted(name for name in sys.modules
                    if any(name == prefix or name.startswith(prefix + ".") for prefix in prefixes))
    audit = {"attempts": attempts, "loaded_modules": loaded, "blocked_wrapper_children": children,
             "pyside6_loaded": any(name == "PySide6" or name.startswith("PySide6.") for name in sys.modules),
             "failure": failure}
    print("@@OG_NATIVE_BT_IMPORT_AUDIT@@" + json.dumps(audit, ensure_ascii=True), flush=True)
raise SystemExit(code)
'''


def _cold_cli(parent, child_env, *argv):
    root = parent / "cold-cli"
    root.mkdir()
    script = root / "entry.py"
    script.write_text(COLD_SCRIPT, encoding="utf-8")
    home, appdata, local, temporary, deno = (root / name for name in ("home", "appdata", "local", "tmp", "deno"))
    for path in (home, appdata, local, temporary, deno):
        path.mkdir()
    # v0.44: the revival gate defaults open; this cold proof pins the closed-gate contract, so the child's profile
    # starts with exactly that one setting (the audit below proves the diagnostics wrote nothing else).
    (appdata / "COZONE").mkdir()
    (appdata / "COZONE" / "settings.json").write_text('{"bt_enabled": false}', encoding="utf-8")
    env = child_env()
    env.update(HOME=str(home), USERPROFILE=str(home), APPDATA=str(appdata), LOCALAPPDATA=str(local),
               TEMP=str(temporary), TMP=str(temporary), DENO_DIR=str(deno), DENO_NO_UPDATE_CHECK="1",
               PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1", QT_QPA_PLATFORM="offscreen")
    env["HOMEDRIVE"], env["HOMEPATH"] = os.path.splitdrive(str(home))
    for name in ("PYTHONHOME", "PYTHONPATH", "QT_PLUGIN_PATH", "QML2_IMPORT_PATH", "QTWEBENGINEPROCESS_PATH"):
        env.pop(name, None)
    process = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", str(script), str(ROOT), *argv],
        cwd=ROOT, env=env, input=b"{}", capture_output=True, timeout=60)
    out, err = process.stdout.decode("utf-8", "replace"), process.stderr.decode("utf-8", "replace")
    lines = [line for line in out.splitlines() if line.strip()]
    audits = [line for line in lines if line.startswith(AUDIT_MARKER)]
    assert len(audits) == 1, out + err
    audit = json.loads(audits[0][len(AUDIT_MARKER):])
    assert audit["attempts"] == audit["loaded_modules"] == audit["blocked_wrapper_children"] == [], audit
    assert audit["failure"] == "", audit
    replies = [line for line in lines if not line.startswith(AUDIT_MARKER)]
    assert len(replies) == 1 and replies[0].isascii(), out + err
    profile = appdata / "COZONE"
    assert sorted(p.name for p in profile.iterdir()) == ["settings.json"], \
        "a diagnostic wrote into the application profile beyond the seeded closed gate"
    return json.loads(replies[0]), process.returncode, audit, err


@pytest.mark.parametrize("argv", [("--selfcheck",), ("--native-probe", "bt"),
                                  ("--native-probe", "bt", "js"), ("--resource-bt-probe",)])
def test_cold_cli_never_discovers_or_imports_native_bt(og_tmp, child_env, argv):
    reply, code, audit, err = _cold_cli(og_tmp, child_env, *argv)
    if argv == ("--selfcheck",):
        assert code == 0 and "error" not in reply, (reply, err)
        assert reply["resource_search"] is True and reply["built_in_bt_download"] is False
        assert "libtorrent" not in reply
    else:
        assert code == 2 and reply["ok"] is False and reply["supported"] is False, (reply, err)
        assert reply["built_in_bt_download"] is False and reply["note"] == BT_REMOVED_MESSAGE
        assert audit["pyside6_loaded"] is False, "retired native requests reached Qt setup"


@native_deps.requires_deno_ejs
def test_default_native_probe_runs_the_real_js_solver_without_bt_or_wrapper_child(og_tmp, child_env):
    import importlib.metadata as metadata

    reply, code, _audit, err = _cold_cli(og_tmp, child_env, "--native-probe")
    assert code == 0 and reply["ok"] is True and reply["probe"] == "js", (reply, err)
    assert "bt" not in reply
    assert reply["deno"] == metadata.version("deno") and reply["ejs"] == metadata.version("yt-dlp-ejs")
    assert reply["source"] == "python package"
    assert Path(reply["path"]) == native_deps.deno_exe()


def test_native_lock_only_requires_supported_js_runtime_projects():
    rows = {}
    for line in (ROOT / "requirements.native.lock.txt").read_text("utf-8").splitlines():
        match = re.match(r"^\s*([A-Za-z0-9_.-]+)==([^\s;]+)\s+--hash=sha256:([0-9a-f]{64})\s*$", line)
        if match:
            name, version, digest = match.groups()
            rows[name.casefold()] = (version, digest)
    # v0.44: libtorrent joins the native lock for the full variant (lite still excludes it at packaging time).
    assert set(rows) == {"deno", "yt-dlp-ejs", "libtorrent"}
    assert all(version and len(digest) == 64 for version, digest in rows.values())
