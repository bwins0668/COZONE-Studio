"""Run one release phase with a whole-command deadline, stable logs and source evidence."""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def execute(command: list[str], log: Path, deadline: float, *, env: dict[str, str] | None = None) -> dict:
    started = time.monotonic()
    with log.open("xb") as output:
        process = subprocess.Popen(command, cwd=ROOT, env=env, stdout=output, stderr=subprocess.STDOUT,
            start_new_session=os.name != "nt",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        timed_out = False
        try:
            code = process.wait(timeout=deadline)
        except subprocess.TimeoutExpired:
            timed_out = True
            # Popen retains the handle of the process we created. Never select by executable name.
            if os.name == "nt":
                stop = subprocess.run([str(Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"),
                    "/PID", str(process.pid), "/T", "/F"], stdout=output, stderr=subprocess.STDOUT,
                    timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)
                if stop.returncode and process.poll() is None:
                    process.kill()
            else:
                os.killpg(process.pid, signal.SIGKILL)
            code = process.wait(timeout=30)
    return {"command": command, "pid": process.pid, "deadline_seconds": deadline,
            "seconds": time.monotonic() - started, "exit_code": code, "timed_out": timed_out}


def main() -> int:
    from validation_snapshot import snapshot

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase", choices=("functional", "timing"), required=True)
    parser.add_argument("--out", type=Path, required=True, help="new output directory; existing paths refused")
    parser.add_argument("--workers", type=int, default=10)
    parser.add_argument("--deadline", type=float, default=1800, help="whole-command limit, not a test threshold")
    args = parser.parse_args()
    if args.deadline <= 0 or args.workers < 1:
        parser.error("deadline and workers must be positive")
    directory = args.out.resolve()
    directory.mkdir(parents=True, exist_ok=False)
    before = snapshot()
    (directory / "source-before.json").write_text(json.dumps(before, indent=2) + "\n", "utf-8")
    command = [sys.executable, "-X", "utf8", "-m", "pytest", "tests", "-q", "-p", "no:cacheprovider",
               "--capture=sys", f"--og-validation-phase={args.phase}", "-n",
               str(args.workers if args.phase == "functional" else 0), "--max-worker-restart=0",
               "--durations=20", f"--og-evidence-dir={directory / 'workers'}", "--og-case-timeout=180"]
    if args.phase == "functional":
        command += ["--dist", "loadgroup"]
    child_environment = dict(os.environ, PYTHONPATH=str(ROOT))
    print(json.dumps({"phase": args.phase, "directory": str(directory), "command": command,
                      "pytest_environment": {"PYTHONPATH": child_environment["PYTHONPATH"]}}), flush=True)
    result = execute(command, directory / "pytest.log", args.deadline, env=child_environment)
    result["pytest_environment"] = {"PYTHONPATH": child_environment["PYTHONPATH"]}
    after = snapshot()
    changed = [name for name in sorted(before["files"].keys() | after["files"].keys())
               if before["files"].get(name) != after["files"].get(name)]
    result.update({"changed_files": changed, "dependencies_changed": before["dependencies"] != after["dependencies"]})
    for name, value in (("source-after.json", after), ("result.json", result)):
        (directory / name).write_text(json.dumps(value, indent=2) + "\n", "utf-8")
    print(json.dumps(result), flush=True)
    return (124 if result["timed_out"] else result["exit_code"] or
            (3 if changed or result["dependencies_changed"] else 0))


if __name__ == "__main__":
    raise SystemExit(main())
