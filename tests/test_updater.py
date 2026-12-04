"""core.updater (extractor self-update), ported from upd_test/t_*.py.

Offline part -- runs against a *fake* package ``og_fakepkg`` (``updater.PACKAGES`` is patched), a
fake "bundled" copy on ``sys.path`` and small wheels built on the fly, served by a local HTTP
server:  version ordering, wheel unpack / path checks, ``_UpdatedFinder`` + ``_GuardedLoader``
fallback, ``bootstrap()`` with corrupt / missing / broken records, ``apply_updates`` (record,
previous, prune, rollback, sha256 refusal), ``restore_bundled``, the 24 h check cache.

Network part (--network) -- the real gallery-dl / yt-dlp against PyPI + mirrors: ``check()``,
mirror fallback, background check + stamp, a real ``apply_updates`` verified from a fresh child
process (bootstrap + ``--cli`` path), and the UpdateDialog (offscreen, in a child process).
"""
from __future__ import annotations

import hashlib
import importlib
import importlib.metadata as _md
import json
import os
import subprocess
import sys
import threading
import time
import zipfile
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import native_deps
from cozone.core import updater as u

PKG = "og_fakepkg"
ROOT = Path(__file__).resolve().parents[1]


# ====================================================================== helpers / fixtures
def _write_pkg(root: Path, version: str, *, body: str = "", utils: str = "VALUE = 1\n") -> Path:
    d = root / PKG
    d.mkdir(parents=True, exist_ok=True)
    (d / "__init__.py").write_text(body or "from .version import __version__\nBUNDLED = False\n", "utf-8")
    (d / "version.py").write_text(f"__version__ = {version!r}\n", "utf-8")
    (d / "utils.py").write_text(utils, "utf-8")
    return d


