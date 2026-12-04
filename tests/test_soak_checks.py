"""Soak-2 PASS criteria (tests/soak/checks2.py) regression-tested offline against a recorded run.

``tests/fixtures/soak2/appdata/OmniGrab`` is a trimmed copy of the soak-2 appdata of 2026-11-01/02
(%LOCALAPPDATA%\\Temp\\og\\soak2, 90 min unattended run of v0.7.1): every bilibili attempt, the first task of each
subscription batch, the four tasks killed by the simulated crash (ids below) and two DASH logs; task records are
reduced to the fields the checks read, task logs to their first line plus the lines the checks grep for, no media.
Task logs are stored as ``*.log.txt`` (``*.log`` is git-ignored) and renamed while the fixture is copied.

The recorded run is the reference: each phase check must give the verdict the soak itself logged in events.log
(backoff / archive / dash / crash-final / quit-verify PASS).  Then the data is mutated the way each soak-1 / soak-2
finding would show up again and the check must turn FAIL (exit code 1) or "cannot tell" (2).  checks2.py itself
belongs to the soak harness; this module only imports it.
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

from tests.soak import checks2 as C

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "soak2"
CRASH_IDS = ["8a31d5977b", "7114c82738", "078b6a64f3", "113eb4d9c6"]   # soak2\crash_ids.txt
GUI_START = 1793553487.277                                              # soak2\gui_start.txt
INTERVAL = 600.0                                                        # OG_SUB_INTERVAL_SEC of the soak


@pytest.fixture
def soak(og_tmp) -> Path:
    """A writable copy of the recorded soak dir; returns ``<soak>/appdata/OmniGrab``."""
    root = og_tmp / "soak2"
    shutil.copytree(FIXTURE, root)
    for p in list(root.rglob("*.log.txt")):
        p.rename(p.with_name(p.name[:-4]))
    return root / "appdata" / "OmniGrab"


def verdicts(capsys) -> list[tuple[str, str, str]]:
    out = capsys.readouterr().out
    rows = []
    for ln in out.splitlines():
        head, _, msg = ln.partition(" - ")
        check, _, verdict = head.partition(": ")
        rows.append((check.strip(), verdict.strip(), msg))
    return rows


def only(rows, verdict: str) -> list[str]:
    return [m for _, v, m in rows if v == verdict]


def tasks(app: Path) -> list[dict]:
    return json.loads((app / "tasks.json").read_text("utf-8"))


def write_tasks(app: Path, items: list[dict]) -> None:
    (app / "tasks.json").write_text(json.dumps(items, ensure_ascii=False), "utf-8")


def archive(app: Path) -> list[dict]:
    return [json.loads(ln) for ln in (app / "tasks_archive.jsonl").read_text("utf-8").splitlines() if ln.strip()]


def write_archive(app: Path, items: list[dict], extra: str = "") -> None:
    (app / "tasks_archive.jsonl").write_text("".join(json.dumps(a, ensure_ascii=False) + "\n" for a in items) + extra,
                                             "utf-8")


# ====================================================================== the recorded run is a PASS
def test_recorded_run_verdicts(soak, capsys):
    assert C.check_backoff(soak, INTERVAL) == 0
    rows = verdicts(capsys)
    assert only(rows, "PASS") == [("4 bilibili attempts, 14 batches skipped it, 0 暂缓重试 notices in app.log, "
                                   "no start inside a backoff window")]
    assert not only(rows, "FAIL")
    batches = [m for m in only(rows, "INFO") if m.startswith("batch ")]
    assert len(batches) == 18 and sum("bilibili ran" in b for b in batches) == 4

    assert C.check_archive(soak, 20) == 0
    rows = verdicts(capsys)
    assert len(only(rows, "PASS")) == 4 and not only(rows, "FAIL")

    assert C.check_dash(soak) == 0
    assert only(verdicts(capsys), "PASS") == ["4 DASH merges, 0 downgrades"]

    assert C.check_quit_verify(soak) == 0
    assert C.check_crash_final(soak, CRASH_IDS) == 0
    rows = verdicts(capsys)
    assert not only(rows, "FAIL")
    assert len([r for r in rows if r[0] == "crash-final" and r[1] == "PASS"]) == 4
    assert len([r for r in rows if r[0] == "crash-watch" and r[1] == "PASS"]) == 4, "every id has the 中断 line"

    assert C.check_health(soak, GUI_START) == 0
    rows = verdicts(capsys)
    assert sum(1 for m in only(rows, "INFO") if "正常" in m) == 7


def test_cli_entry_point(soak, capsys, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["checks2.py", "--soak", str(soak.parent.parent), "archive", "--keep", "20"])
    assert C.main() == 0
    monkeypatch.setattr(sys, "argv", ["checks2.py", "--soak", str(soak.parent.parent), "crash-final",
                                      "--ids", ",".join(CRASH_IDS)])
    assert C.main() == 0
    monkeypatch.setattr(sys, "argv", ["checks2.py", "--soak", str(soak.parent.parent), "ids"])
    assert C.main() == 0
    ids_out = capsys.readouterr().out.splitlines()[-4:]
    assert [ln.split()[0] for ln in ids_out] == [t["spec"]["id"] for t in tasks(soak)]


# ====================================================================== backoff
def test_backoff_seconds_rule():
    assert C.backoff_seconds({"fail_streak": 1, "last_ok": False}) == 0.0, "streak 1: no backoff yet"
    assert C.backoff_seconds({"fail_streak": 2, "last_ok": False}) == 2400.0
    assert C.backoff_seconds({"fail_streak": 4, "last_ok": False}) == 9600.0
    assert C.backoff_seconds({"fail_streak": 9, "last_ok": False}) == 6 * 3600.0, "capped at 6 h"
    assert C.backoff_seconds({"fail_streak": 5, "last_ok": True}) == 0.0


def test_backoff_fails_on_a_start_inside_the_window(soak, capsys):
    bili = sorted((t for t in archive(soak) + tasks(soak) if t["spec"]["platform"] == "bilibili"
                   and t["status"] in ("failed", "need_login")), key=lambda t: t["started"])
    second_fail = bili[1]["started"]
    extra = {"spec": {"platform": "bilibili", "id": "ffff000001"}, "status": "done", "ok": 0, "skip": 0,
             "message": "", "started": second_fail + 600, "retries": 0, "interrupted": False}
    write_tasks(soak, tasks(soak) + [extra])
    assert C.check_backoff(soak, INTERVAL) == 1
    fails = only(verdicts(capsys), "FAIL")
    assert fails and "inside the 40 min window" in fails[0]


def test_backoff_cannot_tell_below_streak_two(soak, capsys):
    subs = json.loads((soak / "subscriptions.json").read_text("utf-8"))
    for s in subs:
        if s["platform"] == "bilibili":
            s["fail_streak"] = 1
    (soak / "subscriptions.json").write_text(json.dumps(subs), "utf-8")
    assert C.check_backoff(soak, INTERVAL) == 2
    (soak / "subscriptions.json").write_text(json.dumps([s for s in subs if s["platform"] != "bilibili"]), "utf-8")
    assert C.check_backoff(soak, INTERVAL) == 1, "a missing bilibili subscription is a broken scenario: FAIL, rc 1"
    assert "no bilibili subscription" in only(verdicts(capsys), "FAIL")[-1]


# ====================================================================== archive
def test_archive_fails_on_every_inconsistency(soak, capsys):
    base_t, base_a = tasks(soak), archive(soak)
    assert C.check_archive(soak, 3) == 1, "4 finished tasks in tasks.json > archive_keep=3"
    capsys.readouterr()
    # an id in both files + archived twice
    write_archive(soak, base_a + [dict(base_t[0]), dict(base_a[0])])
    assert C.check_archive(soak, 20) == 1
    fails = only(verdicts(capsys), "FAIL")
    assert any("in BOTH files" in f for f in fails) and any("archived more than once" in f for f in fails)
    # an unfinished task archived + an unparsable line
    write_archive(soak, base_a + [dict(base_a[0], spec={"platform": "x", "id": "eeee000001"}, status="running")],
                  extra="{not json\n")
    assert C.check_archive(soak, 20) == 1
    fails = only(verdicts(capsys), "FAIL")
    assert any("unfinished task(s) archived" in f for f in fails) and any("unparsable" in f for f in fails)
    # a task with a log file that is in neither file (lost)
    write_archive(soak, base_a)
    (soak / "logs" / "2026-11-02" / "010101_x_NASA_dddd000001.log").write_text("x\n", "utf-8")
    assert C.check_archive(soak, 20) == 1
    assert any("in neither file" in f for f in only(verdicts(capsys), "FAIL"))
    # an empty archive
    (soak / "tasks_archive.jsonl").unlink()
    (soak / "logs" / "2026-11-02" / "010101_x_NASA_dddd000001.log").unlink()
    assert C.check_archive(soak, 20) == 1


# ====================================================================== dash / quit / crash / health
def test_dash_downgrade_fails_and_no_merge_cannot_tell(soak, capsys):
    log = next(soak.glob("logs/*/*_instagram_*.log"))
    log.write_text(log.read_text("utf-8") + f"00:00:01 [warn] {C.DASH_FAIL}，改下载普通画质\n", "utf-8")
    assert C.check_dash(soak) == 1
    assert "silent downgrade" in only(verdicts(capsys), "FAIL")[0]
    for p in soak.glob("logs/*/*.log"):
        p.write_text("\n".join(ln for ln in p.read_text("utf-8").splitlines()
                               if C.DASH_OK not in ln and C.DASH_FAIL not in ln) + "\n", "utf-8")
    assert C.check_dash(soak) == 2


def test_quit_verify_fails_on_a_running_entry(soak, capsys):
    t = tasks(soak)
    t[0]["status"] = "running"
    write_tasks(soak, t)
    assert C.check_quit_verify(soak) == 1
    assert "RUNNING entry" in only(verdicts(capsys), "FAIL")[0]


def test_crash_final_verdicts(soak, capsys):
    a = archive(soak)
    by_id = {x["spec"]["id"]: x for x in a}
    assert set(CRASH_IDS) <= set(by_id), "the crash victims finished and were archived by the end of the soak"
    by_id[CRASH_IDS[0]]["status"] = "running"
    write_archive(soak, a)
    assert C.check_crash_final(soak, CRASH_IDS) == 2, "still running: cannot tell yet"
    by_id[CRASH_IDS[0]].update(status="done", interrupted=True)
    write_archive(soak, a)
    assert C.check_crash_final(soak, CRASH_IDS) == 1, "a finished task must have interrupted=false"
    write_archive(soak, [x for x in a if x["spec"]["id"] != CRASH_IDS[1]])
    assert C.check_crash_final(soak, CRASH_IDS) == 1
    assert any("not in tasks.json nor the archive" in m for m in only(verdicts(capsys), "FAIL"))


def test_crash_interrupted_log_line_required(soak, capsys):
    for p in soak.glob(f"logs/*/*_{CRASH_IDS[2]}.log"):
        p.write_text(p.read_text("utf-8").replace(C.INTERRUPTED_LOG, "x"), "utf-8")
    assert C.check_interrupted_logs(soak, CRASH_IDS) == 2
    assert any(CRASH_IDS[2] in m and "none has" in m for m in only(verdicts(capsys), "INFO"))


def test_crash_watch_first_state_after_restart(soak, capsys):
    # tasks.json as the restarted instance first wrote it (00:23 in the soak): the killed tasks re-queued
    a = archive(soak)
    victims = [dict(x, status="running", ok=0, interrupted=True) for x in a if x["spec"]["id"] in CRASH_IDS]
    for v in victims:
        v.pop("archived_at", None)
    write_archive(soak, [x for x in a if x["spec"]["id"] not in CRASH_IDS])
    write_tasks(soak, tasks(soak) + victims)
    assert C.check_crash_watch(soak, since=0.0, ids=CRASH_IDS, seconds=0.3) == 0
    rows = verdicts(capsys)
    assert len([m for m in only(rows, "PASS") if "first state after restart" in m]) == 4
    assert len([m for m in only(rows, "INFO") if "still running" in m]) == 4, "not final yet: INFO, not FAIL"
    # a victim that comes back FAILED / not interrupted (soak-2 first crash: TikTok aab7ece761) is a FAIL
    victims[0].update(status="failed", interrupted=False)
    write_tasks(soak, tasks(soak)[:-4] + victims)
    assert C.check_crash_watch(soak, since=0.0, ids=CRASH_IDS, seconds=0.3) == 1
    # a victim missing from tasks.json after the restart
    write_tasks(soak, tasks(soak)[:-4] + victims[1:])
    assert C.check_crash_watch(soak, since=0.0, ids=CRASH_IDS, seconds=0.3) == 1
    assert any("never seen in tasks.json" in m for m in only(verdicts(capsys), "FAIL"))


def test_health_without_runs_cannot_tell(soak):
    (soak / "health.json").write_text(json.dumps({"runs": [], "notified": {}}), "utf-8")
    assert C.check_health(soak, GUI_START) == 2


def test_health_pass_criterion(soak, capsys):
    """check_health FAILs on a platform without result and without a 'skipped' entry, on a second run less than
    0.9 x 24 h after the first (re-run after a restart), and PASSes when the gap is recorded as skipped."""
    data = json.loads((soak / "health.json").read_text("utf-8"))
    run = data["runs"][-1]
    run["results"].pop("weibo")
    (soak / "health.json").write_text(json.dumps(data), "utf-8")
    assert C.check_health(soak, GUI_START) == 1
    assert any("weibo" in m for m in only(verdicts(capsys), "FAIL"))
    run["skipped"] = ["weibo"]
    (soak / "health.json").write_text(json.dumps(data), "utf-8")
    assert C.check_health(soak, GUI_START) == 0
    assert only(verdicts(capsys), "PASS")
    data["runs"].append(dict(run, at=float(run["at"]) + 3600))
    (soak / "health.json").write_text(json.dumps(data), "utf-8")
    assert C.check_health(soak, GUI_START) == 1
    assert any("after the previous one" in m for m in only(verdicts(capsys), "FAIL"))


# ====================================================================== v0.9: verdict line == exit code
def last_verdict(capsys) -> tuple[str, str, str]:
    rows = verdicts(capsys)
    return rows[-1] if rows else ("", "", "")


@pytest.mark.parametrize("prepare, check, code", [
    (None, "backoff", 0),
    ("streak1", "backoff", 2),
    ("no_bili", "backoff", 1),
    (None, "health", 0),
    ("health_gap", "health", 1),
    ("no_runs", "health", 2),
])
def test_last_line_is_the_verdict_and_matches_the_exit_code(soak, capsys, prepare, check, code):
    if prepare in ("streak1", "no_bili"):
        subs = json.loads((soak / "subscriptions.json").read_text("utf-8"))
        if prepare == "streak1":
            for s in subs:
                if s["platform"] == "bilibili":
                    s["fail_streak"] = 1
        else:
            subs = [s for s in subs if s["platform"] != "bilibili"]
        (soak / "subscriptions.json").write_text(json.dumps(subs), "utf-8")
    if prepare in ("health_gap", "no_runs"):
        data = json.loads((soak / "health.json").read_text("utf-8"))
        if prepare == "health_gap":
            data["runs"][-1]["results"].pop("weibo")
        else:
            data["runs"] = []
        (soak / "health.json").write_text(json.dumps(data), "utf-8")
    rc = C.check_backoff(soak, INTERVAL) if check == "backoff" else C.check_health(soak, GUI_START)
    assert rc == code
    name, word, msg = last_verdict(capsys)
    assert name == check and word == C.VERDICT_WORD[code]
    if code == 2:
        assert msg.startswith("cannot tell")


def test_backoff_without_a_batch_inside_a_window_cannot_tell(soak, capsys):
    """fail_streak >= 2 but the run ended before any batch fell into a backoff window: nothing was tested, so no
    PASS (the old check printed "PASS - … 0 batches skipped it" here)."""
    bili = sorted((t for t in archive(soak) + tasks(soak) if t["spec"]["platform"] == "bilibili"
                   and t["status"] in ("failed", "need_login")), key=lambda t: t["started"])
    cut = bili[1]["started"] + 60
    write_archive(soak, [a for a in archive(soak) if float(a.get("started") or 0) <= cut])
    write_tasks(soak, [t for t in tasks(soak) if float(t.get("started") or 0) <= cut])
    assert C.check_backoff(soak, INTERVAL) == 2
    name, word, msg = last_verdict(capsys)
    assert (name, word) == ("backoff", "INFO") and "no batch started inside a backoff window" in msg


def _health(app: Path, runs: list[float]) -> None:
    res = {p: {"ok": True, "elapsed": 2.0, "kind": "", "msg": ""} for p in C.PROBE_PLATFORMS}
    (app / "health.json").write_text(json.dumps({"runs": [{"at": at, "results": res} for at in runs],
                                                 "notified": {}}), "utf-8")


def test_health_fails_when_a_run_comes_too_long_after_it_was_due(soak, capsys):
    due = GUI_START + C.START_DELAY
    _health(soak, [due + 100])
    assert C.check_health(soak, GUI_START) == 0
    assert "1.7 min after due" in last_verdict(capsys)[2]
    _health(soak, [due + C.MAX_PROBE_WALL + 30])                    # soak 1 F8: 13 min waiting for busy platforms
    assert C.check_health(soak, GUI_START) == 1
    name, word, msg = last_verdict(capsys)
    assert word == "FAIL" and "after it became due" in msg
    # the next day's run is due 24 h after the previous one, not at GUI start
    _health(soak, [due + 60, due + 60 + C.HEALTH_INTERVAL + 90])
    assert C.check_health(soak, GUI_START) == 0
    _health(soak, [due + 60, due + 60 + C.HEALTH_INTERVAL + C.MAX_PROBE_WALL + 90])
    assert C.check_health(soak, GUI_START) == 1
    # runs written by an earlier instance (before GUI start) are not timed against this start
    _health(soak, [GUI_START - 7200])
    assert C.check_health(soak, GUI_START) == 0
    assert C.MAX_PROBE_WALL == 480.0


# ====================================================================== dyservice: 600 s (v0.7.x) / 180 s (v0.8+)
DY_V07 = ["13:44:17 抖音签名服务已启动 127.0.0.1:49364 (pid 31584, 空闲 600s 后退出)",
          "13:54:30 抖音签名服务退出 (idle, 共处理 2 个请求)"]
DY_V08 = ["13:16:06 抖音签名服务已启动 127.0.0.1:62136 (pid 47880, 空闲 180s 后退出)",
          "13:17:00 空闲 45s，已释放隐藏页面以节省内存（close），下次请求时重新加载",
          "13:19:15 抖音签名服务退出 (idle, 共处理 2 个请求)"]


def _dylog(app: Path, lines: list[str]) -> None:
    (app / "logs").mkdir(parents=True, exist_ok=True)
    (app / "logs" / "dy_service.log").write_text("\n".join(lines) + "\n", "utf-8")


def test_expected_idle_by_version():
    assert C.expected_dy_idle("0.7.1") == 600.0 and C.expected_dy_idle("0.7.0") == 600.0
    assert C.expected_dy_idle("0.8.0") == 180.0 and C.expected_dy_idle("0.9.0") == 180.0
    assert C.expected_dy_idle("1.0") == 180.0 and C.expected_dy_idle("0.10.2") == 180.0
    assert C.expected_dy_idle("") is None and C.expected_dy_idle("dev") is None


@pytest.mark.parametrize("lines, version, idle, code, needle", [
    (DY_V07, "0.7.1", 0, 0, "1 idle exit(s) after 600 s"),
    (DY_V07, "0.8.0", 0, 1, "configured to exit after 600 s idle, expected 180 s"),
    (DY_V08, "0.8.0", 0, 0, "1 idle exit(s) after 180 s"),
    (DY_V08, "0.7.1", 0, 1, "configured to exit after 180 s idle, expected 600 s"),
    (DY_V08, "0.7.1", 180, 0, "after 180 s"),                                   # OG_DY_IDLE override
    (DY_V08[:2] + ["13:26:00 抖音签名服务退出 (idle, 共处理 2 个请求)"], "0.8.0", 0, 1, "after the last request"),
    (DY_V08[:1] + ["13:17:30 抖音签名服务退出 (idle, 共处理 0 个请求)"], "0.8.0", 0, 1, "before its idle time"),
    (DY_V08[:2], "0.8.0", 0, 2, "none ended with an idle exit"),
    (DY_V08[:2] + ["13:18:00 抖音签名服务退出 (stopped, 共处理 2 个请求)"], "0.8.0", 0, 2, "none ended"),
    ([], "0.8.0", 0, 2, "no signing-service start"),
    (DY_V08, "", 0, 2, "version under test unknown"),
])
def test_dyservice_idle_exit(soak, capsys, lines, version, idle, code, needle):
    _dylog(soak, lines)
    assert C.check_dyservice(soak, version, idle) == code
    name, word, msg = last_verdict(capsys)
    assert name == "dyservice" and word == C.VERDICT_WORD[code] and needle in msg


def test_dyservice_cli_reads_the_version_of_the_soak(soak, capsys, monkeypatch):
    root = soak.parent.parent
    _dylog(soak, DY_V08)
    (root / "logs").mkdir(exist_ok=True)
    (root / "logs" / "selfcheck.out").write_text(json.dumps({"version": "0.8.0", "variant": "full"}), "utf-8")
    monkeypatch.setattr(sys, "argv", ["checks2.py", "--soak", str(root), "dyservice"])
    assert C.main() == 0
    (root / "logs" / "selfcheck.out").unlink()
    (root / "src" / "cozone").mkdir(parents=True)
    (root / "src" / "cozone" / "__init__.py").write_text('__version__ = "0.7.1"\n', "utf-8")
    assert C.soak_version(root) == "0.7.1"
    assert C.main() == 1, "a v0.7 snapshot must not accept the v0.8 180 s rule"
