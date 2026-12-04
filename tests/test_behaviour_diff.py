"""The behaviour-diff gate, tests/tools/behaviour_diff.py (v0.13 C0): the same random cases on an older tree and on the
working tree, compared on what the user can observe (the module's docstring has the details and the blind spots).

* always: the working tree against itself - a few cases of every driver (disk profiles, marker model, finish probe) -
  gives 0 differences (fixed seeds, fake clocks, PYTHONHASHSEED=0);
* always: planted mutants are reported - a flipped comparison in a disk-gate function of scheduler.py (the disk
  model) and one in engines/common.py's round rules (the marker model) - with a shrunk example; a reworded scheduler
  log line differs in the finish probe and passes once a category that allows it is enabled;
* only with ``OG_DIFF_REF`` (e.g. 64574b0, the reference of the v0.14 round): the working tree against that commit,
  every driver, ``OG_DIFF_CASES`` cases (default 300; the finish probe runs all its combinations), no difference
  outside the categories enabled in ``OG_DIFF_ALLOW``.
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parent / "tools" / "behaviour_diff.py"


def _load():
    spec = importlib.util.spec_from_file_location("behaviour_diff", TOOL)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["behaviour_diff"] = mod
    spec.loader.exec_module(mod)
    return mod


BD = _load()


def _parts(rep) -> dict:
    return {p.name: p for p in rep.parts}


def test_the_working_tree_against_itself_gives_no_difference(og_tmp):
    rep = BD.run_gate(old=BD.ROOT, new=BD.ROOT, cases=25, jobs=1, finish_cases=600, allow=(), log=None,
                      scratch=og_tmp / "run")
    names = _parts(rep)
    assert set(names) == {"disk/mix", "disk/many", "disk/fill", "disk/mix2", "marker", "finish"}, rep.text()
    assert all(p.cases > 0 and p.same == p.cases for p in rep.parts), rep.text()
    assert rep.ok and rep.compared == 4 * 25 + 25 + 600, rep.text()


def test_planted_mutants_are_reported_with_a_shrunk_example(og_tmp):
    """A comparison flipped in ``Scheduler._disk_need`` (the wait ends at 保留空间 instead of 保留空间 + 1 GB) and one
    in ``common._next_rounds`` (a listing rests after three rounds instead of two): the models' own invariants miss
    both in these cases; the gate reports each within its case budget, grouped, with a shrunk example."""
    disk = BD.make_mutant(og_tmp / "m_disk", "cozone/core/scheduler_gates.py", "_disk_need", "<",
                          match="reserve < int(h.get(")
    rounds = BD.make_mutant(og_tmp / "m_rounds", "cozone/engines/common.py", "_next_rounds", ">=",
                            match="stuck >= STUCK_ROUNDS")
    rep = BD.run_gate(old=BD.ROOT, new=og_tmp / "m_disk", drivers=("disk",), profiles=("mix",), cases=30, jobs=1,
                      allow=(), shrink_secs=3.0, max_groups=1, log=None, scratch=og_tmp / "r1")
    assert rep.undeclared > 0, f"{disk}\n{rep.text()}"
    text = rep.text()
    assert "shrunk to" in text and "first divergence at step" in text, text
    rep = BD.run_gate(old=BD.ROOT, new=og_tmp / "m_rounds", drivers=("marker",), cases=30, jobs=1, allow=(),
                      examples=0, log=None, scratch=og_tmp / "r2")
    assert rep.undeclared > 0, f"{rounds}\n{rep.text()}"
    assert any(k.endswith("runs.events") or "marker" in k for k in _parts(rep)["marker"].groups), rep.text()


def test_a_declared_category_allows_its_difference_and_nothing_else(og_tmp):
    """The finish probe sees a reworded log line of ``_rate_limit_wait``; the example category (only log lines
    differ) accepts exactly that, a mutant that changes more stays undeclared."""
    BD.make_text_mutant(og_tmp / "m_text", "cozone/core/scheduler_runner.py", "平台限流：下载进程等待",
                        "平台限流：下载进程等候")
    rep = BD.run_gate(old=BD.ROOT, new=og_tmp / "m_text", drivers=("finish",), finish_cases=300, jobs=1, allow=(),
                      examples=0, log=None, scratch=og_tmp / "r1")
    fin = _parts(rep)["finish"]
    assert fin.undeclared > 0 and all(k.endswith("/logs") for k in fin.groups), rep.text()
    rep = BD.run_gate(old=BD.ROOT, new=og_tmp / "m_text", drivers=("finish",), finish_cases=300, jobs=1,
                      allow=("example-log-wording",), examples=0, log=None, scratch=og_tmp / "r2")
    fin = _parts(rep)["finish"]
    assert rep.ok and fin.allowed.get("example-log-wording", 0) == fin.cases - fin.same > 0, rep.text()


def test_categories_and_helpers():
    assert BD.parse_allow("example-log-wording, ") == ("example-log-wording",)
    with pytest.raises(BD.GateError):
        BD.parse_allow("no-such-category")
    cat = BD.CATEGORIES["example-log-wording"]
    rec = {"status": "done", "logs": [["warn", "a"]], "message": "m"}
    assert cat.driver == "finish" and cat.doc
    assert cat.test({"case": {}, "rec": rec}, {"case": {}, "rec": dict(rec, logs=[["warn", "b"]])})
    assert not cat.test({"case": {}, "rec": rec}, {"case": {}, "rec": dict(rec, logs=[], message="x")})
    assert BD.changed_fields({"a": 1, "b": 2}, {"a": 1, "b": 3, "c": 0}) == ["b", "c"]
    old = {"steps": [{"a": 1, "calls": [], "tasks": [1]}, {"a": 2, "calls": [], "tasks": [2]}], "violation": ""}
    new = {"steps": [{"a": 1, "calls": [], "tasks": [1]}, {"a": 2, "calls": [], "tasks": [3]}], "violation": ""}
    assert BD.first_divergence(old, new)[0::3] == (1, "tasks")
    assert BD.where({"x": [1, 2, {"y": "a" * 400}]}, {"x": [1, 2, {"y": "b" * 400}]})[0] == "x[2].y"
    combos = BD.finish_combos()
    assert len(combos) == len({tuple(sorted(c.items())) for c in combos}) == 17820
    # the user's kills come last (the other ids stay), without an error event
    assert {c["end"] for c in combos[:17496]} == set(BD.FIN_ENDS)
    assert {c["end"] for c in combos[17496:]} == set(BD.FIN_KILLS) and {c["kind"] for c in combos[17496:]} == {None}
    assert BD.finish_selection(0) == list(range(len(combos))) and len(BD.finish_selection(600)) == 600


@pytest.mark.skipif(not os.environ.get("OG_DIFF_REF"),
                    reason="set OG_DIFF_REF=<commit> (e.g. 64574b0) to compare the working tree with it")
def test_the_working_tree_against_the_reference(capsys):
    """Every driver against ``OG_DIFF_REF``: ``OG_DIFF_CASES`` cases (default 300), all finish combinations, only the
    categories in ``OG_DIFF_ALLOW`` may differ.  ``OG_DIFF_JOBS`` children per tree (default: a third of the CPUs;
    2 inside a parallel run, beside the other workers)."""
    jobs = None if os.environ.get("OG_DIFF_JOBS") or not os.environ.get("PYTEST_XDIST_WORKER") else 2
    rep = BD.run_gate(old=os.environ["OG_DIFF_REF"], new=BD.ROOT, jobs=jobs, log=None)
    with capsys.disabled():
        print("\n" + rep.text())
    assert rep.ok, rep.text()