def make_wheel(folder: Path, version: str, *, init_body: str | None = None, bad_path: bool = False,
               no_init: bool = False) -> dict:
    """Build og_fakepkg-<version>-py3-none-any.whl; returns the updater's 'wheel' dict (+ 'path')."""
    folder.mkdir(parents=True, exist_ok=True)
    fn = f"{PKG}-{version}-py3-none-any.whl"
    path = folder / fn
    files = {
        f"{PKG}/version.py": f"__version__ = {version!r}\n",
        f"{PKG}/utils.py": "VALUE = 1\n",
        f"{PKG}-{version}.dist-info/METADATA": f"Metadata-Version: 2.1\nName: og-fakepkg\nVersion: {version}\n",
        f"{PKG}-{version}.dist-info/RECORD": "",
    }
    if not no_init:
        files[f"{PKG}/__init__.py"] = init_body if init_body is not None else \
            "from .version import __version__\nBUNDLED = False\n"
    if bad_path:
        files["../evil.py"] = "print('escaped')\n"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in files.items():
            z.writestr(name, text)
    data = path.read_bytes()
    return {"filename": fn, "url": "", "sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "path": path}


def _purge_modules():
    for n in list(sys.modules):
        if n == PKG or n.startswith(PKG + "."):
            del sys.modules[n]
    importlib.invalidate_caches()


@pytest.fixture
def fake_pkg(monkeypatch, og_tmp, fresh_appdata):
    """updater works on og_fakepkg; a 'bundled' 1.0.0 copy lives on sys.path (outside extractors_dir)."""
    bundled_root = og_tmp / "bundled"
    _write_pkg(bundled_root, "1.0.0", body="from .version import __version__\nBUNDLED = True\n")
    monkeypatch.syspath_prepend(str(bundled_root))
    monkeypatch.setattr(u, "PACKAGES", {PKG: "og-fakepkg"})
    monkeypatch.setattr(u, "LABELS", {PKG: "og-fakepkg"})
    monkeypatch.setattr(u, "_bundled_cache", {})
    monkeypatch.setattr(u, "_latest_cache", {})
    monkeypatch.setattr(u, "_preferred_source", None)
    monkeypatch.setattr(u, "_proxies", lambda: None)           # loopback must not go through a proxy
    monkeypatch.setattr(u, "PRUNE_GRACE", 0)                   # prune at once (grace is covered in test_updater_hardening)
    _purge_modules()
    u._install_finder({})
    yield {"bundled": bundled_root, "appdata": fresh_appdata, "tmp": og_tmp}
    _purge_modules()
    u._install_finder({})


@pytest.fixture
def wheel_server(og_tmp):
    """Serves files from <og_tmp>/wheels at http://127.0.0.1:<port>/"""
    folder = og_tmp / "wheels"
    folder.mkdir(exist_ok=True)

    class Quiet(SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), partial(Quiet, directory=str(folder)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]

    class Srv:
        dir = folder

        @staticmethod
        def wheel(version, **kw):
            w = make_wheel(folder, version, **kw)
            w["url"] = f"http://127.0.0.1:{port}/{w['filename']}"
            return w

        @staticmethod
        def url(name: str) -> str:
            return f"http://127.0.0.1:{port}/{name}"

    yield Srv
    srv.shutdown()


def _reset():
    _purge_modules()
    u._install_finder({})


# ====================================================================== offline: versions / wheels
def test_version_newer():
    assert u.version_newer("1.32.19", "1.32.18") and not u.version_newer("1.32.18", "1.32.18")
    assert u.version_newer("2026.10.26", "2026.9.27.232945.dev0") and u.version_newer("2026.10.26", "2026.10.21")
    assert not u.version_newer("2026.10.26.dev0", "2026.10.26")
    assert not u.version_newer("garbage", "1.0") and u.version_newer("1.0", "garbage")


def test_unpack_wheel_and_reject_bad_wheels(fake_pkg, og_tmp):
    w = make_wheel(og_tmp / "w", "2.0.0")
    target = og_tmp / "unpacked" / f"{PKG}-2.0.0"
    u._unpack(w["path"], target, PKG)
    assert u._pkg_dir_ok(target, PKG)
    assert (target / PKG / "version.py").read_text("utf-8").strip() == "__version__ = '2.0.0'"
    assert (target / f"{PKG}-2.0.0.dist-info" / "METADATA").exists()
    assert u._version_from_path(PKG, [str(target)]) == "2.0.0"
    # the import test's byte-compile pass accepts it
    u._compile_all(target, PKG)

    evil = make_wheel(og_tmp / "w", "2.0.1", bad_path=True)
    with pytest.raises(ValueError, match="非法路径"):
        u._unpack(evil["path"], og_tmp / "unpacked" / "evil", PKG)
    assert not (og_tmp / "unpacked" / "evil.py").exists()

    empty = make_wheel(og_tmp / "w", "2.0.2", no_init=True)
    with pytest.raises(ValueError, match="__init__"):
        u._unpack(empty["path"], og_tmp / "unpacked" / "empty", PKG)

    broken = make_wheel(og_tmp / "w", "2.0.3", init_body="def (broken syntax\n")
    t = og_tmp / "unpacked" / "broken"
    u._unpack(broken["path"], t, PKG)
    with pytest.raises(SyntaxError):
        u._compile_all(t, PKG)


# ====================================================================== offline: finder
def test_finder_routes_top_level_and_submodules(fake_pkg, og_tmp):
    w = make_wheel(og_tmp / "w", "2.0.0")
    d = u.extractors_dir() / f"{PKG}-2.0.0"
    u._unpack(w["path"], d, PKG)
    finder = u._install_finder({PKG: str(d)}, record=False)
    assert sys.meta_path[0] is finder and isinstance(finder, u._UpdatedFinder)
    mod = importlib.import_module(PKG)
    sub = importlib.import_module(PKG + ".utils")
    assert Path(mod.__file__).resolve().is_relative_to(d.resolve()), mod.__file__
    assert Path(sub.__file__).resolve().is_relative_to(d.resolve()), sub.__file__
    assert mod.__version__ == "2.0.0" and mod.BUNDLED is False and sub.VALUE == 1
    assert not finder.errors
    assert u.active_dirs() == {PKG: str(d)}
    # idempotent re-install replaces the old finder
    f2 = u._install_finder({PKG: str(d)}, record=False)
    assert sum(isinstance(f, u._UpdatedFinder) for f in sys.meta_path) == 1 and sys.meta_path[0] is f2
    assert u._install_finder({}) is None and u.active_dirs() == {}


def test_guarded_loader_falls_back_to_bundled_in_process(fake_pkg, og_tmp):
    """The updated package raises while executing -> this process gets the bundled copy, finder records why."""
    bad = u.extractors_dir() / f"{PKG}-9.9"
    _write_pkg(bad, "9.9", body="raise RuntimeError('boom from broken update')\n")
    finder = u._install_finder({PKG: str(bad)}, record=False)
    mod = importlib.import_module(PKG)
    assert mod.BUNDLED is True and mod.__version__ == "1.0.0"
    assert Path(mod.__file__).resolve().is_relative_to(fake_pkg["bundled"].resolve()), mod.__file__
    assert sys.modules[PKG] is mod
    assert "RuntimeError" in finder.errors[PKG] and "boom" in finder.errors[PKG]
    assert PKG not in finder.dirs and u.active_dirs() == {}
    assert not u._record_path().exists(), "record=False must never write current.json"


# ====================================================================== offline: bootstrap + record
def test_bootstrap_with_garbage_record_uses_bundled(fake_pkg):
    rp = u._record_path()
    rp.write_text("{not json", "utf-8")
    u.bootstrap()                                   # must not raise
    assert u.active_dirs() == {} and u.recorded_dirs() == {}
    mod = importlib.import_module(PKG)
    assert mod.BUNDLED is True
    assert u.active_versions()[PKG] == ("1.0.0", u.BUILTIN)
    assert u.bundled_version(PKG) == "1.0.0"


def test_bootstrap_with_missing_dir_marks_record_bad(fake_pkg):
    rp = u._record_path()
    rp.write_text(json.dumps({PKG: {"version": "9.9", "dir": f"{PKG}-9.9", "status": "ok"}}), "utf-8")
    u.bootstrap()
    assert u.active_dirs() == {}
    rec = u._read_record()
    assert rec[PKG]["status"] == "bad" and rec[PKG]["error"], rec
    assert importlib.import_module(PKG).BUNDLED is True
    assert u.active_versions()[PKG] == ("1.0.0", u.BUILTIN)


def test_bootstrap_syntax_error_in_update_falls_back_and_marks_bad(fake_pkg):
    ex = u.extractors_dir()
    bad = ex / f"{PKG}-broken"
    (bad / PKG).mkdir(parents=True)
    (bad / PKG / "__init__.py").write_text("def (broken syntax\n", "utf-8")
    rp = u._record_path()
    rp.write_text(json.dumps({PKG: {"version": "broken", "dir": f"{PKG}-broken", "status": "ok"}}), "utf-8")
    u.bootstrap()
    assert u.active_dirs() == {PKG: str(bad)}          # looks fine until it is executed
    mod = importlib.import_module(PKG)
    sub = importlib.import_module(PKG + ".utils")
    assert mod.BUNDLED is True and Path(sub.__file__).resolve().is_relative_to(fake_pkg["bundled"].resolve())
    assert sys.modules[PKG] is mod
    rec = u._read_record()
    assert rec[PKG]["status"] == "bad" and "SyntaxError" in rec[PKG]["error"], rec
    assert u.active_versions()[PKG] == ("1.0.0", u.BUILTIN)
    # next start-up: the bad entry is skipped, no finder at all
    _reset()
    u.bootstrap()
    assert u.active_dirs() == {}


def test_bootstrap_with_weird_record_entries(fake_pkg):
    rp = u._record_path()
    rp.write_text(json.dumps({PKG: "nope"}), "utf-8")
    u.bootstrap()
    assert u.active_dirs() == {} and u.active_versions()[PKG] == ("1.0.0", u.BUILTIN)
    # a dir escaping extractors_dir: it is not a usable package dir -> bundled
    rp.write_text(json.dumps({PKG: {"version": "x", "dir": "../../bundled", "status": "ok"}}), "utf-8")
    _reset()
    u.bootstrap()
    assert u.active_dirs() == {}
    assert u.active_versions()[PKG][1] == u.BUILTIN


def test_bootstrap_routes_good_record_and_restore_bundled(fake_pkg, og_tmp):
    ex = u.extractors_dir()
    w = make_wheel(og_tmp / "w", "2.0.0")
    d = ex / f"{PKG}-2.0.0"
    u._unpack(w["path"], d, PKG)
    u._write_record({PKG: {"version": "2.0.0", "dir": d.name, "status": "ok", "previous": None}})
    u.bootstrap()
    assert u.active_dirs() == {PKG: str(d)} and u.recorded_dirs() == {PKG: str(d)}
    assert u.active_versions()[PKG] == ("2.0.0", u.UPDATED)
    assert u.bundled_version(PKG) == "1.0.0", "bundled version must still be readable while an update is active"
    mod = importlib.import_module(PKG)
    assert mod.__version__ == "2.0.0" and mod.BUNDLED is False
    assert sys.meta_path[0] is next(f for f in sys.meta_path if isinstance(f, u._UpdatedFinder))
    # a second bootstrap() in the same process: the package is already imported -> left alone, no crash
    u.bootstrap()
    (ex / "tmp").mkdir(exist_ok=True)
    (ex / "tmp" / "x.whl").write_bytes(b"x")

    u.restore_bundled()
    assert not u._record_path().exists()
    assert not list(ex.glob(f"{PKG}-*")) and not (ex / "tmp").exists(), list(ex.iterdir())
    assert u.active_dirs() == {}
    _reset()
    u.bootstrap()
    assert u.active_dirs() == {} and u.active_versions()[PKG] == ("1.0.0", u.BUILTIN)
    assert importlib.import_module(PKG).BUNDLED is True


# ====================================================================== offline: apply_updates
def _latest(w: dict, version: str) -> dict:
    return {"version": version, "wheel": {k: w[k] for k in ("filename", "url", "sha256", "size")},
            "source": u.SOURCES[0]}


def test_apply_updates_record_previous_prune_rollback(fake_pkg, wheel_server, monkeypatch):
    monkeypatch.setattr(u, "_run_import_test", lambda pkg, d, version: None)   # the real one only knows yt_dlp/gallery_dl
    info = {PKG: {"update_available": True, "current": "1.0.0"}, "error": None}
    steps: list[tuple[int, str]] = []
    cb = lambda p, m: steps.append((p, m))  # noqa: E731
    ex = u.extractors_dir()

    # 1) first install
    u._latest_cache[PKG] = _latest(wheel_server.wheel("2.0.0"), "2.0.0")
    res = u.apply_updates(cb, info)
    assert res[PKG]["status"] == "updated" and res[PKG]["version"] == "2.0.0" and res["error"] is None, res
    rec = u._read_record()
    assert rec[PKG]["status"] == "ok" and rec[PKG]["dir"] == f"{PKG}-2.0.0" and rec[PKG]["previous"] is None
    assert (ex / f"{PKG}-2.0.0" / PKG / "__init__.py").exists()
    assert not (ex / "tmp" / f"{PKG}-2.0.0-py3-none-any.whl").exists(), "downloaded wheel must be removed"
    assert steps[-1] == (100, "完成") and any("更新完成" in m for _, m in steps)
    assert any("下载" in m for _, m in steps) and any("校验通过" in m for _, m in steps)
    assert all(0 <= p <= 100 for p, _ in steps)
    assert u.active_versions()[PKG] == ("2.0.0", u.UPDATED)
    assert u.active_dirs() == {PKG: str(ex / f"{PKG}-2.0.0")}     # bootstrap() re-routed this process

    # 2) nothing to do
    res = u.apply_updates(cb, {PKG: {"update_available": False, "current": "2.0.0"}, "error": None})
    assert res[PKG]["status"] == "up_to_date" and steps[-1] == (100, "没有可用更新")

    # 3) second install keeps the previous version
    u._latest_cache[PKG] = _latest(wheel_server.wheel("2.1.0"), "2.1.0")
    res = u.apply_updates(cb, info)
    assert res[PKG]["status"] == "updated", res
    rec = u._read_record()
    assert rec[PKG]["version"] == "2.1.0" and rec[PKG]["previous"] == {"version": "2.0.0", "dir": f"{PKG}-2.0.0"}
    assert sorted(p.name for p in ex.glob(f"{PKG}-*")) == [f"{PKG}-2.0.0", f"{PKG}-2.1.0"]

    # 4) third install prunes the oldest (current + previous are kept)
    u._latest_cache[PKG] = _latest(wheel_server.wheel("2.2.0"), "2.2.0")
    assert u.apply_updates(cb, info)[PKG]["status"] == "updated"
    assert sorted(p.name for p in ex.glob(f"{PKG}-*")) == [f"{PKG}-2.1.0", f"{PKG}-2.2.0"]
    before = u._read_record()
    assert before[PKG]["version"] == "2.2.0" and before[PKG]["previous"]["version"] == "2.1.0"

    # 5) rollback: the import test fails -> dir removed, record unchanged, status failed
    def boom(pkg, d, version):
        raise RuntimeError("导入测试失败: boom from broken update")

    monkeypatch.setattr(u, "_run_import_test", boom)
    u._latest_cache[PKG] = _latest(wheel_server.wheel("3.0.0"), "3.0.0")
    res = u.apply_updates(cb, info)
    print("rollback result:", res[PKG])
    assert res[PKG]["status"] == "failed" and "boom" in res[PKG]["message"]
    assert not (ex / f"{PKG}-3.0.0").exists(), "broken dir not removed"
    assert u._read_record() == before, "record changed on failure"
    assert res["error"] and "boom" in res["error"]

    # 6) sha256 mismatch -> download refused, nothing unpacked
    w = wheel_server.wheel("3.0.1")
    w["sha256"] = "0" * 64
    u._latest_cache[PKG] = _latest(w, "3.0.1")
    res = u.apply_updates(cb, info)
    assert res[PKG]["status"] == "failed" and "sha256" in res[PKG]["message"], res[PKG]
    assert not (ex / f"{PKG}-3.0.1").exists() and u._read_record() == before
    assert not list((ex / "tmp").iterdir()), "tmp must be cleaned after a failed download"

    # 7) a wheel with an escaping path is refused before anything is recorded
    u._latest_cache[PKG] = _latest(wheel_server.wheel("3.0.2", bad_path=True), "3.0.2")
    res = u.apply_updates(cb, info)
    assert res[PKG]["status"] == "failed" and "非法路径" in res[PKG]["message"]
    assert u._read_record() == before


def test_download_verifies_sha_and_size(fake_pkg, wheel_server, og_tmp):
    w = wheel_server.wheel("5.0.0")
    dest = og_tmp / "dl.whl"
    msgs = []
    u._download(w, u.SOURCES[0], dest, lambda p, m: msgs.append((p, m)), 10, 40)
    assert dest.read_bytes() == w["path"].read_bytes()
    assert msgs and all(10 <= p <= 50 for p, _ in msgs)
    bad = dict(w, size=w["size"] + 1)
    with pytest.raises(ConnectionError, match="大小不符"):
        u._download(bad, u.SOURCES[0], dest, lambda p, m: None, 0, 50)
    assert not dest.exists()
    missing = dict(w, url=w["url"] + ".missing")
    with pytest.raises(ConnectionError, match="下载失败"):
        u._download(missing, u.SOURCES[0], dest, lambda p, m: None, 0, 50)


def test_candidate_urls_add_mirrors_for_pypi_files():
    wheel = {"url": u.PYPI_FILES + "ab/cd/x-1.0-py3-none-any.whl"}
    urls = u._candidate_urls(wheel, u.SOURCES[2])
    assert urls[0] == u.SOURCES[2]["files"] + "ab/cd/x-1.0-py3-none-any.whl"
    assert wheel["url"] in urls and len(urls) == len(u.SOURCES) and len(set(urls)) == len(urls)
    assert u._candidate_urls({"url": "http://127.0.0.1:1/x.whl"}, u.SOURCES[0]) == ["http://127.0.0.1:1/x.whl"]


# ====================================================================== offline: background check cache
def test_background_check_uses_fresh_stamp_without_network(fake_pkg, monkeypatch):
    monkeypatch.setattr(u, "SOURCES", [{"name": "dead", "json": "http://127.0.0.1:9/{pkg}/json", "files": "http://127.0.0.1:9/"}])
    monkeypatch.setattr(u, "TIMEOUT", 2)
    cached = {PKG: {"current": "0.0.1", "latest": "2.0.0", "update_available": False, "bundled": "0.0.1",
                    "source": u.BUILTIN}, "error": None}
    u._stamp_path().write_text(json.dumps({"ts": time.time(), "result": cached}), "utf-8")
    got = []
    t = time.time()
    u.start_background_check(got.append).join(30)
    assert got and time.time() - t < 3, "cache not used"
    item = got[0][PKG]
    # re-evaluated against what is active now: bundled 1.0.0 < latest 2.0.0
    assert item["current"] == "1.0.0" and item["latest"] == "2.0.0" and item["update_available"] is True
    assert got[0]["error"] is None

    # a stale stamp forces a real check -> every source dead -> error reported, nothing crashes
    u._stamp_path().write_text(json.dumps({"ts": time.time() - u.CHECK_INTERVAL - 1, "result": cached}), "utf-8")
    got2 = []
    u.start_background_check(got2.append).join(60)
    assert got2 and got2[0]["error"] and got2[0][PKG]["latest"] is None
    assert got2[0][PKG]["update_available"] is False
    # force=True ignores a fresh stamp
    u._stamp_path().write_text(json.dumps({"ts": time.time(), "result": cached}), "utf-8")
    got3 = []
    u.start_background_check(got3.append, force=True).join(60)
    assert got3 and got3[0]["error"]


def test_refresh_cached(fake_pkg):
    info = {PKG: {"current": "?", "latest": "2.0.0", "update_available": False}, "error": None}
    assert u.refresh_cached(info)[PKG]["update_available"] is True
    assert info[PKG]["current"] == "1.0.0" and info[PKG]["source"] == u.BUILTIN and info[PKG]["bundled"] == "1.0.0"
    info[PKG]["latest"] = "1.0.0"
    assert u.refresh_cached(info)[PKG]["update_available"] is False
    assert u.refresh_cached({"error": None, PKG: "junk"}) == {"error": None, PKG: "junk"}


# ====================================================================== offline: contract table (v0.11)
# A stand-in "gallery_dl" written from scratch for this test: it only carries the names in
# engines/gdl_compat.py (no code of the real package), optionally without DownloadJob().metadata_http.
_FAKE_GDL = {
    "__init__.py": "from .version import __version__  # noqa: F401\n",
    "config.py": ("_c = {}\n\n\ndef clear():\n    _c.clear()\n\n\ndef set(path, key, value, conf=None):\n"
                  "    _c[(tuple(path), key)] = value\n\n\ndef get(path, key, default=None, conf=None):\n"
                  "    return _c.get((tuple(path), key), default)\n"),
    "exception.py": ("class ControlException(Exception):\n    pass\n\n\nclass StopExtraction(ControlException):\n"
                     "    pass\n\n\nclass TerminateExtraction(ControlException):\n    pass\n\n\n"
                     "class RestartExtraction(ControlException):\n    pass\n"),
    "formatter.py": "def parse(fmt, *a, **k):\n    return fmt\n",
    "util.py": "def predicate_filter(expr, target):\n    return lambda *a: True\n",
    "output.py": ("class NullOutput:\n    def start(self, path):\n        pass\n\n    def skip(self, path):\n"
                  "        pass\n\n    def success(self, path):\n        pass\n\n"
                  "    def progress(self, total, done, bps):\n        pass\n\n\ndef initialize_logging(level):\n"
                  "    pass\n\n\ndef select():\n    return NullOutput()\n"),
    "path.py": ("class PathFormat:\n    def __init__(self, extractor):\n"
                "        self.extension = self.realpath = self.path = ''\n"
                "        self.realdirectory = self.directory = ''\n        self.clean_segment = str\n\n"
                "    def set_directory(self, kwdict):\n        pass\n\n    def set_filename(self, kwdict):\n"
                "        pass\n\n    def build_path(self):\n        pass\n\n    def build_filename(self, kwdict):\n"
                "        return ''\n\n    def exists(self):\n        return False\n"),
    "job.py": ("from . import extractor, output\n\n\nclass Job:\n    def __init__(self, extr, parent=None):\n"
               "        self.extractor = extractor.find(extr) if isinstance(extr, str) else extr\n"
               "        self.pathfmt = None\n        self.status = 0\n{METADATA}\n"
               "    def run(self):\n        return self.status\n\n"
               "    def dispatch(self, messages):\n        return None\n\n"
               "    def _init(self):\n        pass\n\n    def handle_url(self, url, kwdict):\n        pass\n\n"
               "    def handle_directory(self, kwdict):\n        pass\n\n"
               "    def handle_queue(self, url, kwdict):\n        pass\n\n"
               "    def handle_finalize(self):\n        pass\n\n\n"
               "class DownloadJob(Job):\n    def __init__(self, url, parent=None):\n"
               "        Job.__init__(self, url, parent)\n        self.archive = None\n        self.hooks = ()\n"
               "        self.out = output.select()\n"),
    "extractor/__init__.py": ("from .common import Extractor\n\n\ndef find(url):\n"
                              "    return Extractor(url) if 'instagram.com' in url else None\n"),
    "extractor/common.py": ("class Message:\n    Directory, Url, Queue = 2, 3, 6\n\n\nclass Extractor:\n"
                            "    session = None\n    root = ''\n    subcategory = ''\n\n"
                            "    def __init__(self, url):\n        self.url = url\n\n"
                            "    def config(self, key, default=None):\n        return default\n"),
    "extractor/twitter.py": ("from .common import Extractor\n\n\nclass TwitterExtractor(Extractor):\n"
                             "    def _extract_media(self, tweet, entities, files):\n        pass\n"),
    # (v0.16: the Instagram profile helpers, gdl_compat.IG_SECTIONS)
    "extractor/instagram.py": ("from .common import Extractor\n\n\nclass InstagramAPI:\n"
                               "    def user_reels(self, handle):\n        return iter(())\n\n"
                               "    def media(self, shortcode):\n        return iter(())\n\n"
                               "    def highlights_tray(self, handle):\n        return []\n\n\n"
                               "class InstagramReelsExtractor(Extractor):\n    def posts(self):\n"
                               "        return ()\n\n\n"
                               "class InstagramHighlightsExtractor(Extractor):\n    def posts(self):\n"
                               "        return ()\n"),
    "extractor/tiktok.py": ("from .common import Extractor\n\n\nclass TiktokExtractor(Extractor):\n"
                            "    rehydration_data_cache = {}\n\n    def items(self):\n        return iter(())\n\n"
                            "    def _extract_video_urls(self, video):\n        return []\n\n"
                            "    def _extract_rehydration_data(self, url):\n        return {}\n\n"
                            "    def _extract_rehydration_data_user(self, profile_url, additional_keys=()):\n"
                            "        return {}\n\n\nclass TiktokPaginationRequest:\n"
                            "    def execute(self, extractor, url, query_parameters):\n        return True\n\n\n"
                            "class TiktokItemListRequest(TiktokPaginationRequest):\n"
                            "    def exit_early(self, extractor, url):\n        return False\n\n"
                            "    def _matches_filters(self, item, index, video, photo, audio):\n        return True\n"),
}


def make_gdl_wheel(srv, version: str, metadata_http: bool = True) -> dict:
    """gallery_dl-<version>-py3-none-any.whl of the stand-in package above, served by ``wheel_server``."""
    fn = f"gallery_dl-{version}-py3-none-any.whl"
    path = srv.dir / fn
    meta = "        self.metadata_http = None\n" if metadata_http else ""
    files = {f"gallery_dl/{name}": body.replace("{METADATA}", meta) for name, body in _FAKE_GDL.items()}
    files["gallery_dl/version.py"] = f"__version__ = {version!r}\n"
    files[f"gallery_dl-{version}.dist-info/METADATA"] = f"Metadata-Version: 2.1\nName: gallery-dl\nVersion: {version}\n"
    files[f"gallery_dl-{version}.dist-info/RECORD"] = ""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in files.items():
            z.writestr(name, text)
    data = path.read_bytes()
    return {"filename": fn, "url": srv.url(fn), "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}


@pytest.fixture
def real_gdl_updater(monkeypatch, fresh_appdata):
    monkeypatch.setattr(u, "_bundled_cache", {})
    monkeypatch.setattr(u, "_latest_cache", {})
    monkeypatch.setattr(u, "_preferred_source", None)
    monkeypatch.setattr(u, "_proxies", lambda: None)
    monkeypatch.setattr(u, "PRUNE_GRACE", 0)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    u._install_finder({})
    yield fresh_appdata
    u._install_finder({})


def test_import_test_refuses_a_gallery_dl_without_a_contract_name(real_gdl_updater, wheel_server):
    """The real import test (a child ``--import-test`` process) on a stand-in gallery-dl: with every name of the
    contract table it is installed; the next version lacks ``DownloadJob().metadata_http`` (the native download
    path reads it for every file) -> refused, current.json and the installed version unchanged."""
    info = {"gallery_dl": {"update_available": True, "current": "1.32.18"},
            "yt_dlp": {"update_available": False, "current": "x"}, "error": None}
    ex = u.extractors_dir()
    u._latest_cache["gallery_dl"] = {"version": "9.0.0", "wheel": make_gdl_wheel(wheel_server, "9.0.0"),
                                     "source": u.SOURCES[0]}
    res = u.apply_updates(None, info)
    assert res["gallery_dl"]["status"] == "updated", res
    before = u._read_record()
    assert before["gallery_dl"]["version"] == "9.0.0" and (ex / "gallery_dl-9.0.0").is_dir()
    record_bytes = u._record_path().read_bytes()

    u._latest_cache["gallery_dl"] = {"version": "9.0.1", "source": u.SOURCES[0],
                                     "wheel": make_gdl_wheel(wheel_server, "9.0.1", metadata_http=False)}
    res = u.apply_updates(None, info)
    assert res["gallery_dl"]["status"] == "failed", res
    msg = res["gallery_dl"]["message"]
    assert "metadata_http" in msg and "缺少当前版本所需的接口" in msg, msg
    assert u._record_path().read_bytes() == record_bytes, "current.json must not change"
    assert not (ex / "gallery_dl-9.0.1").exists() and (ex / "gallery_dl-9.0.0").is_dir()
    assert res["error"] and "metadata_http" in res["error"]


def test_contract_missing_only_judges_packages_with_a_table():
    assert u.contract_missing("og_fakepkg") == []
    assert u.contract_missing("gallery_dl") == [] and u.contract_missing("yt_dlp") == []


# ====================================================================== offline: yt-dlp + yt-dlp-ejs (v0.14)
# A fake PyPI on 127.0.0.1 serves yt-dlp-ejs; the yt-dlp and yt-dlp-ejs wheels are built from the packages installed
# in this venv (their METADATA rewritten where a test needs another pin), so the real import test runs on real code.
YTDLP_VER = _md.version("yt-dlp")


class _PyPI:
    """``routes`` {path: (content type, bytes)} on 127.0.0.1; ``hits`` = the paths asked for."""

    def __init__(self):
        from http.server import BaseHTTPRequestHandler

        self.routes: dict[str, tuple[str, bytes]] = {}
        self.hits: list[str] = []
        me = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):  # noqa: N802
                path = self.path.split("?")[0]
                me.hits.append(path)
                hit = me.routes.get(path)
                code, ctype, body = (200, *hit) if hit else (404, "text/plain", b"")
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def source(self, name: str = "pypi.org") -> dict:
        return {"name": name, "json": self.base + "/pypi/{pkg}/json", "files": self.base + "/files/"}

    def release(self, project: str, version: str, wheel: dict, sha: str | None = None) -> None:
        """The release JSON of ``project`` ``version`` listing ``wheel`` (served at /files/<name>)."""
        self.routes["/files/" + wheel["filename"]] = ("application/octet-stream", wheel["path"].read_bytes())
        doc = {"info": {"version": version}, "urls": [{
            "filename": wheel["filename"], "packagetype": "bdist_wheel",
            "url": self.base + "/files/" + wheel["filename"],
            "digests": {"sha256": sha or wheel["sha256"]}, "size": wheel["size"], "yanked": False}]}
        self.routes[f"/pypi/{project}/{version}/json"] = ("application/json", json.dumps(doc).encode("utf-8"))

    def stop(self):
        self.srv.shutdown()


def _installed_wheel(folder: Path, pkg: str, project: str, version: str, *, metadata: str | None = None,
                     files: dict | None = None, meta_only: bool = False) -> dict:
    """A wheel of the installed package ``pkg`` (its files, its dist-info METADATA or ``metadata``)."""
    import importlib.util

    folder.mkdir(parents=True, exist_ok=True)
    dist = _md.distribution(project)
    meta = metadata if metadata is not None else dist.read_text("METADATA")
    fn = f"{pkg}-{version}-py3-none-any.whl"
    path = folder / fn
    src = Path(importlib.util.find_spec(pkg).submodule_search_locations[0])
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        if not meta_only:
            for f in sorted(src.rglob("*")):
                name = f"{pkg}/{f.relative_to(src).as_posix()}"
                if f.is_file() and "__pycache__" not in f.parts and name not in (files or {}):
                    z.write(f, name)
        for name, text in (files or {}).items():
            z.writestr(name, text)
        z.writestr(f"{pkg}-{version}.dist-info/METADATA", meta)
        z.writestr(f"{pkg}-{version}.dist-info/RECORD", "")
    data = path.read_bytes()
    return {"filename": fn, "url": "", "sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "path": path}


def _pin(metadata: str, ejs: str | None = None, deno: str | None = None) -> str:
    """``metadata`` (a yt-dlp METADATA) with every yt-dlp-ejs pin set to ``ejs`` / every deno minimum to ``deno``."""
    import re as _re

    if ejs is not None:
        metadata = _re.sub(r"(Requires-Dist: yt-dlp-ejs==)[^;\s]+", r"\g<1>" + ejs, metadata)
    if deno is not None:
        metadata = _re.sub(r"(Requires-Dist: deno>=)[^;\s]+", r"\g<1>" + deno, metadata)
    return metadata


@pytest.fixture
def yt_updater(monkeypatch, fresh_appdata, og_tmp):
    """Real yt_dlp / yt_dlp_ejs, a fake pypi.org on 127.0.0.1 as the only source, isolated extractors dir."""
    pypi = _PyPI()
    monkeypatch.setattr(u, "SOURCES", [pypi.source()])
    monkeypatch.setattr(u, "_bundled_cache", {})
    monkeypatch.setattr(u, "_latest_cache", {})
    monkeypatch.setattr(u, "_preferred_source", None)
    monkeypatch.setattr(u, "_proxies", lambda: None)
    monkeypatch.setattr(u, "PRUNE_GRACE", 0)
    monkeypatch.setattr(u, "TIMEOUT", 5)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    u._install_finder({})
    yield {"pypi": pypi, "ex": u.extractors_dir(), "tmp": og_tmp}
    u._install_finder({})
    pypi.stop()


YT_INFO = {"yt_dlp": {"update_available": True, "current": "2026.1.1"},
           "gallery_dl": {"update_available": False, "current": "x"}, "error": None}


def _offer_yt_dlp(env: dict, wheel: dict) -> None:
    pypi = env["pypi"]
    pypi.routes["/files/" + wheel["filename"]] = ("application/octet-stream", wheel["path"].read_bytes())
    w = {k: wheel[k] for k in ("filename", "sha256", "size")}
    w["url"] = pypi.base + "/files/" + wheel["filename"]
    u._latest_cache["yt_dlp"] = {"version": YTDLP_VER, "wheel": w, "source": u.SOURCES[0]}


def test_requirements_of_the_bundled_yt_dlp():
    meta = _md.distribution("yt-dlp").read_text("METADATA")
    assert u.ejs_pin(meta) == _md.version("yt-dlp-ejs") == "0.8.0"
    # (v0.14 review core-1: its only deno lines are the optional extras - deno>=2.9.8; extra == 'deno' - which name
    # the newest deno of the day, not a need: what it needs is DenoJsRuntime.MIN_SUPPORTED_VERSION)
    assert "Requires-Dist: deno>=2.9.8; extra == 'deno'" in meta and u.deno_minimum(meta) is None
    assert u.ejs_pin("Requires-Dist: requests\n") is None and u.deno_minimum("") is None
    with pytest.raises(ValueError, match="多个"):
        u.ejs_pin("Requires-Dist: yt-dlp-ejs==0.8.0; extra == 'a'\nRequires-Dist: yt-dlp-ejs==0.9.0; extra == 'b'\n")
    with pytest.raises(ValueError, match="版本号非法"):
        u.ejs_pin("Requires-Dist: yt-dlp-ejs==../../x\n")
    assert u.deno_minimum("Requires-Dist: deno>=2.3.0\nRequires-Dist: deno (>=2.10.1) ; extra == 'x'\n") == "2.3.0"
    assert u.deno_minimum("Requires-Dist: deno>=2.10.1 ; python_version >= '3.10'\n") == "2.10.1"


@native_deps.requires_deno_ejs
def test_a_yt_dlp_update_brings_its_ejs_and_both_are_routed(yt_updater, child_env):
    env = yt_updater
    yt = _installed_wheel(env["tmp"] / "w", "yt_dlp", "yt-dlp", YTDLP_VER)
    ejs = _installed_wheel(env["tmp"] / "w", "yt_dlp_ejs", "yt-dlp-ejs", "0.8.0")
    env["pypi"].release("yt-dlp-ejs", "0.8.0", ejs)
    _offer_yt_dlp(env, yt)
    res = u.apply_updates(None, dict(YT_INFO))
    assert res["yt_dlp"]["status"] == "updated", res
    assert "yt-dlp-ejs 0.8.0" in res["yt_dlp"]["message"]
    rec = u._read_record()["yt_dlp"]
    assert rec["dir"] == f"yt_dlp-{YTDLP_VER}-ejs0.8.0" and rec["ejs"] == "0.8.0"
    assert rec["ejs_digest_source"] == "pypi.org"
    d = env["ex"] / rec["dir"]
    assert (d / "yt_dlp" / "__init__.py").is_file() and (d / "yt_dlp_ejs" / "yt" / "solver" / "core.min.js").is_file()
    assert "/pypi/yt-dlp-ejs/0.8.0/json" in env["pypi"].hits
    assert not list((env["ex"] / "tmp").iterdir()), "both downloaded wheels are removed"
    code = ("import sys\nfrom cozone.core import updater as u\nu.bootstrap()\n"
            "import yt_dlp, yt_dlp_ejs\nex = str(u.extractors_dir())\n"
            "assert yt_dlp.__file__.startswith(ex) and yt_dlp_ejs.__file__.startswith(ex), (yt_dlp.__file__, "
            "yt_dlp_ejs.__file__)\nprint('ROUTED', sorted(u.active_dirs()))\n")
    p = subprocess.run([sys.executable, "-X", "utf8", "-c", code], cwd=str(ROOT),
                       env=child_env(env["ex"].parent.parent), capture_output=True, text=True, encoding="utf-8",
                       timeout=120)
    assert p.returncode == 0 and "ROUTED ['yt_dlp', 'yt_dlp_ejs']" in p.stdout, p.stdout + p.stderr


@pytest.mark.parametrize("how", ["missing", "bad_sha"])
def test_a_yt_dlp_update_without_its_ejs_is_refused(yt_updater, how):
    env = yt_updater
    yt = _installed_wheel(env["tmp"] / "w", "yt_dlp", "yt-dlp", YTDLP_VER, meta_only=True)
    if how == "bad_sha":
        ejs = _installed_wheel(env["tmp"] / "w", "yt_dlp_ejs", "yt-dlp-ejs", "0.8.0")
        env["pypi"].release("yt-dlp-ejs", "0.8.0", ejs, sha="0" * 64)
    _offer_yt_dlp(env, yt)
    res = u.apply_updates(None, dict(YT_INFO))
    msg = res["yt_dlp"]["message"]
    assert res["yt_dlp"]["status"] == "failed" and "暂不更新 yt-dlp" in msg and "yt-dlp-ejs 0.8.0" in msg, res
    assert ("无法获取" in msg) if how == "missing" else ("sha256" in msg)
    assert not u._read_record() and sorted(p.name for p in env["ex"].iterdir()) == ["tmp"]
    assert not list((env["ex"] / "tmp").iterdir())


def _jsruntime_with(minimum: tuple) -> str:
    """The bundled yt-dlp's ``utils/_jsruntime.py`` with ``DenoJsRuntime.MIN_SUPPORTED_VERSION`` set to ``minimum``."""
    import re as _re

    import yt_dlp.utils._jsruntime as jsr

    src = Path(jsr.__file__).read_text("utf-8")
    head, sep, rest = src.partition("class DenoJsRuntime")
    rest = _re.sub(r"MIN_SUPPORTED_VERSION = \([^)]*\)", f"MIN_SUPPORTED_VERSION = {tuple(minimum)!r}", rest, count=1)
    return head + sep + rest


def test_the_deno_minimum_of_a_wheel_is_read_without_running_it(og_tmp):
    """v0.14 review core-1: ``DenoJsRuntime.MIN_SUPPORTED_VERSION`` of the downloaded wheel (not the other runtimes'),
    statically; a wheel without that file (or another class layout) tells nothing."""
    w = _installed_wheel(og_tmp / "w", "yt_dlp", "yt-dlp", YTDLP_VER, meta_only=True,
                         files={"yt_dlp/utils/_jsruntime.py": _jsruntime_with((2, 10, 0))})
    assert u.wheel_deno_minimum(w["path"]) == "2.10.0"
    real = _installed_wheel(og_tmp / "r", "yt_dlp", "yt-dlp", YTDLP_VER, meta_only=True,
                            files={"yt_dlp/utils/_jsruntime.py": _jsruntime_with((2, 3, 0))})
    assert u.wheel_deno_minimum(real["path"]) == "2.3.0"
    none = _installed_wheel(og_tmp / "n", "yt_dlp", "yt-dlp", YTDLP_VER, meta_only=True)
    assert u.wheel_deno_minimum(none["path"]) is None
    odd = _installed_wheel(og_tmp / "o", "yt_dlp", "yt-dlp", YTDLP_VER, meta_only=True,
                           files={"yt_dlp/utils/_jsruntime.py":
                                  "class DenoJsRuntime:\n    MIN_SUPPORTED_VERSION = f()\n"})
    assert u.wheel_deno_minimum(odd["path"]) is None


@native_deps.requires_deno_ejs
def test_a_newer_deno_in_an_optional_extra_does_not_refuse_the_update(yt_updater, monkeypatch):
    """v0.14 review core-1: the next yt-dlp moving only its ``deno`` extra to the newest deno of its day (as
    2026.10.26 did) installs through the real import test - it was refused for every platform."""
    env = yt_updater
    monkeypatch.setattr(u, "bundled_deno_version", lambda: "2.9.8")
    meta = _pin(_md.distribution("yt-dlp").read_text("METADATA"), deno="2.10.0")
    assert "Requires-Dist: deno>=2.10.0; extra == 'deno'" in meta
    yt = _installed_wheel(env["tmp"] / "w", "yt_dlp", "yt-dlp", YTDLP_VER, metadata=meta)
    ejs = _installed_wheel(env["tmp"] / "w", "yt_dlp_ejs", "yt-dlp-ejs", "0.8.0")
    env["pypi"].release("yt-dlp-ejs", "0.8.0", ejs)
    _offer_yt_dlp(env, yt)
    res = u.apply_updates(None, dict(YT_INFO))
    assert res["yt_dlp"]["status"] == "updated", res


def test_a_yt_dlp_whose_runtime_needs_a_newer_deno_is_refused_before_anything_else(yt_updater, monkeypatch):
    env = yt_updater
    monkeypatch.setattr(u, "bundled_deno_version", lambda: "2.9.8")
    _offer_yt_dlp(env, _installed_wheel(env["tmp"] / "w", "yt_dlp", "yt-dlp", YTDLP_VER, meta_only=True,
                                        files={"yt_dlp/utils/_jsruntime.py": _jsruntime_with((2, 10, 0))}))
    hits = len(env["pypi"].hits)
    res = u.apply_updates(None, dict(YT_INFO))
    assert res["yt_dlp"]["status"] == "failed", res
    assert res["yt_dlp"]["message"] == (f"新版 yt-dlp {YTDLP_VER} 需要 deno ≥ 2.10.0，内置的是 2.9.8：暂不更新 yt-dlp，"
                                        "继续使用当前版本")
    assert not any("yt-dlp-ejs" in h for h in env["pypi"].hits[hits:]), "no ejs request"
    assert not u._read_record()
    # (v0.14 review core-1: refused for good with this OmniGrab - no longer offered; the note says why)
    monkeypatch.setattr(u, "active_versions", lambda: {"yt_dlp": ("2026.1.1", "bundled"),
                                                       "gallery_dl": ("1.0", "bundled")})
    item = u.refresh_cached({"yt_dlp": {"latest": YTDLP_VER, "current": "2026.1.1"}})["yt_dlp"]
    assert item["update_available"] is False and "需要 deno ≥ 2.10.0" in item["note"]
    item = u.refresh_cached({"yt_dlp": {"latest": "2099.1.1", "current": "2026.1.1"}})["yt_dlp"]
    assert item["update_available"] is True, "a newer version is offered again"
    monkeypatch.setattr(u, "bundled_deno_version", lambda: "2.10.0")
    item = u.refresh_cached({"yt_dlp": {"latest": YTDLP_VER, "current": "2026.1.1"}})["yt_dlp"]
    assert item["update_available"] is True, "... and so is the same one with another deno"


@native_deps.requires_deno_ejs
def test_the_import_test_refuses_an_ejs_of_another_major_minor(yt_updater):
    """yt-dlp accepts only scripts of its own ejs major.minor (vendor._info.VERSION 0.8.0): a pin on 0.9.0 installs, the
    import test refuses the pair and everything is rolled back."""
    env = yt_updater
    meta = _pin(_md.distribution("yt-dlp").read_text("METADATA"), ejs="0.9.0")
    yt = _installed_wheel(env["tmp"] / "w", "yt_dlp", "yt-dlp", YTDLP_VER, metadata=meta)
    ver = ("__version__ = version = '0.9.0'\n__version_tuple__ = version_tuple = (0, 9, 0)\n"
           "__commit_id__ = commit_id = None\n")
    ejs_meta = _md.distribution("yt-dlp-ejs").read_text("METADATA").replace("Version: 0.8.0", "Version: 0.9.0")
    ejs = _installed_wheel(env["tmp"] / "w", "yt_dlp_ejs", "yt-dlp-ejs", "0.9.0", metadata=ejs_meta,
                           files={"yt_dlp_ejs/_version.py": ver})
    env["pypi"].release("yt-dlp-ejs", "0.9.0", ejs)
    _offer_yt_dlp(env, yt)
    res = u.apply_updates(None, dict(YT_INFO))
    msg = res["yt_dlp"]["message"]
    assert res["yt_dlp"]["status"] == "failed" and "导入测试失败" in msg and "不配套" in msg, res
    assert not u._read_record() and sorted(p.name for p in env["ex"].iterdir()) == ["tmp"]


def test_the_ejs_digest_comes_from_pypi_when_a_mirror_answered(yt_updater, monkeypatch):
    env = yt_updater
    mirror = _PyPI()
    try:
        ejs = _installed_wheel(env["tmp"] / "w", "yt_dlp_ejs", "yt-dlp-ejs", "0.8.0", meta_only=True)
        env["pypi"].release("yt-dlp-ejs", "0.8.0", ejs)
        mirror.release("yt-dlp-ejs", "0.8.0", ejs, sha="0" * 64)
        monkeypatch.setattr(u, "SOURCES", [env["pypi"].source(), mirror.source("mirror.test")])
        monkeypatch.setattr(u, "_preferred_source", 1)
        got = u.companion_wheel(u.EJS, "0.8.0")
        assert got["source"]["name"] == "mirror.test"
        assert got["wheel"]["sha256"] == ejs["sha256"] and got["wheel"]["digest_source"] == "pypi.org"
        doc = json.loads(env["pypi"].routes["/pypi/yt-dlp-ejs/0.8.0/json"][1])
        doc["urls"][0]["filename"] = "yt_dlp_ejs-0.8.0-py2.py3-none-any.whl"   # pypi.org lists another file only
        env["pypi"].routes["/pypi/yt-dlp-ejs/0.8.0/json"] = ("application/json", json.dumps(doc).encode("utf-8"))
        with pytest.raises(ValueError, match="未列出"):
            u.companion_wheel(u.EJS, "0.8.0")
    finally:
        mirror.stop()


def test_a_mirror_ejs_that_pypi_has_no_release_of_is_refused(yt_updater, monkeypatch):
    """pypi.org answering without that release refuses the mirror's file, as a file it does not list does; only a
    pypi.org that gives no answer (an error) leaves the mirror's sha256, as for gallery-dl / yt-dlp themselves."""
    env = yt_updater
    mirror, broken = _PyPI(), _PyPI()
    try:
        ejs = _installed_wheel(env["tmp"] / "w", "yt_dlp_ejs", "yt-dlp-ejs", "0.8.0", meta_only=True)
        mirror.release("yt-dlp-ejs", "0.8.0", ejs)
        doc = {"info": {"version": "0.7.0"}, "urls": [], "releases": {"0.7.0": []}}
        env["pypi"].routes["/pypi/yt-dlp-ejs/json"] = ("application/json", json.dumps(doc).encode("utf-8"))
        monkeypatch.setattr(u, "SOURCES", [env["pypi"].source(), mirror.source("mirror.test")])
        monkeypatch.setattr(u, "_preferred_source", 1)
        with pytest.raises(ValueError, match="pypi.org 没有 yt-dlp-ejs 0.8.0"):
            u.companion_wheel(u.EJS, "0.8.0")
        monkeypatch.setattr(u, "SOURCES", [broken.source(), mirror.source("mirror.test")])   # (404 for everything)
        monkeypatch.setattr(u, "_preferred_source", 1)
        got = u.companion_wheel(u.EJS, "0.8.0")
        assert got["source"]["name"] == got["wheel"]["digest_source"] == "mirror.test"
        assert got["wheel"]["sha256"] == ejs["sha256"]
    finally:
        mirror.stop()
        broken.stop()


def test_a_v013_yt_dlp_without_its_ejs_counts_as_an_update(yt_updater, monkeypatch):
    """An updated yt-dlp installed by v0.13 (no ejs beside it) whose pin is not the bundled ejs: the next check offers
    the latest version (also when it is the same) so its pair comes with it; with the bundled pin nothing changes."""
    env = yt_updater
    d = env["ex"] / f"yt_dlp-{YTDLP_VER}"
    (d / "yt_dlp").mkdir(parents=True)
    (d / "yt_dlp" / "__init__.py").write_text("", "utf-8")
    (d / "yt_dlp" / "version.py").write_text(f"__version__ = {YTDLP_VER!r}\n", "utf-8")
    info_dir = d / f"yt_dlp-{YTDLP_VER}.dist-info"
    info_dir.mkdir()
    meta = _md.distribution("yt-dlp").read_text("METADATA")
    (info_dir / "METADATA").write_text(_pin(meta, ejs="0.9.1"), "utf-8")
    u._write_record({"yt_dlp": {"version": YTDLP_VER, "dir": d.name, "status": "ok", "previous": None}})
    item = {"current": YTDLP_VER, "latest": YTDLP_VER, "update_available": False}
    got = u.refresh_cached({"yt_dlp": dict(item), "error": None})["yt_dlp"]
    assert got["update_available"] is True and "0.9.1" in got["note"], got
    (info_dir / "METADATA").write_text(meta, "utf-8")                    # pins the bundled 0.8.0
    got = u.refresh_cached({"yt_dlp": dict(item), "error": None})["yt_dlp"]
    assert got["update_available"] is False and "note" not in got
    rec = u._read_record()
    rec["yt_dlp"]["ejs"] = "0.9.1"                                         # installed with its pair (v0.14)
    (info_dir / "METADATA").write_text(_pin(meta, ejs="0.9.1"), "utf-8")
    u._write_record(rec)
    assert u.refresh_cached({"yt_dlp": dict(item), "error": None})["yt_dlp"]["update_available"] is False


def test_the_solver_selftest_names_are_in_the_import_test_table(monkeypatch):
    """The private yt-dlp names js_selftest / ejs_pairing / deno_gate use are checked like the engines' own: a yt-dlp
    without one of them is refused with that name, not with a solver error later."""
    from yt_dlp.extractor.youtube.jsc._builtin import ejs

    from cozone.engines import gdl_compat

    table = gdl_compat.TABLES["yt_dlp"]
    for mod, names in gdl_compat.JS_SELFTEST.items():
        assert set(names) <= set(table[mod]), mod
    assert u.contract_missing("yt_dlp") == []
    monkeypatch.delattr(ejs.EJSBaseJCP, "_construct_stdin")
    assert u.contract_missing("yt_dlp") == ["yt_dlp.extractor.youtube.jsc._builtin.ejs.EJSBaseJCP._construct_stdin"]


def test_the_solver_runs_director_is_checked_without_the_youtube_engines_list():
    """js_selftest starts yt-dlp's jsc director, which the YouTube engine itself does not use: JS_SELFTEST names it,
    so the import test still checks it when the engine's own list (yt_compat.NAMES) no longer has it."""
    from cozone.engines import gdl_compat, yt_compat

    director = "yt_dlp.extractor.youtube.jsc._director"
    engine_only = {m: n for m, n in yt_compat.NAMES.items() if m != director}
    table = gdl_compat._merged(gdl_compat.YT_DLP, engine_only, gdl_compat.JS_SELFTEST)
    assert "initialize_jsc_director" in table.get(director, ())


def test_the_deno_gate_of_the_import_test(monkeypatch):
    """A yt-dlp whose ``DenoJsRuntime.MIN_SUPPORTED_VERSION`` is above the bundled deno is refused; the bundled deno
    passes the bundled yt-dlp; without a bundled deno (a source run without the wheel) there is nothing to check."""
    from yt_dlp.utils._jsruntime import DenoJsRuntime

    monkeypatch.setattr(u, "bundled_deno_version", lambda: "2.9.8")
    u.deno_gate()
    monkeypatch.setattr(DenoJsRuntime, "MIN_SUPPORTED_VERSION", (2, 10, 0))
    with pytest.raises(ImportError, match="需要 deno ≥ 2.10.0，内置的是 2.9.8"):
        u.deno_gate()
    monkeypatch.setattr(u, "bundled_deno_version", lambda: "")
    u.deno_gate()


@native_deps.requires_deno_ejs
def test_a_broken_ejs_marks_its_yt_dlp_record_bad(yt_updater, child_env):
    """An installed yt-dlp-ejs that fails to import marks its owner's record bad (new processes use the bundled pair);
    the process itself goes on with the bundled yt-dlp-ejs."""
    env = yt_updater
    d = env["ex"] / f"yt_dlp-{YTDLP_VER}-ejs0.8.0"
    (d / "yt_dlp").mkdir(parents=True)
    (d / "yt_dlp" / "__init__.py").write_text("", "utf-8")
    (d / "yt_dlp_ejs").mkdir()
    (d / "yt_dlp_ejs" / "__init__.py").write_text("raise RuntimeError('og broken ejs')\n", "utf-8")
    u._write_record({"yt_dlp": {"version": YTDLP_VER, "dir": d.name, "status": "ok", "previous": None,
                                "ejs": "0.8.0"}})
    code = ("from cozone.core import updater as u\nu.bootstrap()\nimport yt_dlp_ejs\n"
            "print('EJS', yt_dlp_ejs.__file__)\n")
    p = subprocess.run([sys.executable, "-X", "utf8", "-c", code], cwd=str(ROOT),
                       env=child_env(env["ex"].parent.parent), capture_output=True, text=True, encoding="utf-8",
                       timeout=120)
    assert p.returncode == 0 and "EJS " in p.stdout, p.stdout + p.stderr
    assert str(env["ex"]) not in p.stdout, "the bundled yt-dlp-ejs took over"
    rec = u._read_record()["yt_dlp"]
    assert rec["status"] == "bad" and "og broken ejs" in rec["error"], rec


@native_deps.requires_deno_ejs
def test_an_ejs_whose_solver_does_not_run_is_refused(yt_updater):
    """The solver run is the import test's only check of the scripts themselves: a yt-dlp-ejs of the pinned version
    whose lib script is broken (yt-dlp refuses its hash; deno's npm variant is not there offline) refuses the pair."""
    env = yt_updater
    yt = _installed_wheel(env["tmp"] / "w", "yt_dlp", "yt-dlp", YTDLP_VER)
    ejs = _installed_wheel(env["tmp"] / "w", "yt_dlp_ejs", "yt-dlp-ejs", "0.8.0",
                           files={"yt_dlp_ejs/yt/solver/lib.min.js": "// broken\n"})
    env["pypi"].release("yt-dlp-ejs", "0.8.0", ejs)
    _offer_yt_dlp(env, yt)
    res = u.apply_updates(None, dict(YT_INFO))
    msg = res["yt_dlp"]["message"]
    assert res["yt_dlp"]["status"] == "failed" and "导入测试失败" in msg and "解题器自检失败" in msg, res
    assert not u._read_record() and sorted(p.name for p in env["ex"].iterdir()) == ["tmp"]


# ====================================================================== network: the real packages
@pytest.fixture
def real_updater(monkeypatch, fresh_appdata):
    """Real gallery_dl / yt_dlp, module caches reset, isolated extractors dir."""
    monkeypatch.setattr(u, "_bundled_cache", {})
    monkeypatch.setattr(u, "_latest_cache", {})
    monkeypatch.setattr(u, "_preferred_source", None)
    monkeypatch.setattr(u, "SOURCES", [dict(s) for s in u.SOURCES])
    # restore_bundled() keeps a directory that was active less than PRUNE_GRACE ago (a worker may
    # still import from it); the network tests assert the directory is gone right away
    monkeypatch.setattr(u, "PRUNE_GRACE", 0)
    u._install_finder({})
    yield fresh_appdata
    u._install_finder({})


@pytest.mark.network
def test_net_check_and_mirror_fallback(real_updater):
    print("bundled:", {p: u.bundled_version(p) for p in u.PACKAGES})
    print("active :", u.active_versions())
    t = time.time()
    info = u.check()
    print(f"check() {time.time() - t:.1f}s ->", json.dumps(info, ensure_ascii=False))
    assert info["gallery_dl"]["latest"] and info["yt_dlp"]["latest"], info
    assert info["gallery_dl"]["current"] == u.bundled_version("gallery_dl")
    for pkg in u.PACKAGES:
        assert pkg in u._latest_cache and u._latest_cache[pkg]["wheel"]["filename"].endswith("py3-none-any.whl")

    # mirror fallback: break pypi.org, expect a mirror to answer with the same latest version
    u.SOURCES[0]["json"] = "https://pypi.invalid/pypi/{pkg}/json"
    u._preferred_source = None
    t = time.time()
    info2 = u.check()
    print(f"fallback check() {time.time() - t:.1f}s mirror={info2['yt_dlp'].get('mirror')} "
          f"latest={info2['yt_dlp']['latest']} err={info2['error']}")
    assert info2["yt_dlp"]["mirror"] != "pypi.org" and info2["yt_dlp"]["latest"] == info["yt_dlp"]["latest"]


@pytest.mark.network
def test_net_background_check_stamp_and_cache(real_updater):
    got = []
    u.start_background_check(got.append).join(60)
    assert got and os.path.exists(u._stamp_path()), "stamp not written"
    st = json.loads(Path(u._stamp_path()).read_text("utf-8"))
    assert time.time() - st["ts"] < 60
    assert got[0]["yt_dlp"]["latest"]
    # second call must be served from the cache (no network): poison all sources
    for s in u.SOURCES:
        s["json"] = "https://pypi.invalid/{pkg}"
    got2 = []
    t = time.time()
    u.start_background_check(got2.append).join(60)
    assert got2 and got2[0]["yt_dlp"]["latest"] == got[0]["yt_dlp"]["latest"] and time.time() - t < 3, "cache not used"


@pytest.mark.network
def test_net_apply_real_gallery_dl_then_fresh_process_uses_it(real_updater, og_tmp, child_env):
    """Real apply_updates for gallery-dl (yt-dlp left alone), then a fresh interpreter: bootstrap()
    routes the import into extractors_dir, and the --cli path (= worker code path) uses that copy."""
    info = u.check()
    assert not info["error"] or info["gallery_dl"]["latest"], info
    if not info["gallery_dl"]["update_available"]:
        pytest.skip(f"bundled gallery-dl {info['gallery_dl']['current']} is already the latest release")
    info["yt_dlp"]["update_available"] = False
    latest = info["gallery_dl"]["latest"]
    steps = []

    def cb(p, m):
        steps.append((p, m))
        if "MB" not in m:
            print(f"  [{p:3d}%] {m}")

    t = time.time()
    res = u.apply_updates(cb, info)
    print(f"apply {time.time() - t:.1f}s ->", json.dumps(res, ensure_ascii=False))
    assert res["gallery_dl"]["status"] == "updated" and res["yt_dlp"]["status"] == "up_to_date", res
    rec = u._read_record()
    assert rec["gallery_dl"]["status"] == "ok" and rec["gallery_dl"]["version"] == latest
    assert (u.extractors_dir() / rec["gallery_dl"]["dir"] / "gallery_dl" / "__init__.py").exists()
    assert not list((u.extractors_dir() / "tmp").glob("*.whl"))
    assert u.active_versions()["gallery_dl"] == (latest, u.UPDATED)
    assert u.bundled_version("gallery_dl") != latest

    env = child_env(real_updater.parent)
    code = (
        "import sys; assert 'gallery_dl' not in sys.modules\n"
        "from cozone.core import updater as u\n"
        "u.bootstrap()\n"
        "import gallery_dl, gallery_dl.extractor.instagram, yt_dlp\n"
        "ex = str(u.extractors_dir())\n"
        "assert gallery_dl.__file__.startswith(ex), gallery_dl.__file__\n"
        "assert gallery_dl.extractor.instagram.__file__.startswith(ex)\n"
        "assert not yt_dlp.__file__.startswith(ex), yt_dlp.__file__\n"
        "print('CHILD', gallery_dl.version.__version__, u.bundled_version('gallery_dl'))\n"
    )
    p = subprocess.run([sys.executable, "-X", "utf8", "-c", code], cwd=str(ROOT), env=env, capture_output=True,
                       text=True, encoding="utf-8", timeout=120)
    print(p.stdout, p.stderr)
    assert p.returncode == 0 and f"CHILD {latest} {u.bundled_version('gallery_dl')}" in p.stdout

    # __main__.main() --cli (dead proxy: rc 1 is expected) must still import the updated copy
    out = og_tmp / "dl"
    code = (
        "import sys\n"
        "from cozone.__main__ import main\n"
        f"sys.argv = ['cozone', '--cli', 'https://x.com/jack/status/20', '--out', {str(out)!r}, '--max', '1', "
        "'--proxy', 'http://127.0.0.1:1']\n"
        "rc = main()\n"
        "import gallery_dl\n"
        "from cozone.core import updater as u\n"
        "assert str(u.extractors_dir()) in gallery_dl.__file__, gallery_dl.__file__\n"
        "print('MAIN', rc, gallery_dl.version.__version__)\n"
    )
    p = subprocess.run([sys.executable, "-X", "utf8", "-c", code], cwd=str(ROOT), env=env, capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=300)
    print(p.stdout[-2000:], p.stderr[-2000:])
    assert p.returncode == 0 and f"MAIN 1 {latest}" in p.stdout, p.stdout

    u.restore_bundled()
    assert u.active_versions()["gallery_dl"][1] == u.BUILTIN and not list(u.extractors_dir().glob("gallery_dl-*"))


@pytest.mark.network
def test_net_update_dialog_check(run_gui_script):
    run_gui_script("update_dialog_check.py", "DIALOG CHECK OK", timeout=180)


@pytest.mark.network
def test_net_update_dialog_apply_and_restore(run_gui_script):
    run_gui_script("update_dialog_apply.py", "DIALOG APPLY + RESTORE OK", timeout=600)
