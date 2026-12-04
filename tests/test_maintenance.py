"""Offline tests for 维护: core/diagnostics.py (诊断包), core/cleanup.py (清理) and gui/maintenance_dialog.py.

Everything is written under conftest's ``og_tmp`` / ``fresh_appdata`` temp dirs; the real %APPDATA% is never
touched.  The dialog tests run Qt in-process (tests/qt_helpers.py hard-exit pattern, like test_library_dialog).
"""
from __future__ import annotations

import json
import os
import time
import zipfile
from pathlib import Path

import pytest

from cozone.core import cleanup as C
from cozone.core import diagnostics as D
from cozone.core.settings import Settings

DAY = 86400


def _touch(p: Path, size: int = 10, age_days: float = 0.0, content: bytes | None = None) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(content if content is not None else b"x" * size)
    if age_days:
        t = time.time() - age_days * DAY
        os.utime(p, (t, t))
    return p


def _age_dir(d: Path, age_days: float) -> None:
    t = time.time() - age_days * DAY
    os.utime(d, (t, t))


# ====================================================================== redaction
class TestRedaction:
    def test_proxy_credentials_dropped(self):
        assert D.redact_proxy("http://user:pa%40ss@127.0.0.1:7890/") == "http://127.0.0.1:7890"
        assert D.redact_proxy("socks5h://me:secret@proxy.example.com:1080") == "socks5h://proxy.example.com:1080"
        assert D.redact_proxy("127.0.0.1:7890") == "127.0.0.1:7890"
        assert D.redact_proxy("") == ""
        assert D.redact_proxy(None) is None

    def test_path_keeps_drive_and_last_folder(self):
        assert D.redact_path(r"C:\Users\someone\Downloads\OmniGrab") == "C:\\…\\OmniGrab"
        assert D.redact_path("D:/media/dl/") == "D:\\…\\dl"
        assert D.redact_path(r"\\nas\share\dl") == "…\\dl"
        assert D.redact_path("OmniGrab") == "OmniGrab"

    def test_settings_redacted_but_rest_kept(self):
        s = Settings(out_dir=r"C:\Users\someone\Downloads\OmniGrab", proxy="http://u:p@10.0.0.1:7890")
        s.cookies["instagram"] = {"mode": "file", "file": r"C:\Users\someone\Desktop\ig_cookies.txt", "browser": "firefox"}
        from dataclasses import asdict

        raw = asdict(s)
        red = D.redact_settings(raw)
        assert red["proxy"] == "http://10.0.0.1:7890"
        assert red["out_dir"] == "C:\\…\\OmniGrab"
        assert red["cookies"]["instagram"] == {"mode": "file", "file": "ig_cookies.txt", "browser": "firefox"}
        assert red["cookies"]["x"] == raw["cookies"]["x"]
        for k in ("max_tasks", "limits", "sleep", "theme", "window_start", "speed_limit_kb", "health_probe"):
            assert red[k] == raw[k]
        assert "someone" not in json.dumps(red, ensure_ascii=False)
        assert raw["proxy"].startswith("http://u:p@"), "input must not be mutated"

    def test_unknown_secret_like_keys_are_hidden(self):
        red = D.redact_settings({"api_token": "abc", "cookie_header": "sid=1", "login_dir": r"C:\a\b", "n": 3})
        assert red["api_token"] == "<已隐去>" and red["cookie_header"] == "<已隐去>"
        assert red["login_dir"] == "C:\\…\\b" and red["n"] == 3

    def test_truncate_url_cuts_after_id(self):
        assert D.truncate_url("https://www.instagram.com/p/ABC123/?igsh=xyz") == "https://www.instagram.com/p/ABC123"
        assert D.truncate_url("https://x.com/elonmusk/status/999?s=20&t=abc") == "https://x.com/elonmusk/status/999"
        assert D.truncate_url("https://unknown.example.com/a/b/c?secret=1") == "https://unknown.example.com/a/b"
        assert D.truncate_url("") == ""

    def test_env_dump_filters_and_shortens(self):
        txt = D.env_dump({"PATH": r"C:\Users\someone\bin", "USERPROFILE": r"C:\Users\someone",
                          "PYTHONPATH": r"C:\Users\someone\proj;D:\lib", "QT_QPA_PLATFORM": "offscreen",
                          "OG_X": "1", "HOME": "/home/someone", "OTHER": "y"})
        assert "PATH=" not in txt.replace("PYTHONPATH=", "") and "USERPROFILE" not in txt
        assert "OTHER" not in txt and "HOME=" not in txt
        assert "QT_QPA_PLATFORM=offscreen" in txt and "OG_X=1" in txt
        assert "PYTHONPATH=C:\\…\\proj;D:\\…\\lib" in txt
        assert "someone" not in txt


# ====================================================================== bundle
class _FakeLib:
    def stats(self):
        return {"items": 3, "files": 5, "size": 12345, "images": 4, "videos": 1, "platforms": {"instagram": 2, "x": 1}}

    def usage(self, group_by="platform", platform=None, limit=200):
        assert group_by == "platform"
        return [{"name": "instagram", "files": 4, "bytes": 10000, "posts": 2, "last": 1.7e9},
                {"name": "x", "files": 1, "bytes": 2345, "posts": 1, "last": 1.6e9}]


