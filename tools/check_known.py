"""Fail on any test failure that tests/KNOWN_FAILURES.json does not explain, and on entries that pass again.

python tools/check_known.py RESULT.json [RESULT2.json ...]   (results of tools/run_modules.py)
"""
import json
from pathlib import Path
import sys

known = json.loads((Path(__file__).resolve().parents[1] / "tests/KNOWN_FAILURES.json").read_text("utf-8"))
failed = set()
code = 0
for name in sys.argv[1:]:
    rows = json.loads(Path(name).read_text("utf-8"))["files"]
    bad = {x for r in rows for x in r["bad"]}
    failed |= bad
    new = sorted(bad - set(known))
    print(f"{name}: passed {sum(r['passed'] for r in rows)} failed {len(bad)} unexplained {len(new)} files {len(rows)}")
    for x in new:
        print("  NEW", x.encode("ascii", "backslashreplace").decode())
        code = 1
for x in sorted(set(known) - failed):
    print("  FIXED, remove from KNOWN_FAILURES.json:", x)
    code = 1
raise SystemExit(code)
