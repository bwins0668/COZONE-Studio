"""The resource integration guard permits only the pure owned parser command."""
import ast
from pathlib import Path
import subprocess
import sys

import pytest

from tests.tools.v026_owned_parse_guard import (
    PARSE_ARGUMENTS, PARSE_CREATION_FLAGS, PROFILE_KEYS, owned_parse_command, owned_parse_spawn,
)

ROOT = Path(__file__).resolve().parents[1]
OWNED_TEMP = ROOT / "unused-owned-temp-guard"


def options():
    return dict(cwd=str(ROOT), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, creationflags=PARSE_CREATION_FLAGS,
                env={key: str(OWNED_TEMP / "parser") for key in PROFILE_KEYS})


def test_exact_pure_parser_and_suspended_stdio_are_allowed():
    command = [sys.executable, *PARSE_ARGUMENTS]
    assert owned_parse_command(command, executable=sys.executable, root=ROOT, cwd=ROOT)
    assert owned_parse_spawn(command, executable=sys.executable, root=ROOT,
                             options=options(), owned_temp_root=OWNED_TEMP)


@pytest.mark.parametrize("arguments", [
    ("-c", "pass"),
    ("-m", "cozone.core.resource_parse_worker"),
    (*PARSE_ARGUMENTS, "--extra"),
    ("-s", "-B", "-X", "utf8", "-m", "cozone.core.resource_browser_worker"),
    ("-s", "-B", "-X", "utf8", "-m", "cozone.core.resource_fetch_worker"),
    ("-s", "-B", "-X", "utf8", "-m", "cozone.worker_proc"),
    ("--worker",),
])
def test_other_module_code_or_extra_argument_is_rejected(arguments):
    assert not owned_parse_command([sys.executable, *arguments], executable=sys.executable,
                                   root=ROOT, cwd=ROOT)


def test_foreign_interpreter_or_working_directory_is_rejected(tmp_path):
    command = [sys.executable, *PARSE_ARGUMENTS]
    assert not owned_parse_command([str(tmp_path / "python.exe"), *PARSE_ARGUMENTS],
                                   executable=sys.executable, root=ROOT, cwd=ROOT)
    assert not owned_parse_command(command, executable=sys.executable, root=ROOT, cwd=tmp_path)
    assert not owned_parse_command(command, executable=sys.executable, root=ROOT, cwd=None)


@pytest.mark.parametrize("changed", [
    dict(stdin=None), dict(stdout=None), dict(stderr=subprocess.PIPE),
    dict(creationflags=0), dict(creationflags=PARSE_CREATION_FLAGS | 0x01000000),
    dict(shell=True), dict(executable="another.exe"),
])
def test_missing_ownership_boundary_or_shell_override_is_rejected(changed):
    candidate = options()
    candidate.update(changed)
    assert not owned_parse_spawn([sys.executable, *PARSE_ARGUMENTS], executable=sys.executable,
                                 root=ROOT, options=candidate, owned_temp_root=OWNED_TEMP)


@pytest.mark.parametrize("environment", [
    None,
    {},
    {**options()["env"], "PYTHONPATH": str(ROOT)},
    {**options()["env"], "PYTHONHOME": str(ROOT)},
    {**options()["env"], "pythonpath": str(ROOT)},
    {**options()["env"], "HOME": str(ROOT.parent)},
    {**options()["env"], "Home": str(OWNED_TEMP)},
])
def test_inherited_or_python_startup_environment_cannot_replace_pure_worker(environment):
    candidate = options()
    if environment is None:
        candidate.pop("env")
    else:
        candidate["env"] = environment
    assert not owned_parse_spawn([sys.executable, *PARSE_ARGUMENTS], executable=sys.executable,
                                 root=ROOT, options=candidate, owned_temp_root=OWNED_TEMP)


def workflow_spawn_witness():
    tree = ast.parse((ROOT / "tests/test_v0262_search_only_workflow.py").read_text("utf-8"))
    wrapper = next(node for node in ast.walk(tree)
                   if isinstance(node, ast.FunctionDef) and node.name == "observed_popen")
    calls, processes = [], []

    def original(command, *args, **kwargs):
        process = object()
        calls.append((command, args, kwargs, process))
        return process

    namespace = dict(original_popen=original, parse_procs=processes, PYTHON=Path(sys.executable), evidence=OWNED_TEMP,
                     ROOT=ROOT, owned_parse_command=owned_parse_command, owned_parse_spawn=owned_parse_spawn)
    exec(compile(ast.Module(body=[wrapper], type_ignores=[]), "<actual workflow spawn guard>", "exec"), namespace)
    return namespace["observed_popen"], calls, processes


def test_workflow_spawn_guard_records_only_the_exact_owned_parser():
    launch, calls, processes = workflow_spawn_witness()
    process = launch([sys.executable, *PARSE_ARGUMENTS], **options())
    assert len(calls) == 1 and processes == [process]


@pytest.mark.parametrize("command", [
    subprocess.list2cmdline([sys.executable, *PARSE_ARGUMENTS]),
    '"python.exe" -s -B -X utf8 -m "cozone.core.resource_parse_worker"',
])
def test_workflow_command_string_cannot_bypass_suspended_stdio_guard(command):
    launch, calls, processes = workflow_spawn_witness()
    with pytest.raises(AssertionError, match="explicit argv"):
        launch(command, **options())
    assert calls == [] and processes == []


def test_workflow_positional_options_cannot_bypass_parser_spawn_guard():
    launch, calls, processes = workflow_spawn_witness()
    with pytest.raises(AssertionError, match="keyword process options"):
        launch([sys.executable, *PARSE_ARGUMENTS], 0, None, None, None, None, None, None, False, str(ROOT))
    assert calls == [] and processes == []