def _fake_appdata(app: Path, home_marker: str) -> None:
    (app / "settings.json").write_text(json.dumps({
        "out_dir": rf"C:\Users\{home_marker}\Downloads\OmniGrab", "proxy": "http://user:pw@127.0.0.1:7890",
        "max_tasks": 4, "cookies": {"instagram": {"mode": "file", "file": rf"C:\Users\{home_marker}\ig.txt", "browser": ""}},
    }, ensure_ascii=False), "utf-8")
    (app / "health.json").write_text(json.dumps({"runs": [{"at": 1.0, "results": {"x": {"ok": True}}}], "notified": {}}), "utf-8")
    (app / "subscriptions.json").write_text(json.dumps([
        {"url": "https://x.com/nasa", "platform": "x", "ident": "nasa", "name": "NASA", "fail_streak": 3,
         "last_ok": False, "last_error_kind": "rate_limited", "last_error": "429"},
        {"url": "https://www.instagram.com/nasa/", "platform": "instagram", "ident": "nasa", "name": ""},
    ]), "utf-8")
    logs = app / "logs"
    _touch(logs / "app.log", content=f"INFO start C:\\Users\\{home_marker}\\Downloads\\OmniGrab ok\n".encode())
    _touch(logs / "app.log.1", content=b"older\n")
    _touch(logs / "scheduler.log", content=b"2026 [loop]\nboom\n")
    today = time.strftime("%Y-%m-%d")
    _touch(logs / today / "120000_x_nasa_abc.log",
           content=f"链接: https://x.com/nasa\n目录: C:\\Users\\{home_marker}\\Downloads\\OmniGrab\\x\\nasa\n".encode())
    _touch(logs / today / "090000_x_nasa_def.log", content=b"second\n")
    old = time.strftime("%Y-%m-%d", time.localtime(time.time() - 10 * DAY))
    _touch(logs / old / "100000_x_old_ghi.log", content=b"too old\n")


def _tasks(n_done: int = 3) -> list[dict]:
    out = [{"spec": {"url": "https://x.com/nasa/status/1?s=20", "platform": "x", "kind": "single",
                     "out_dir": r"C:\Users\someone\dl", "cookies": {"file": r"C:\Users\someone\c.txt"},
                     "proxy": "http://u:p@h:1"},
            "status": "queued", "message": ""}]
    for i in range(n_done):
        out.append({"spec": {"url": f"https://www.instagram.com/p/ID{i}/?igsh=1", "platform": "instagram",
                             "kind": "single", "out_dir": r"C:\Users\someone\dl", "cookies": None, "proxy": None},
                    "status": "failed" if i % 2 else "done", "message": f"m{i}", "error_kind": "transient" if i % 2 else "",
                    "ended": 1.7e9 + i, "ok": i, "skip": 0, "fail": 0})
    return out


class TestBundle:
    def test_bundle_contents_and_redaction(self, fresh_appdata: Path):
        app = fresh_appdata
        marker = "zzsomeonezz"
        _fake_appdata(app, marker)
        path = D.build_bundle(lib=_FakeLib(), sched_summary=_tasks(), app_dir=app)
        assert path.exists() and path.parent == app / "diagnostics"
        assert path.name.startswith("COZONE-诊断-") and path.suffix == ".zip"
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
            today = time.strftime("%Y-%m-%d")
            for n in ("info.json", "settings.json", "health.json", "env.txt", "tasks_summary.json",
                      "subscriptions_summary.json", "library_stats.json", "logs/app.log", "logs/app.log.1",
                      "logs/scheduler.log", f"logs/{today}/120000_x_nasa_abc.log", "MANIFEST.txt"):
                assert n in names, n
            assert not any("_x_old_ghi" in n for n in names), "per-task logs older than 3 days are not included"
            everything = "\n".join(z.read(n).decode("utf-8") for n in names)
            assert marker not in everything, "user name leaked"
            assert "user:pw" not in everything and "pw@" not in everything
            assert "c.txt" not in everything and "someone" not in everything
            settings = json.loads(z.read("settings.json"))
            assert settings["proxy"] == "http://127.0.0.1:7890"
            assert settings["cookies"]["instagram"]["file"] == "ig.txt"
            assert settings["out_dir"] == "C:\\…\\OmniGrab"
            assert settings["max_tasks"] == 4
            ts = json.loads(z.read("tasks_summary.json"))
            assert ts["total"] == 4 and ts["by_status"] == {"queued": 1, "done": 2, "failed": 1}
            assert ts["by_platform"] == {"x": 1, "instagram": 3}
            assert len(ts["recent"]) == 3 and ts["recent"][0]["url"] == "https://www.instagram.com/p/ID2"
            assert ts["recent"][1]["error_kind"] == "transient"
            assert all("cookies" not in r and "out_dir" not in r for r in ts["recent"])
            subs = json.loads(z.read("subscriptions_summary.json"))
            assert subs["count"] == 2 and subs["failing"] == 1 and subs["by_platform"] == {"x": 1, "instagram": 1}
            assert subs["items"][0]["name"] == "NASA" and subs["items"][0]["fail_streak"] == 3
            assert all("url" not in it for it in subs["items"])
            lib = json.loads(z.read("library_stats.json"))
            assert lib["stats"]["files"] == 5 and lib["usage"][0]["name"] == "instagram"
            info = json.loads(z.read("info.json"))
            assert info["version"] and info["python"] and "webengine" in info and "extractors" in info
            task_log = z.read(f"logs/{today}/120000_x_nasa_abc.log").decode("utf-8")
            assert "目录: <下载目录>\\x\\nasa" in task_log

    def test_bundle_without_lib_or_tasks_uses_tasks_json(self, fresh_appdata: Path):
        app = fresh_appdata
        (app / "tasks.json").write_text(json.dumps(_tasks(1)), "utf-8")
        path = D.build_bundle(app_dir=app)
        with zipfile.ZipFile(path) as z:
            assert json.loads(z.read("library_stats.json")) == {"available": False}
            assert json.loads(z.read("tasks_summary.json"))["total"] == 2
            assert "health.json" not in z.namelist()

    def test_log_cap_newest_first(self, fresh_appdata: Path):
        app = fresh_appdata
        logs = app / "logs"
        today = time.strftime("%Y-%m-%d")
        yesterday = time.strftime("%Y-%m-%d", time.localtime(time.time() - DAY))
        _touch(logs / today / "230000_x_a_1.log", content=b"n" * 6000)
        _touch(logs / today / "010000_x_a_2.log", content=b"n" * 6000)
        _touch(logs / yesterday / "120000_x_a_3.log", content=b"o" * 6000)
        path = D.build_bundle(app_dir=app, log_cap=13000)
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            assert f"logs/{today}/230000_x_a_1.log" in names and f"logs/{today}/010000_x_a_2.log" in names
            assert f"logs/{yesterday}/120000_x_a_3.log" not in names
            assert "logs/README.txt" in names

    def test_two_bundles_in_the_same_second_get_distinct_names(self, fresh_appdata: Path):
        a = D.build_bundle(app_dir=fresh_appdata, now=1_800_000_000.0)
        b = D.build_bundle(app_dir=fresh_appdata, now=1_800_000_000.0)
        assert a != b and a.exists() and b.exists()


