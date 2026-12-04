"""core/diagnostics.py log scrubbing: share tokens never leave the machine in a diagnostics bundle (v0.9)."""
from __future__ import annotations

import json
import time
import zipfile
from pathlib import Path

from cozone.core import diagnostics as D
from cozone.core.diagnostics import _Scrubber


def test_share_tokens_are_hidden_anywhere_in_log_text():
    scrub = _Scrubber([])
    line = ("12:00:01 [info] → https://www.xiaohongshu.com/discovery/item/6ae7?app_platform=ios&appuid=5f00abc"
            "&shareRedId=ODk7&xsec_token=CBWQvVe-dyAm=&xsec_source=app_share&apptime=1793500000&share_id=9a8b")
    out = scrub(line)
    for secret in ("5f00abc", "ODk7", "CBWQvVe", "1793500000", "9a8b"):
        assert secret not in out
    assert "xsec_token=<已隐去>" in out and "appuid=<已隐去>" in out
    assert "xsec_source=app_share" in out and "/discovery/item/6ae7" in out     # the rest stays readable


def test_link_line_still_drops_the_whole_query():
    scrub = _Scrubber([])
    assert scrub("链接: https://www.xiaohongshu.com/explore/6ae7?xsec_token=abc") == \
        "链接: https://www.xiaohongshu.com/explore/6ae7"


def test_the_dy_service_logs_are_in_the_bundle_scrubbed(fresh_appdata: Path):
    """v0.12: logs/dy_service.log and the runs before it (.1 / .2: a start no longer empties the log) go in the
    bundle, scrubbed like every log (the download root, the home dir, saved account nicknames)."""
    app = fresh_appdata
    logs = app / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (app / "cookies").mkdir(exist_ok=True)
    (app / "cookies" / "douyin.meta.json").write_text(json.dumps({"nickname": "我的抖音小号"}), "utf-8")
    home = str(Path.home())
    out_dir = "E:/下载/OmniGrab"
    (logs / "dy_service.log").write_text(f"10:00:00 抖音签名服务已启动 {home}/x 登录账号：我的抖音小号\n", "utf-8")
    (logs / "dy_service.log.1").write_text("23:59:00 内置浏览器的页面进程意外退出（CrashedTerminationStatus 15）\n"
                                           f"{out_dir}/douyin/a\n", "utf-8")
    (logs / "dy_service.log.2").write_text("older run\n", "utf-8")
    path = D.build_bundle(app / "diag", app_dir=app, settings_dict={"out_dir": out_dir})
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        assert {"logs/dy_service.log", "logs/dy_service.log.1", "logs/dy_service.log.2"} <= names
        newest = z.read("logs/dy_service.log").decode("utf-8")
        older = z.read("logs/dy_service.log.1").decode("utf-8")
        assert "抖音签名服务已启动" in newest and home not in newest and "我的抖音小号" not in newest
        assert "页面进程意外退出" in older and out_dir not in older and D.OUT_DIR_TOKEN in older
        assert "logs/dy_service.log.1" in z.read("MANIFEST.txt").decode("utf-8")


