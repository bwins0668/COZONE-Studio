"""The release policy fails a crashed worker explicitly and accounts for unexecuted collection entries."""
import json
import subprocess
import sys


def test_two_workers_fail_without_restart_and_expose_unexecuted_cases(og_tmp, child_env):
    case_file = og_tmp / "test_crash_policy_case.py"
    case_file.write_text('''
import os
from pathlib import Path
import pytest

@pytest.mark.parametrize("case", range(8))
def test_case(case):
    Path("actual-" + str(case)).write_text(os.environ["PYTEST_XDIST_WORKER"], encoding="utf-8")
    if case == 0:
        os._exit(37)
    assert case > 0
''', "utf-8")
    evidence = og_tmp / "evidence"
    env = child_env(og_tmp / "profile")
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "pytest", "-q", "-p", "no:cacheprovider",
         "-p", "xdist.plugin", "-p", "tests.tools.validation_evidence", "--capture=sys",
         "-n", "2", "--max-worker-restart=0", f"--og-evidence-dir={evidence}", str(case_file)],
        cwd=og_tmp, env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=30,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert "crashed while running" in output, output
    assert "replacing crashed worker" not in output.lower(), output

    worker_files = list(evidence.glob("gw*.jsonl"))
    assert len(worker_files) == 2, "a replacement must not quietly run in the release policy"
    worker_rows = [[json.loads(line) for line in path.read_text("utf-8").splitlines()] for path in worker_files]
    configured = [row for rows in worker_rows for row in rows if row["event"] == "configure"]
    assert len(configured) == 2 and {row["worker"] for row in configured} == {"gw0", "gw1"}
    collections = [set(row["nodeids"]) for rows in worker_rows for row in rows if row["event"] == "collection"]
    assert len(collections) == 2 and len(collections[0]) == 8 and collections[0] == collections[1]
    collected = collections[0]
    calls = {row["nodeid"] for rows in worker_rows for row in rows if row["event"] == "call"}
    reports = [json.loads(line) for path in evidence.glob("*.jsonl")
               for line in path.read_text("utf-8").splitlines()]
    failed = {row["nodeid"] for row in reports if row["event"] == "report" and row["outcome"] == "failed"}
    passed = {row["nodeid"] for row in reports if row["event"] == "report"
              and row["when"] == "call" and row["outcome"] == "passed"}
    crashed = next(nodeid for nodeid in collected if nodeid.endswith("[0]"))
    assert failed == {crashed} and crashed in calls and crashed not in passed
    assert any(row["event"] == "report" and row.get("nodeid") == crashed
               and "crashed" in row.get("failure", "").lower() for row in reports)
    unexecuted = collected - calls
    assert unexecuted and passed <= calls <= collected and not (unexecuted & passed)
    actual = {int(path.name.removeprefix("actual-")) for path in og_tmp.glob("actual-*")}
    assert actual == {int(nodeid.rsplit("[", 1)[1][:-1]) for nodeid in calls}
    print(json.dumps({"policy": "max-worker-restart=0", "returncode": result.returncode,
                      "workers": sorted(row["worker"] for row in configured),
                      "collected": sorted(collected), "calls": sorted(calls), "failed": sorted(failed),
                      "passed": sorted(passed), "unexecuted": sorted(unexecuted)}, ensure_ascii=False))