# ====================================================================== cleanup
def _fake_tree(base: Path, app: Path | None = None) -> tuple[Path, Path]:
    """A download root and an app dir with one item of every category plus files that must survive."""
    dl = base / "dl"
    ig = dl / "instagram" / "nasa"
    _touch(ig / "20240101_ABC_1.jpg", 1000, age_days=30)
    _touch(ig / "20240101_ABC_2.mp4", 5000, age_days=30)
    _touch(ig / "20240101_ABC.txt", 50, age_days=30)
    _touch(ig / ".og_incomplete", 1, age_days=30)
    _touch(ig / "20240102_OLD_1.mp4.part", 700, age_days=9)              # stale: listed
    _touch(ig / "20240102_OLD_1.mp4.part.json", 30, age_days=9)
    _touch(ig / "20240103_NEW_1.mp4.part", 800, age_days=1)              # fresh: kept
    _touch(ig / "20240104_PAIR_1.mp4.part", 100, age_days=20)            # fresh sidecar protects the pair
    _touch(ig / "20240104_PAIR_1.mp4.part.json", 10, age_days=1)
    bl = dl / "bilibili" / "someone"
    _touch(bl / "20240105_BV1_x.fv.m4v", 300, age_days=8)                # DASH temps: listed
    _touch(bl / "20240105_BV1_x.fa.m4a", 200, age_days=8)
    _touch(bl / "20240105_BV1_x.mp4", 2000, age_days=8)                  # media: never
    _touch(bl / ".og_done.txt", 5, age_days=40)

    app = app if app is not None else base / "appdata" / "OmniGrab"
    _touch(app / "thumbs" / "a.jpg", 400)
    _touch(app / "thumbs" / "b.jpg", 600)
    _touch(app / "probe_tmp" / "x" / "leftover.mp4", 123)
    logs = app / "logs"
    _touch(logs / "app.log", 10)
    _touch(logs / "app.log.1", 20)
    _touch(logs / "scheduler.log", 10)
    _touch(logs / "scheduler.log.2", 30)
    _touch(logs / "2020-01-01" / "t.log", 40)
    _age_dir(logs / "2020-01-01", 400)
    today = time.strftime("%Y-%m-%d")
    _touch(logs / today / "t.log", 40)
    ext = app / "extractors"
    ext.mkdir(parents=True)
    (ext / "current.json").write_text(json.dumps({
        "gallery_dl": {"version": "1.32.19", "dir": "gallery_dl-1.32.19", "status": "ok",
                       "previous": {"version": "1.32.18", "dir": "gallery_dl-1.32.18"}},
        "yt_dlp": {"version": "2026.11.1", "dir": "yt_dlp-2026.11.1", "status": "ok", "previous": None},
    }), "utf-8")
    for d in ("gallery_dl-1.32.19", "gallery_dl-1.32.18", "gallery_dl-1.32.17", "yt_dlp-2026.11.1", "yt_dlp-2026.10.1"):
        _touch(ext / d / d.split("-")[0] / "__init__.py", 50)
        _age_dir(ext / d, 2)
    _touch(ext / "yt_dlp-2026.10.1" / "yt_dlp" / "big.py", 950)
    _age_dir(ext / "yt_dlp-2026.10.1", 2)
    _touch(ext / "tmp" / "stale.whl", 77, age_days=3)
    _age_dir(ext / "tmp", 3)
    _touch(app / "diagnostics" / "OmniGrab-诊断-20200101-000000.zip", 500, age_days=45)
    _touch(app / "diagnostics" / "OmniGrab-诊断-recent.zip", 500, age_days=1)
    _touch(app / "settings.json.bad", 60)
    _touch(app / "settings.json", 60)
    _touch(app / "library.db", 60)
    return dl, app


def _paths(cat: C.CleanupCategory) -> set[str]:
    return {Path(i.path).name for i in cat.items}


class TestCleanupScan:
    def test_scan_lists_every_category(self, og_tmp: Path):
        dl, app = _fake_tree(og_tmp)
        plan = C.scan(dl, app)
        assert [c.key for c in plan.categories] == C.ORDER
        assert _paths(plan.get("thumbs")) == {"a.jpg", "b.jpg"} and plan.get("thumbs").bytes == 1000
        parts = plan.get("parts")
        assert _paths(parts) == {"20240102_OLD_1.mp4.part", "20240102_OLD_1.mp4.part.json",
                                 "20240105_BV1_x.fv.m4v", "20240105_BV1_x.fa.m4a"}
        assert parts.bytes == 700 + 30 + 300 + 200
        probe = plan.get("probe_tmp")
        assert len(probe.items) == 1 and probe.items[0].is_dir and probe.files == 1 and probe.bytes == 123
        assert _paths(plan.get("old_logs")) == {"app.log.1", "scheduler.log.2", "2020-01-01"}
        ext = plan.get("old_extractors")
        assert _paths(ext) == {"gallery_dl-1.32.17", "yt_dlp-2026.10.1", "stale.whl"}
        assert ext.bytes == 50 + 50 + 950 + 77
        assert _paths(plan.get("old_diagnostics")) == {"OmniGrab-诊断-20200101-000000.zip"}
        assert _paths(plan.get("settings_bad")) == {"settings.json.bad"}
        assert plan.total_bytes == sum(c.bytes for c in plan.categories) > 0
        # nothing was deleted by scan
        assert (dl / "instagram" / "nasa" / "20240102_OLD_1.mp4.part").exists()
        assert (app / "thumbs" / "a.jpg").exists()

    def test_scan_respects_prune_grace_and_missing_roots(self, og_tmp: Path):
        dl, app = _fake_tree(og_tmp)
        from cozone.core.updater import PRUNE_GRACE

        fresh = app / "extractors" / "gallery_dl-1.32.17"
        now = time.time()
        os.utime(fresh, (now, now))
        plan = C.scan(dl, app, now=now + PRUNE_GRACE / 2)
        assert "gallery_dl-1.32.17" not in _paths(plan.get("old_extractors"))
        plan2 = C.scan(og_tmp / "nope", app)
        assert plan2.get("parts").items == [] and plan2.get("parts").note == "下载目录不存在"
        plan3 = C.scan(dl, og_tmp / "nothing")
        assert all(not c.items for c in plan3.categories if c.key != "parts")

    def test_scan_skips_extractors_while_update_lock_held(self, og_tmp: Path):
        dl, app = _fake_tree(og_tmp)
        from cozone.core import updater

        assert updater._apply_lock.acquire(blocking=False)
        try:
            plan = C.scan(dl, app)
            assert plan.get("old_extractors").items == [] and "正在更新" in plan.get("old_extractors").note
            res = C.apply(plan, ["old_extractors"])
            assert res.removed == 0 and res.errors and "正在更新" in res.errors[0]
        finally:
            updater._apply_lock.release()
        assert (app / "extractors" / "gallery_dl-1.32.17").is_dir()