def test_the_reminder_state_is_in_the_bundle(fresh_appdata: Path, monkeypatch):
    """v0.12 (integration): notify_state.json (core.notify_policy: when the balloon of a notice key was last told)
    goes in like login_guard.json - known fields only, junk dropped, times readable, scrubbed like every text.
    A fixed home and user name: the check must not depend on this machine's own (another name, a longer home)."""
    app = fresh_appdata
    home = "C:\\Users\\og_tester"
    monkeypatch.setenv("USERPROFILE", home)
    monkeypatch.setenv("USERNAME", "og_tester")
    assert str(Path.home()) == home
    at = 1793500000.0
    (app / "notify_state.json").write_text(json.dumps({
        "login:douyin": {"day": "2026-11-03", "at": at, "sig": "", "n": 0},
        "expiry:douyin": {"day": "2026-11-03", "at": at, "sig": "soon:1793900000", "n": 0, "extra": "x"},
        "local:disk": {"day": "2026-11-03", "at": at, "sig": f"{home}\\x", "n": 0},
        "auto:quiet": {"day": "2026-11-03", "at": "junk", "n": "3"},
        "verify:xiaohongshu": {"day": "2026-11-03", "at": 1e300, "sig": "1793400000", "n": 0},
        "bad": 3, "list": [1, 2]}), "utf-8")
    (app / "subscriptions.json").write_text(json.dumps([
        {"url": "https://www.douyin.com/user/MS4wLjABAAAAsecret", "platform": "douyin", "ident": "MS4wLjABAAAAsecret",
         "name": "某作者", "paused": True, "interval_hours": 6, "notify": False, "local_at": at,
         "fail_streak": "junk"}]), "utf-8")
    path = D.build_bundle(app / "diag", app_dir=app, settings_dict={})
    with zipfile.ZipFile(path) as z:
        state = json.loads(z.read("notify_state.json"))
        assert set(state) == {"login:douyin", "expiry:douyin", "local:disk", "auto:quiet", "verify:xiaohongshu"}
        assert state["expiry:douyin"] == {"day": "2026-11-03", "at": D._fmt_ts(at), "sig": "soon:1793900000", "n": 0}
        assert state["auto:quiet"]["at"] == "" and state["auto:quiet"]["n"] == 3
        assert state["verify:xiaohongshu"]["at"] == "", "a time no clock can show is no error"
        sig = state["local:disk"]["sig"]
        assert home not in sig and Path.home().name not in sig and sig.endswith("\\x"), "scrubbed like every text"
        assert "notify_state.json" in z.read("MANIFEST.txt").decode("utf-8")
        item = json.loads(z.read("subscriptions_summary.json"))["items"][0]
        assert (item["paused"], item["interval_hours"], item["notify"], item["fail_streak"]) == (True, 6, False, 0)
        assert item["local_at"] == D._fmt_ts(at) and "MS4wLjABAAAAsecret" not in json.dumps(item)
    (app / "notify_state.json").unlink()
    with zipfile.ZipFile(D.build_bundle(app / "diag", app_dir=app, settings_dict={})) as z:
        assert "notify_state.json" not in z.namelist(), "no file, no entry (like login_guard.json)"


# ---------------------------------------------------------------- v0.13: a download dir outside the user folder
OUT = r"D:\下载\OmniGrab"
USER = "og_tester"
BS = "\\"


def _forms(path: str) -> list[str]:
    """Every way a text of the bundle may spell ``path``: as it is, with forward slashes, as JSON and a Python repr
    write it (doubled backslashes; a repr inside JSON: four), and as JSON with ensure_ascii (backslash-u escapes)."""
    alt = path.replace(BS, "/")
    return [path, alt, path.replace(BS, BS * 2), path.replace(BS, BS * 4), json.dumps(path)[1:-1],
            json.dumps(alt)[1:-1], json.dumps(json.dumps(path)[1:-1])[1:-1]]


