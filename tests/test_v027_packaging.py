"""Real new-media runtime assets must survive pinning and collection intact."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
from types import ModuleType, SimpleNamespace

import pytest

from tools import v026_native_assets as native

ROOT = Path(__file__).resolve().parents[1]
MEDIA_ASSETS = (
    "cozone/resources/media_observer.js",
    "cozone/resources/mse_observer.js",
    "cozone/resources/platform-capabilities.json",
)


def test_new_media_assets_are_pinned_and_collected_from_the_actual_checkout():
    metadata = json.loads((ROOT / native.DISTRIBUTION).read_text("utf-8"))
    assert set(MEDIA_ASSETS) <= native.RUNTIME_PATHS
    rows = dict(native.packaging_inputs(ROOT))
    for relative in MEDIA_ASSETS:
        source = ROOT / relative
        raw = source.read_bytes()
        expected = metadata["runtime_files"][relative]
        assert expected["bytes"] == len(raw) and expected["sha256"] == hashlib.sha256(raw).hexdigest()
        assert expected["destination"] == "cozone/resources"
        assert rows[str(source)] == "cozone/resources"
    assert not any(name.endswith(".zip") for name in rows)


@pytest.fixture(scope="module")
def runtime_copy(tmp_path_factory):
    """Copy only tracked runtime inputs; mutate no source or user-profile bytes."""
    root = tmp_path_factory.mktemp("media_runtime")
    metadata = json.loads((ROOT / native.DISTRIBUTION).read_text("utf-8"))
    for relative in [*metadata["runtime_files"], native.DISTRIBUTION]:
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, target)
    # The collection gate also verifies the vendored source inventory.
    shutil.copytree(ROOT / "cozone/_vendor", root / "cozone/_vendor", dirs_exist_ok=True)
    native.packaging_inputs(root)
    return root


@pytest.mark.parametrize("relative", MEDIA_ASSETS)
def test_changed_media_asset_stops_collection(runtime_copy, relative):
    target = runtime_copy / relative
    original = target.read_bytes()
    try:
        # Preserve length so this proves byte identity, not only a size check.
        target.write_bytes(bytes((original[0] ^ 1,)) + original[1:])
        with pytest.raises(ValueError, match="size or SHA-256 mismatch"):
            native.packaging_inputs(runtime_copy)
    finally:
        target.write_bytes(original)


@pytest.mark.parametrize(("arguments", "configure"), [
    ([], True),
    (["--selfcheck"], True),
    (["--worker"], True),
    (["--worker", "--media-transport-worker"], True),
    (["--media-transport-worker"], False),
], ids=("gui", "selfcheck", "task_worker", "media_word_after_worker", "media_worker"))
def test_runtime_hook_keeps_media_worker_cold_and_other_modes_unchanged(monkeypatch, tmp_path, arguments, configure):
    calls = []
    helpers = ModuleType("_pyi_rth_utils")
    helpers.prepend_path_to_environment_variable = lambda path, key: calls.append(("path", path, key))
    helpers.qt = SimpleNamespace(
        ensure_single_qt_bindings_package=lambda binding: calls.append(("binding", binding)),
        create_embedded_qt_conf=lambda binding, path: calls.append(("conf", binding, path)))
    monkeypatch.setitem(sys.modules, "_pyi_rth_utils", helpers)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setattr(sys, "argv", ["COZONE.exe", *arguments])
    monkeypatch.setenv("QT_PLUGIN_PATH", "owned-prior-plugin-path")
    monkeypatch.setenv("QML2_IMPORT_PATH", "owned-prior-qml-path")
    hook = ROOT / "pyi_hooks/rthooks/pyi_rth_pyside6_og.py"
    runpy.run_path(str(hook), run_name="__owned_media_runtime_hook__")
    assert calls[:2] == [("binding", "PySide6"), ("path", str(tmp_path), "PATH")]
    expected = [("conf", "PySide6", str(tmp_path / "PySide6"))] if configure else []
    assert calls[2:] == expected


@pytest.mark.skipif(os.name != "nt", reason="The release build uses Windows PowerShell")
@pytest.mark.parametrize("payload", (b"", bytes(range(256)) * 1024), ids=("empty", "binary"))
def test_build_asset_hash_works_in_cold_powershell_without_optional_modules(tmp_path, child_env, payload):
    source = tmp_path / "binary fixture.bin"
    source.write_bytes(payload)
    def quote(value):
        return "'" + str(value).replace("'", "''") + "'"
    script = "\n".join((
        "$ErrorActionPreference='Stop'",
        "Remove-Module Microsoft.PowerShell.Utility -Force -ErrorAction SilentlyContinue",
        "$env:PSModulePath=''",
        "$PSModuleAutoLoadingPreference='None'",
        "if (Get-Command Get-FileHash -ErrorAction SilentlyContinue) { throw 'Get-FileHash unexpectedly available' }",
        "$tokens=$null; $parseErrors=$null",
        "$ast=[System.Management.Automation.Language.Parser]::ParseFile(" + quote(ROOT / "build.ps1")
        + ", [ref]$tokens, [ref]$parseErrors)",
        "if ($parseErrors.Count) { throw 'build script parse error' }",
        "$functions=@($ast.FindAll({param($node) "
        + "$node -is [System.Management.Automation.Language.FunctionDefinitionAst]"
        + " -and $node.Name -eq 'Get-ReviewedFileSha256'}, $true))",
        "if ($functions.Count -ne 1) { throw 'reviewed streaming hash helper absent' }",
        ". ([scriptblock]::Create($functions[0].Extent.Text))",
        "$result=Get-ReviewedFileSha256 " + quote(source),
        "[Console]::Out.WriteLine($result)",
    ))
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    process = subprocess.run(
        [str(shell), "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        stdin=subprocess.DEVNULL, capture_output=True, env=child_env(), cwd=tmp_path, timeout=30,
    )
    assert process.returncode == 0, process.stderr.decode("utf-8", "replace")
    assert process.stdout.strip().decode("ascii") == hashlib.sha256(payload).hexdigest()