class TestCleanupApply:
    def test_apply_selected_categories_only(self, og_tmp: Path):
        dl, app = _fake_tree(og_tmp)
        plan = C.scan(dl, app)
        res = C.apply(plan, ["thumbs", "parts", "old_logs"])
        assert res.errors == []
        assert res.removed == 2 + 4 + 3 and res.freed_bytes == 1000 + 1230 + (20 + 30 + 40)
        ig = dl / "instagram" / "nasa"
        assert not (ig / "20240102_OLD_1.mp4.part").exists() and not (ig / "20240102_OLD_1.mp4.part.json").exists()
        assert not (dl / "bilibili" / "someone" / "20240105_BV1_x.fv.m4v").exists()
        # media, captions, markers and fresh parts survive
        for name in ("20240101_ABC_1.jpg", "20240101_ABC_2.mp4", "20240101_ABC.txt", ".og_incomplete",
                     "20240103_NEW_1.mp4.part", "20240104_PAIR_1.mp4.part", "20240104_PAIR_1.mp4.part.json"):
            assert (ig / name).exists(), name
        assert (dl / "bilibili" / "someone" / "20240105_BV1_x.mp4").exists()
        assert (dl / "bilibili" / "someone" / ".og_done.txt").exists()
        assert not (app / "thumbs" / "a.jpg").exists() and (app / "thumbs").is_dir()
        assert not (app / "logs" / "2020-01-01").exists() and (app / "logs" / "app.log").exists()
        assert (app / "logs" / time.strftime("%Y-%m-%d") / "t.log").exists()
        # unselected categories untouched
        assert (app / "probe_tmp" / "x" / "leftover.mp4").exists()
        assert (app / "extractors" / "gallery_dl-1.32.17").is_dir()
        assert (app / "settings.json.bad").exists()

    def test_apply_extractors_keeps_active_and_previous(self, og_tmp: Path):
        dl, app = _fake_tree(og_tmp)
        plan = C.scan(dl, app)
        res = C.apply(plan, ["old_extractors", "probe_tmp", "old_diagnostics", "settings_bad"])
        assert res.errors == []
        ext = app / "extractors"
        assert (ext / "gallery_dl-1.32.19").is_dir() and (ext / "gallery_dl-1.32.18").is_dir()
        assert (ext / "yt_dlp-2026.11.1").is_dir() and (ext / "current.json").exists()
        assert not (ext / "gallery_dl-1.32.17").exists() and not (ext / "yt_dlp-2026.10.1").exists()
        assert not (ext / "tmp" / "stale.whl").exists() and (ext / "tmp").is_dir()
        assert not (app / "probe_tmp").exists()
        assert not (app / "diagnostics" / "OmniGrab-诊断-20200101-000000.zip").exists()
        assert (app / "diagnostics" / "OmniGrab-诊断-recent.zip").exists()
        assert not (app / "settings.json.bad").exists() and (app / "settings.json").exists()

    def test_in_use_file_is_recorded_not_fatal(self, og_tmp: Path):
        dl, app = _fake_tree(og_tmp)
        plan = C.scan(dl, app)
        with open(app / "thumbs" / "a.jpg", "rb"):
            res = C.apply(plan, ["thumbs"])
        if os.name == "nt":
            assert len(res.errors) == 1 and "a.jpg" in res.errors[0]
            assert res.removed == 1 and res.freed_bytes == 600 and (app / "thumbs" / "a.jpg").exists()
        assert not (app / "thumbs" / "b.jpg").exists()

    def test_apply_refuses_media_even_from_a_tampered_plan(self, og_tmp: Path):
        dl, app = _fake_tree(og_tmp)
        plan = C.scan(dl, app)
        media = dl / "instagram" / "nasa" / "20240101_ABC_2.mp4"
        txt = dl / "instagram" / "nasa" / "20240101_ABC.txt"
        outside = _touch(og_tmp / "elsewhere.part", 5)
        plan.get("parts").items += [C.CleanupItem(str(media), 5000), C.CleanupItem(str(txt), 50),
                                    C.CleanupItem(str(outside), 5), C.CleanupItem(str(app / "library.db"), 60)]
        res = C.apply(plan, ["parts"])
        assert media.exists() and txt.exists() and outside.exists() and (app / "library.db").exists()
        assert len(res.errors) == 4 and res.removed == 4

    def test_human_size(self):
        assert C.human_size(0) == "0 B" and C.human_size(1536) == "1.5 KB"
        assert C.human_size(5 * 1024 ** 3) == "5.0 GB"


# ====================================================================== dialog (offscreen, in-process Qt)
@pytest.fixture(scope="module")
def app_qt(request):
    from tests import qt_helpers

    return qt_helpers.qapp(request)


def _alive(t) -> bool:
    try:
        return t.isRunning()
    except RuntimeError:                       # released QThread already deleted
        return False