def test_paths_in_json_and_reprs_are_scrubbed_too(monkeypatch):
    """(the planning scout's scrub_probe.py) A plain log line was scrubbed; the same download dir in a JSON string or
    a Python repr (doubled backslashes) was not."""
    monkeypatch.setenv("USERNAME", USER)
    scrub = D.make_scrubber({"out_dir": OUT}, nicknames=[])
    file_err = FileNotFoundError(2, "No such file or directory", OUT + r"\bilibili\x.mp4.part")
    texts = {
        "plain": "保存到 " + OUT + r"\bilibili\某UP主\a.mp4",
        "json": json.dumps({"message": "保存到 " + OUT + r"\bilibili\某UP主\a.mp4"}, ensure_ascii=False),
        "json-ascii": json.dumps({"message": "保存到 " + OUT + r"\bilibili\a.mp4"}),
        "repr": repr({"path": OUT + r"\bilibili\x.mp4"}),
        "exception": f"{type(file_err).__name__}: {file_err}",
        "slashes": json.dumps({"p": OUT.replace(BS, "/") + "/x"}, ensure_ascii=False),
        "home json": json.dumps({"p": rf"C:\Users\{USER}\Downloads\a.mp4"}),
    }
    assert BS * 2 in texts["exception"] and BS * 2 in texts["repr"], "what the old scrubber missed"
    for label, text in texts.items():
        out = scrub(text)
        leaked = [f for f in _forms(OUT) if f.lower() in out.lower()]
        assert not leaked and USER not in out, (label, out)
        if label.startswith("json") or label in ("slashes", "home json"):
            json.loads(out)                                  # still valid JSON
    assert scrub(texts["json"]) == json.dumps({"message": r"保存到 <下载目录>\bilibili\某UP主\a.mp4"},
                                               ensure_ascii=False)
    assert scrub(texts["repr"]) == repr({"path": r"<下载目录>\bilibili\x.mp4"})


def test_a_bundle_with_a_download_dir_on_another_drive(fresh_appdata: Path, monkeypatch):
    """A real build_bundle with 下载目录 on D: - every JSON file loads, the path is in no file in any spelling, and
    the user name stays hidden."""
    app = fresh_appdata
    home = rf"C:\Users\{USER}"
    monkeypatch.setenv("USERPROFILE", home)
    monkeypatch.setenv("USERNAME", USER)
    settings = {"out_dir": OUT, "proxy": "", "cookies": {}}
    (app / "settings.json").write_text(json.dumps(settings, ensure_ascii=False), "utf-8")
    part = OUT + r"\bilibili\x.mp4.part"
    err = f"FileNotFoundError: [Errno 2] No such file or directory: {part!r}"
    tasks = [{"spec": {"url": "https://space.bilibili.com/2", "platform": "bilibili", "kind": "profile",
                       "out_dir": OUT, "options": {}}, "status": "failed", "message": err,
              "folder": OUT + r"\bilibili\某UP", "ended": 1793500000.0, "ok": 0, "skip": 0, "fail": 1}]
    (app / "tasks.json").write_text(json.dumps(tasks), "utf-8")                 # (ensure_ascii: backslash-u)
    (app / "health.json").write_text(json.dumps({"bilibili": {"detail": "写入 " + OUT + r"\probe 失败",
                                                              "home": home + r"\AppData"}}, ensure_ascii=False),
                                     "utf-8")
    day = app / "logs" / "2026-11-05"
    day.mkdir(parents=True)
    (day / "120000_bilibili_2_t1.log").write_text(
        "目录: " + OUT + r"\bilibili\某UP" + "\n12:00:00 [error] " + err + "\n12:00:01 [debug] "
        + repr({"p": OUT + r"\x"}) + "\n12:00:02 [info] 配置 " + home + r"\AppData\Roaming\OmniGrab" + "\n", "utf-8")
    path = D.build_bundle(app / "diag", app_dir=app, settings_dict=settings,
                          now=time.mktime((2026, 11, 5, 12, 0, 0, 0, 0, -1)))
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        assert {"tasks_summary.json", "health.json", "settings.json",
                "logs/2026-11-05/120000_bilibili_2_t1.log"} <= set(names)
        for name in names:
            text = z.read(name).decode("utf-8")
            if name.endswith(".json"):
                json.loads(text)                                                # every JSON still loads
            leaked = [f for f in _forms(OUT) + _forms(home) if f.lower() in text.lower()]
            assert not leaked and USER not in text, (name, leaked, text[:300])
        log = z.read("logs/2026-11-05/120000_bilibili_2_t1.log").decode("utf-8")
        assert log.count(D.OUT_DIR_TOKEN) == 3 and D.HOME_TOKEN in log
        assert D.OUT_DIR_TOKEN in json.dumps(json.loads(z.read("tasks_summary.json")), ensure_ascii=False)
