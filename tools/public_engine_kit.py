"""Export a fixed contributor kit or run its exact offline fixture test in a fresh Temp profile.

No platform registration, arbitrary module option, install, update or network flag.
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import os
import re
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MEMBERS = (
    "examples/__init__.py", "examples/public_engine_kit/__init__.py",
    "examples/public_engine_kit/engine.py",
    "examples/public_engine_kit/fixtures/public_item.json",
    "examples/public_engine_kit/fixtures/private_item.json",
    "examples/public_engine_kit/fixtures/one_pixel.png.b64",
    "tests/test_v024_public_engine_kit.py", "tools/public_engine_kit.py", "docs/公开引擎扩展模板.md",
)
SOURCE_FILES = (
    "cozone/__init__.py", "cozone/engines/base.py",
    "tests/conftest.py", "tests/site_server.py", "tests/tools/validation_evidence.py",
    "tools/run_validation_phase.py", "tools/validation_snapshot.py", "pytest.ini",
    "requirements.txt", "requirements.lock.txt", "requirements.native.lock.txt", "requirements-dev.txt",
)


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def payload():
    result = {}
    for name in MEMBERS:
        path = ROOT / name
        if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(ROOT):
            raise ValueError(f"kit member is missing or unsafe: {name}")
        result[name] = dict(bytes=path.stat().st_size, sha256=sha(path))
    return result


def export_kit(target):
    target = target.resolve()
    if target.exists() or target.is_relative_to(ROOT):
        raise ValueError("choose a new ZIP path outside the repository")
    files = payload()
    manifest = dict(schema=1, kind="public-engine-contributor-example", members=files,
                    standalone_app=False, registry_changed=False,
                    execution="explicit_existing_source_tree", source_files=SOURCE_FILES,
                    requires="A matching COZONE source checkout and its existing development dependencies")
    with zipfile.ZipFile(target, "x", compression=zipfile.ZIP_DEFLATED) as archive:
        for name in MEMBERS:
            archive.write(ROOT / name, name)
        archive.writestr("kit-manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    with zipfile.ZipFile(target) as archive:
        assert archive.testzip() is None and set(archive.namelist()) == set(MEMBERS) | {"kit-manifest.json"}
        for name, item in files.items():
            assert hashlib.sha256(archive.read(name)).hexdigest() == item["sha256"]
    assert payload() == files
    print(json.dumps(dict(status="kit_exported", zip=str(target), sha256=sha(target), members=len(MEMBERS))))


def source_tree(directory):
    """Require a complete, trusted checkout; the export contains no dependency installer."""
    directory = directory.resolve()
    missing = [name for name in SOURCE_FILES if not (directory / name).is_file()]
    if not (directory / ".git").exists():
        missing.append(".git (checkout or worktree)")
    if missing:
        raise ValueError("--source-tree requires a complete matching Git checkout: " + ", ".join(missing))
    return directory


def pytest_command(source, directory):
    # -P keeps the launcher's source CWD from shadowing the exported examples package.
    command = [sys.executable, "-B", "-P", "-X", "utf8", "-m", "pytest",
               str(ROOT / "tests/test_v024_public_engine_kit.py"), "-c", str(source / "pytest.ini"),
               "--rootdir", str(ROOT), "--confcutdir", str(ROOT),
               "-q", "-n0", "-p", "xdist.plugin", "-p", "no:cacheprovider", "--capture=sys"]
    if source != ROOT:
        # External exports have no conftest. Load only this checkout's fixed isolation hooks.
        command += ["-p", "tests.conftest"]
    return command + ["--og-validation-phase=all", "--og-case-timeout=180",
                      "--og-evidence-dir=" + str(directory / "workers")]


def check_kit(directory, source):
    source = source_tree(source)
    sys.path.insert(0, str(source / "tools"))
    import run_validation_phase as phase_hooks
    import validation_snapshot as snapshot_hooks

    for module, name in ((phase_hooks, "run_validation_phase"), (snapshot_hooks, "validation_snapshot")):
        if Path(module.__file__).resolve() != source / "tools" / (name + ".py") or module.ROOT != source:
            raise ValueError("validation hooks must belong to the selected source tree")
    execute, snapshot = phase_hooks.execute, snapshot_hooks.snapshot

    directory = directory.resolve()
    if directory.exists() or not directory.is_relative_to(Path(tempfile.gettempdir()).resolve()):
        raise ValueError("choose a fresh evidence directory under the current Temp directory")
    files = payload()
    before = snapshot()
    directory.mkdir(parents=True, exist_ok=False)
    profile = directory / "profile"
    appdata, localdata, scratch = profile / "AppData/Roaming", profile / "AppData/Local", directory / "tmp"
    for path in (profile, appdata, localdata, scratch):
        path.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("PYTEST_PLUGINS", None)
    env.update(USERPROFILE=str(profile), HOME=str(profile), APPDATA=str(appdata), LOCALAPPDATA=str(localdata),
               TEMP=str(scratch), TMP=str(scratch),
               PYTHONPATH=os.pathsep.join(dict.fromkeys((str(ROOT), str(source)))), PYTHONDONTWRITEBYTECODE="1",
               PYTHONUTF8="1", PYTHONNOUSERSITE="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
               PIP_NO_INDEX="1", PIP_DISABLE_PIP_VERSION_CHECK="1", OG_VISITOR="0")
    if os.name == "nt":
        env["HOMEDRIVE"], env["HOMEPATH"] = profile.drive, str(profile)[len(profile.drive):]
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        env[key] = ""
    env["NO_PROXY"] = "127.0.0.1,localhost"
    # Ignore inherited test-artifact roots as well as application profiles.
    env["OG_TEST_ORIGINAL_LOCALAPPDATA"] = str(localdata)
    command = pytest_command(source, directory)
    # Existing launcher preserves the owned process handle and has a whole-process deadline.
    result = execute(command, directory / "pytest.log", 300, env=env)
    after = snapshot()
    result.update(schema=1, kind="public-engine-kit-only", kit_root=str(ROOT), source_tree=str(source),
                  launcher_pid=result["pid"],
                  payload_unchanged=payload() == files,
                  source_unchanged=before["files"] == after["files"],
                  dependencies_unchanged=before["dependencies"] == after["dependencies"],
                  dependencies_match_locks=all(d["installed"] == d["required"]
                                               for d in before["dependencies"].values()),
                  head_unchanged=before["head"] == after["head"], whole_application_verified=False)
    for name, value in (("source-before.json", before), ("source-after.json", after), ("payload.json", files)):
        (directory / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", "utf-8")
    valid = result["exit_code"] == 0 and not result["timed_out"] and all(result[key] for key in (
        "payload_unchanged", "source_unchanged", "dependencies_unchanged", "dependencies_match_locks",
        "head_unchanged"))
    if valid:
        try:
            paths = list((directory / "workers").glob("*.jsonl"))
            assert len(paths) == 1
            events = [json.loads(line) for line in paths[0].read_text("utf-8").splitlines()]
            assert events[0]["event"] == "configure" and events[-1]["event"] == "unconfigure"
            # Windows venv's owned launcher can spawn a different pytest PID.
            # Bind the sole evidence sink to its actual configure identity,
            # retaining the launcher's separately observed handle/exit above.
            master_pid = events[0]["pid"]
            assert type(master_pid) is int and master_pid > 0
            assert paths[0].name == f"master-{master_pid}.jsonl"
            assert events[0]["worker"] == "master"
            result["pytest_master_pid"] = master_pid
            assert collections.Counter(e["event"] for e in events if e["event"] in
                                       ("configure", "collection", "session_finish", "unconfigure")) == {
                                           "configure": 1, "collection": 1, "session_finish": 1, "unconfigure": 1}
            assert [e["exitstatus"] for e in events if e["event"] == "session_finish"] == [0]
            assert paths[0].with_suffix(".trace.log").read_bytes() == b""
            nodes = [e["nodeids"] for e in events if e["event"] == "collection"]
            assert len(nodes) == 1 and nodes[0] and len(nodes[0]) == len(set(nodes[0]))
            assert all(n.startswith("tests/test_v024_public_engine_kit.py::") for n in nodes[0])
            reports = [e for e in events if e["event"] == "report"]
            assert all(e["outcome"] == "passed" for e in reports)
            for phase in ("setup", "call", "teardown"):
                expected = collections.Counter({n: 1 for n in nodes[0]})
                assert collections.Counter(e["nodeid"] for e in events if e["event"] == phase) == expected
                assert collections.Counter(e["nodeid"] for e in reports if e["when"] == phase) == expected
            text = (directory / "pytest.log").read_text("utf-8", errors="replace")
            assert re.search(rf"\b{len(nodes[0])} passed\b", text)
            result.update(collected=len(nodes[0]), passed=len(nodes[0]), trace_empty=True,
                          event_sha256=sha(paths[0]), log_sha256=sha(directory / "pytest.log"),
                          trace_sha256=sha(paths[0].with_suffix(".trace.log")))
        except (AssertionError, KeyError, ValueError, OSError) as error:
            result["verification_error"] = f"{type(error).__name__}: {error}"
            valid = False
    result["status"] = "kit_fixture_tests_passed" if valid else "kit_fixture_check_failed"
    (directory / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", "utf-8")
    print(json.dumps(dict(status=result["status"], evidence=str(directory), result_sha256=sha(directory / "result.json"))))
    return 0 if valid else 1


def main():
    if not __debug__:
        raise SystemExit("Assertions are required; do not use -O")
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    export = actions.add_parser("export")
    export.add_argument("--out", type=Path, required=True)
    check = actions.add_parser("check")
    check.add_argument("--evidence-root", type=Path, required=True)
    check.add_argument("--source-tree", type=Path, default=ROOT,
                       help="trusted complete matching Git checkout with existing locked development dependencies")
    args = parser.parse_args()
    if args.action == "export":
        export_kit(args.out)
        return 0
    return check_kit(args.evidence_root, args.source_tree)


if __name__ == "__main__":
    raise SystemExit(main())