def _pump_qt(seconds: float, cond=None) -> bool:
    """Process events for ``seconds`` or until ``cond()`` holds."""
    from PySide6.QtWidgets import QApplication

    t0 = time.monotonic()
    while time.monotonic() - t0 < seconds:
        QApplication.processEvents()
        if cond is not None and cond():
            return True
        time.sleep(0.01)
    QApplication.processEvents()
    return cond() if cond is not None else True


@pytest.fixture
def dialog_env(og_tmp: Path, fresh_appdata: Path, monkeypatch):
    """Fake download tree + the (redirected) app dir filled with cleanup candidates.  The dialog scans
    ``settings.app_dir()``, so the fake app dir is built right there."""
    from cozone.core import settings as _settings

    assert Path(_settings.app_dir()) == fresh_appdata
    dl, app = _fake_tree(og_tmp, fresh_appdata)
    return dl, app


class TestDialog:
    def test_tabs_render_and_usage_fallback(self, app_qt, dialog_env):
        from cozone.gui.maintenance_dialog import COL_BYTES, COL_NAME, MaintenanceDialog, usage_fallback

        dl, app = dialog_env
        rows = usage_fallback(dl, "platform")
        assert [r["name"] for r in rows] == ["instagram", "bilibili"]           # by bytes, media only
        assert rows[0]["files"] == 2 and rows[0]["bytes"] == 6000 and rows[0]["posts"] == 1
        assert rows[1]["files"] == 1 and rows[1]["bytes"] == 2000
        authors = usage_fallback(dl, "author", platform="instagram")
        assert [a["name"] for a in authors] == ["nasa"]

        dlg = MaintenanceDialog(Settings(out_dir=str(dl)), lib=None, sched=None)
        try:
            assert dlg.tabs.count() == 3
            assert [dlg.tabs.tabText(i) for i in range(3)] == ["存储占用", "清理", "诊断"]
            assert dlg.wait_idle(15), "workers did not finish"
            assert dlg.table.rowCount() == 2
            assert dlg.table.item(0, COL_NAME).text() == "Instagram"
            assert dlg.table.item(0, COL_BYTES).text() == "5.9 KB"
            assert "总计：7.8 KB" in dlg.total_label.text()
            assert dlg.table.cellWidget(0, 6).isEnabled()                    # 打开文件夹 exists
            # drill into the authors of a platform and back
            dlg.show_authors("instagram")
            assert dlg.wait_idle(15)
            assert dlg.table.rowCount() == 1 and dlg.table.item(0, COL_NAME).text() == "nasa"
            assert dlg.btn_back.isVisible() or dlg.btn_back.isVisibleTo(dlg)
            dlg.show_platforms()
            assert dlg.wait_idle(15) and dlg.table.rowCount() == 2
        finally:
            dlg.close()
            dlg.deleteLater()

    def test_usage_prefers_library_usage(self, app_qt, dialog_env):
        from cozone.gui.maintenance_dialog import COL_NAME, COL_POSTS, MaintenanceDialog

        dl, app = dialog_env
        dlg = MaintenanceDialog(Settings(out_dir=str(dl)), lib=_FakeLib())
        try:
            assert dlg.wait_idle(15)
            assert dlg.table.rowCount() == 2 and dlg.table.item(0, COL_NAME).text() == "Instagram"
            assert dlg.table.item(0, COL_POSTS).text() == "2"
            assert "按本机索引统计" in dlg.usage_tip.text()
        finally:
            dlg.close()
            dlg.deleteLater()

    def test_cleanup_tab_scan_and_apply(self, app_qt, dialog_env):
        from cozone.gui.maintenance_dialog import MaintenanceDialog

        dl, app = dialog_env
        dlg = MaintenanceDialog(Settings(out_dir=str(dl)))
        try:
            assert dlg.wait_idle(15)
            assert dlg.plan is not None and set(dlg.checks) == set(C.ORDER)
            assert dlg.checks["thumbs"].isChecked() and dlg.checks["thumbs"].isEnabled()
            assert dlg.checks["old_extractors"].isEnabled() and not dlg.checks["old_extractors"].isChecked()
            assert "1000 B" in dlg.check_labels["thumbs"].text() or "1000" in dlg.check_labels["thumbs"].text()
            assert dlg.clean_total.text().startswith("总可释放：")
            # select only thumbs + parts
            for k, cb in dlg.checks.items():
                cb.setChecked(k in ("thumbs", "parts"))
            assert dlg.selected_keys() == ["thumbs", "parts"]
            assert "总可释放：2.2 KB" in dlg.clean_total.text()
            dlg.apply_selected()
            assert dlg.wait_idle(20)
            assert dlg.last_result is not None and dlg.last_result.removed == 6 and not dlg.last_result.errors
            assert "已释放 2.2 KB" in dlg.clean_status.text()
            assert not (app / "thumbs" / "a.jpg").exists()
            assert not (dl / "instagram" / "nasa" / "20240102_OLD_1.mp4.part").exists()
            assert (dl / "instagram" / "nasa" / "20240101_ABC_2.mp4").exists()
            assert (app / "probe_tmp").exists()                                # not selected
            # the rescan after apply shows thumbs as empty now; the result line survives the rescan
            assert not dlg.checks["thumbs"].isEnabled() and dlg.check_labels["thumbs"].text() == "无"
            assert dlg.clean_total.text().startswith("总可释放：") and "已释放" in dlg.clean_status.text()
        finally:
            dlg.close()
            dlg.deleteLater()

    def test_esc_and_close_while_a_worker_runs_never_wait_or_destroy_it(self, app_qt, dialog_env, monkeypatch):
        """A3: 维护 starts two directory walks at open; Esc (reject -> done, no closeEvent) deleted the dialog
        with its running _Worker children -> process abort; × waited 3 s and did the same.  Now every path
        runs shutdown(): workers are cancelled, unparented and released, results are ignored."""
        from cozone.gui import maintenance_dialog as MD
        from cozone.gui import qthreads as QT
        from cozone.gui.maintenance_dialog import MaintenanceDialog

        dl, app = dialog_env
        gate = {"open": False}
        seen_stop: list = []

        def slow_usage(lib, root, group_by, platform=None, stop=None):
            t0 = time.monotonic()
            while not (stop and stop()) and time.monotonic() - t0 < 20:
                if gate["open"]:
                    break
                time.sleep(0.02)
            seen_stop.append(bool(stop and stop()))
            return [{"name": "instagram", "files": 1, "bytes": 1, "posts": 1, "last": 0}]

        monkeypatch.setattr(MD, "query_usage", slow_usage)
        dlg = MaintenanceDialog(Settings(out_dir=str(dl)), lib=None, sched=None)
        dlg.show()
        _pump_qt(0.1)
        workers = list(dlg._workers)
        assert dlg.busy() and all(w.parent() is None for w in workers), "workers are never dialog children"
        t0 = time.monotonic()
        dlg.reject()                                                     # == Esc
        assert time.monotonic() - t0 < 0.5, "Esc must not wait for the walk"
        assert dlg._shut and dlg._workers == [] and not dlg.isVisible()
        assert all(w.cancelled for w in workers)
        assert _pump_qt(1.0, lambda: seen_stop == [True]), "the walk honours stop()"
        assert _pump_qt(20, lambda: QT.orphans() == 0 and not any(_alive(w) for w in workers))
        assert dlg.table.rowCount() == 0, "a result after shutdown is ignored"
        dlg.close()                                                      # second path: no-op
        dlg.deleteLater()
        _pump_qt(0.05)

    def test_usage_fallback_stop_ends_the_walk_early(self, dialog_env):
        from cozone.gui.maintenance_dialog import usage_fallback

        dl, app = dialog_env
        calls = {"n": 0}

        def stop():
            calls["n"] += 1
            return calls["n"] > 1

        rows = usage_fallback(dl, "platform", stop=stop)
        assert calls["n"] == 2 and sum(r["files"] for r in rows) == 1, "stopped before the second author dir"
        assert [r["name"] for r in usage_fallback(dl, "platform", stop=lambda: False)] == ["instagram", "bilibili"]

    def test_apply_selected_is_not_blocked_by_a_running_storage_statistic(self, app_qt, dialog_env, monkeypatch):
        """C6: 「清理所选」 did nothing while the storage statistic walked the download root (busy() covered
        every worker); only the cleanup's own scan / apply counts now."""
        from cozone.gui import maintenance_dialog as MD
        from cozone.gui.maintenance_dialog import MaintenanceDialog

        dl, app = dialog_env
        gate = {"open": False}

        def slow_usage(lib, root, group_by, platform=None, stop=None):
            t0 = time.monotonic()
            while not gate["open"] and not (stop and stop()) and time.monotonic() - t0 < 20:
                time.sleep(0.02)
            return []

        monkeypatch.setattr(MD, "query_usage", slow_usage)
        dlg = MaintenanceDialog(Settings(out_dir=str(dl)))
        try:
            assert _pump_qt(15, lambda: dlg.plan is not None), "the cleanup scan finished"
            assert dlg.busy() and not dlg.cleanup_busy(), "only the storage statistic is still running"
            for k, cb in dlg.checks.items():
                cb.setChecked(k == "thumbs")
            dlg.apply_selected()
            assert dlg.cleanup_busy() or dlg.clean_status.text() != "", "the apply started"
            assert _pump_qt(20, lambda: dlg.last_result is not None)
            assert dlg.last_result.removed == 2 and "已释放" in dlg.clean_status.text()
            assert not (app / "thumbs" / "a.jpg").exists()
        finally:
            gate["open"] = True
            dlg.wait_idle(15)
            dlg.close()
            dlg.deleteLater()

    def test_scan_excludes_folders_of_unfinished_tasks(self, app_qt, dialog_env):
        """A paused / queued task's folder is passed to cleanup.scan(exclude_dirs=...): its stale .part keeps
        the resume point even after 7 days."""
        from cozone.gui.maintenance_dialog import MaintenanceDialog

        dl, app = dialog_env
        nasa = str(dl / "instagram" / "nasa")

        class _St:
            def __init__(self, status, folder):
                self.status, self.folder = status, folder

            @property
            def unfinished(self):
                return self.status in ("queued", "running", "paused")

        class _Sched:
            tasks = {"1": _St("paused", nasa), "2": _St("done", str(dl / "bilibili" / "someone")),
                     "3": _St("queued", "")}

        dlg = MaintenanceDialog(Settings(out_dir=str(dl)), sched=_Sched())
        try:
            assert dlg.wait_idle(15) and dlg.plan is not None
            parts = dlg.plan.get("parts")
            assert not any(Path(i.path).parent == Path(nasa) for i in (parts.items if parts else [])), \
                "the paused task's folder is excluded from 清理"
            assert any(Path(i.path).name == "20240105_BV1_x.fv.m4v" for i in parts.items), \
                "other folders are still scanned"
        finally:
            dlg.close()
            dlg.deleteLater()
        dlg2 = MaintenanceDialog(Settings(out_dir=str(dl)))                  # no scheduler: nothing excluded
        try:
            assert dlg2.wait_idle(15) and dlg2.plan is not None
            assert any(Path(i.path).parent == Path(nasa) for i in dlg2.plan.get("parts").items)
        finally:
            dlg2.close()
            dlg2.deleteLater()

    def test_diag_tab_builds_bundle(self, app_qt, dialog_env):
        from cozone.gui.maintenance_dialog import NOT_INCLUDED, MaintenanceDialog

        dl, app = dialog_env

        class _Sched:
            def snapshot(self):
                return _tasks(2)

        dlg = MaintenanceDialog(Settings(out_dir=str(dl)), lib=_FakeLib(), sched=_Sched())
        try:
            assert dlg.wait_idle(15)
            assert "Cookie 值" in dlg.not_included.text() and dlg.not_included.text() == NOT_INCLUDED
            assert not dlg.btn_bundle_folder.isEnabled()
            dlg.make_bundle()
            assert dlg.wait_idle(30)
            assert dlg.bundle_path is not None and dlg.bundle_path.exists()
            assert dlg.bundle_path.parent == app / "diagnostics"
            assert dlg.btn_bundle_folder.isEnabled() and "已生成" in dlg.bundle_label.text()
            with zipfile.ZipFile(dlg.bundle_path) as z:
                assert json.loads(z.read("tasks_summary.json"))["total"] == 3
                assert json.loads(z.read("library_stats.json"))["usage"][0]["name"] == "instagram"
        finally:
            dlg.close()
            dlg.deleteLater()


# ====================================================================== audit2 (docs/audit2/core.md) regressions
class TestAudit2Diagnostics:
    """D1 per-platform proxy credentials, D2 URL query strings in task logs, D3 user-name replacement."""

    CUSTOM = "http://alice:S3cretPW@node.example.com:7890"

    def test_d1_redact_settings_covers_nested_proxy_dicts(self):
        s = {"proxy": "", "proxy_policy": {"x": "custom", "instagram": "global"},
             "proxy_custom": {"x": self.CUSTOM, "instagram": "", "weibo": "socks5h://u:p@h:1080"},
             "outer": {"proxies": [{"url": "http://a:b@c:1"}, "http://d:e@f:2"]}}
        red = D.redact_settings(s)
        assert red["proxy_custom"] == {"x": "http://node.example.com:7890", "instagram": "", "weibo": "socks5h://h:1080"}
        assert red["proxy_policy"] == {"x": "custom", "instagram": "global"}, "enum values survive"
        assert red["outer"]["proxies"] == [{"url": "http://c:1"}, "http://f:2"]
        assert "S3cretPW" not in json.dumps(red) and "alice" not in json.dumps(red)
        assert D.proxy_credentials(s) == [self.CUSTOM, "socks5h://u:p@h:1080", "http://a:b@c:1", "http://d:e@f:2"]
        assert D.proxy_credentials({"proxy": "http://h:1", "x": 1}) == []

    def test_d1_d2_bundle_text_has_no_custom_proxy_credentials_or_url_queries(self, fresh_appdata: Path):
        app = fresh_appdata
        s = {"proxy": "", "proxy_policy": {"x": "custom"}, "proxy_custom": {"x": self.CUSTOM, "instagram": ""},
             "out_dir": r"D:\dl\OmniGrab"}
        (app / "settings.json").write_text(json.dumps(s), "utf-8")
        (app / "health.json").write_text(json.dumps({"runs": [{"at": 1.0, "results": {
            "x": {"ok": False, "msg": f"ProxyError({self.CUSTOM})"}}}]}), "utf-8")
        today = time.strftime("%Y-%m-%d")
        _touch(app / "logs" / today / "120000_x_NASA_abc.log", content=(
            "链接: https://x.com/NASA/status/1?s=20&t=SHARETOKEN\n"
            "链接：https://www.instagram.com/p/ABC/?igsh=SHARER#frag\n"
            f"12:00:00 [error] ProxyError {self.CUSTOM} refused\n"
            "12:00:01 [error] HTTPSConnectionPool(host='node.example.com'): socks5h://alice:S3cretPW@node.example.com:7890\n"
            "12:00:02 [debug] auth header S3cretPW\n"
            "12:00:03 [info] 目录: D:\\dl\\OmniGrab\\x\\NASA\n").encode("utf-8"))
        path = D.build_bundle(app_dir=app, settings_dict=s, sched_summary=[])
        with zipfile.ZipFile(path) as z:
            everything = "\n".join(z.read(n).decode("utf-8") for n in z.namelist())
            settings = json.loads(z.read("settings.json"))
            log = z.read(f"logs/{today}/120000_x_NASA_abc.log").decode("utf-8")
        assert "S3cretPW" not in everything and "alice:" not in everything
        assert "SHARETOKEN" not in everything and "SHARER" not in everything and "igsh" not in everything
        assert settings["proxy_custom"]["x"] == "http://node.example.com:7890"
        assert "链接: https://x.com/NASA/status/1\n" in log
        assert "链接：https://www.instagram.com/p/ABC/\n" in log
        assert f"ProxyError {D.PROXY_TOKEN} refused" in log
        assert "socks5h://<代理凭据>@node.example.com:7890" in log
        assert "目录: <下载目录>\\x\\NASA" in log, "the other redactions still work"

    def test_d3_user_name_only_as_a_path_component(self, fresh_appdata: Path, monkeypatch):
        app = fresh_appdata
        today = time.strftime("%Y-%m-%d")
        _touch(app / "logs" / today / "120000_x_a_1.log", content=(
            "max_tasks=4 sleep=2 author=max climax Max\n"
            "cookies: E:\\Users\\max\\Desktop\\x.txt\n"
            "unix: /home/max/dl and E:/Users/MAX/dl\n").encode("utf-8"))
        monkeypatch.setenv("USERNAME", "max")
        monkeypatch.delenv("USERPROFILE", raising=False)
        path = D.build_bundle(app_dir=app, settings_dict={}, sched_summary=[])
        with zipfile.ZipFile(path) as z:
            log = z.read(f"logs/{today}/120000_x_a_1.log").decode("utf-8")
        assert log.splitlines()[0] == "max_tasks=4 sleep=2 author=max climax Max", "bare words are not touched"
        assert "E:\\Users\\<用户>\\Desktop\\x.txt" in log
        assert "/home/<用户>/dl" in log and "E:/Users/<用户>/dl" in log
        # 1-2 character names used to be skipped entirely; with the path context they are safe to replace
        monkeypatch.setenv("USERNAME", "li")
        _touch(app / "logs" / today / "120001_x_a_2.log", content=b"client E:\\Users\\li\\x\n")
        path = D.build_bundle(app_dir=app, settings_dict={}, sched_summary=[])
        with zipfile.ZipFile(path) as z:
            log = z.read(f"logs/{today}/120001_x_a_2.log").decode("utf-8")
        assert log == "client E:\\Users\\<用户>\\x\n"
        assert D.username_pattern("") is None and D.username_pattern(" ") is None


class TestAudit2Cleanup:
    """C1 stale plan vs. re-activated extractor, C2 white-list, C3 unfinished-task folders, C4 suffix table."""

    def test_c1_apply_rechecks_current_json(self, og_tmp: Path):
        dl, app = _fake_tree(og_tmp)
        plan = C.scan(dl, app)
        ext = app / "extractors"
        assert "gallery_dl-1.32.17" in _paths(plan.get("old_extractors"))
        # between scan and apply the user rolled back / re-installed: 1.32.17 is the active dir again
        rec = json.loads((ext / "current.json").read_text("utf-8"))
        rec["gallery_dl"]["dir"] = "gallery_dl-1.32.17"
        rec["gallery_dl"]["previous"] = None
        (ext / "current.json").write_text(json.dumps(rec), "utf-8")
        res = C.apply(plan, ["old_extractors"])
        assert (ext / "gallery_dl-1.32.17").is_dir(), "the active version must survive a stale plan"
        assert not (ext / "yt_dlp-2026.10.1").exists() and not (ext / "tmp" / "stale.whl").exists()
        assert len(res.errors) == 1 and "gallery_dl-1.32.17" in res.errors[0] and "当前" in res.errors[0]

    def test_c2_allowed_is_a_white_list(self, og_tmp: Path):
        dl, app = _fake_tree(og_tmp)
        plan = C.scan(dl, app)
        for cat in plan.categories:
            for item in cat.items:
                assert C._allowed(plan, item, cat.key) is None, (cat.key, item.path)
                assert C._allowed(plan, item) is None, (cat.key, item.path)
        refused = ["cookies/instagram.txt", "library.db", "library.db-wal", "library.db-shm", "tasks.json",
                   "tasks_archive.jsonl", "subscriptions.json", "settings.json", "health.json", "dy_service.json",
                   "extractors/current.json", "extractors/gallery_dl-1.32.19/gallery_dl/__init__.py",
                   "logs/app.log", "logs/scheduler.log", "thumbs/sub/deep.jpg", "diagnostics/notes.txt"]
        for rel in refused:
            p = app / rel
            if not p.exists():                       # current.json / settings.json / library.db exist already
                _touch(p, 5)
            item = C.CleanupItem(str(p), 5)
            assert C._allowed(plan, item) is not None, rel
            for key in C.ORDER:
                assert C._allowed(plan, item, key) is not None, (rel, key)
        # directories that scan never lists: the app dir itself, logs/, extractors/, the active extractor
        for d in (app, app / "logs", app / "extractors", app / "extractors" / "gallery_dl-1.32.19", app / "cookies"):
            assert C._allowed(plan, C.CleanupItem(str(d), 0, 1, True)) is not None, d
        # a category only accepts its own shapes: a thumb listed under "old_logs" is refused
        thumb = C.CleanupItem(str(app / "thumbs" / "a.jpg"), 400)
        assert C._allowed(plan, thumb, "thumbs") is None and C._allowed(plan, thumb, "old_logs") is not None
        # the tampered plan from the audit: nothing outside the white list is deleted
        plan.get("thumbs").items += [C.CleanupItem(str(app / "cookies" / "instagram.txt"), 5),
                                     C.CleanupItem(str(app / "library.db-wal"), 5),
                                     C.CleanupItem(str(app / "tasks_archive.jsonl"), 5)]
        res = C.apply(plan, ["thumbs"])
        assert (app / "cookies" / "instagram.txt").exists() and (app / "library.db-wal").exists()
        assert (app / "tasks_archive.jsonl").exists() and not (app / "thumbs" / "a.jpg").exists()
        assert len(res.errors) == 3 and res.removed == 2

    def test_c3_scan_excludes_unfinished_task_folders(self, og_tmp: Path):
        dl, app = _fake_tree(og_tmp)
        ig = dl / "instagram" / "nasa"
        plan = C.scan(dl, app, exclude_dirs=[str(ig), "", None])
        assert "20240102_OLD_1.mp4.part" not in _paths(plan.get("parts"))
        assert _paths(plan.get("parts")) == {"20240105_BV1_x.fv.m4v", "20240105_BV1_x.fa.m4a"}
        # sub-folders of an excluded folder are excluded too; the folder's siblings are not
        _touch(ig / "sub" / "20240102_SUB_1.mp4.part", 10, age_days=9)
        _touch(dl / "instagram" / "other" / "20240102_O_1.mp4.part", 10, age_days=9)
        plan = C.scan(dl, app, exclude_dirs=[ig])
        assert "20240102_SUB_1.mp4.part" not in _paths(plan.get("parts"))
        assert "20240102_O_1.mp4.part" in _paths(plan.get("parts"))
        assert "20240102_OLD_1.mp4.part" in _paths(C.scan(dl, app).get("parts")), "default: nothing excluded"

    def test_c4_one_temp_suffix_table_for_cleanup_and_library(self, og_tmp: Path):
        from cozone.core import library as L

        dl, app = _fake_tree(og_tmp)
        wb = dl / "weibo" / "someone"
        for name in ("20240101_B_1.mp4.ytdl", "20240101_C_1.mp4.temp", "20240101_D.txt.tmp",
                     "20240101_E_1.mp4.part-Frag3", "20240101_E_1.mp4.part-Frag4.part"):
            _touch(wb / name, 10, age_days=30)
            assert C.is_part_file(name) and not L.is_indexable(name), name
        _touch(wb / "20240101_F_1.mp4", 10, age_days=30)
        plan = C.scan(dl, app)
        names = _paths(plan.get("parts"))
        assert {"20240101_B_1.mp4.ytdl", "20240101_C_1.mp4.temp", "20240101_D.txt.tmp",
                "20240101_E_1.mp4.part-Frag3", "20240101_E_1.mp4.part-Frag4.part"} <= names
        assert "20240101_F_1.mp4" not in names
        for name in ("a.mp4", "a.m4v", "a.m4a", "frag.mp4", "a.part.mp4", "temp.mp4"):
            assert not C.is_part_file(name) and L.is_indexable(name), name
        assert set(C.PART_SUFFIXES) <= set(L._SKIP_SUFFIXES)
        res = C.apply(plan, ["parts"])
        assert res.errors == [] and not (wb / "20240101_E_1.mp4.part-Frag3").exists()
        assert (wb / "20240101_F_1.mp4").exists()
