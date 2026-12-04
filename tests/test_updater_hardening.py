"""core.updater hardening (audit security.md U-1 / U-2, core.md D1 / D2).

* metadata ``version`` / ``filename`` are validated before they reach a path: a hostile mirror
  cannot steer ``rmtree`` / the unpack target outside ``extractors_dir`` (``_unpack`` guard)
* when a mirror answered the version check, the sha256 of the wheel is taken from pypi.org when
  it is reachable; otherwise the mirror's digest is used with a logged note; a file pypi.org does
  not list is refused
* ``apply_updates`` is mutually exclusive process-wide: a concurrent caller gets ``busy``
* ``_prune`` keeps directories that were active less than ``PRUNE_GRACE`` ago (a running worker
  may still import from them); ``restore_bundled`` / the next check finish the clean-up

Offline: a fake package ``og_fakepkg`` (``updater.PACKAGES`` patched) and local HTTP servers.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import logging
import os
import sys
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from cozone.core import updater as u

PKG = "og_fakepkg"
HOUR = 3600


# ====================================================================== helpers / fixtures
def _write_pkg(root: Path, version: str, *, body: str = "") -> Path:
    d = root / PKG
    d.mkdir(parents=True, exist_ok=True)
    (d / "__init__.py").write_text(body or "from .version import __version__\nBUNDLED = False\n", "utf-8")
    (d / "version.py").write_text(f"__version__ = {version!r}\n", "utf-8")
    (d / "utils.py").write_text("VALUE = 1\n", "utf-8")
    return d


def make_wheel(folder: Path, version: str) -> dict:
    folder.mkdir(parents=True, exist_ok=True)
    fn = f"{PKG}-{version}-py3-none-any.whl"
    path = folder / fn
    files = {
        f"{PKG}/__init__.py": "from .version import __version__\nBUNDLED = False\n",
        f"{PKG}/version.py": f"__version__ = {version!r}\n",
        f"{PKG}/utils.py": "VALUE = 1\n",
        f"{PKG}-{version}.dist-info/METADATA": f"Metadata-Version: 2.1\nName: og-fakepkg\nVersion: {version}\n",
        f"{PKG}-{version}.dist-info/RECORD": "",
    }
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
    """updater works on og_fakepkg; a 'bundled' 1.0.0 copy lives on sys.path; the import test is a no-op."""
    bundled_root = og_tmp / "bundled"
    _write_pkg(bundled_root, "1.0.0", body="from .version import __version__\nBUNDLED = True\n")
    monkeypatch.syspath_prepend(str(bundled_root))
    monkeypatch.setattr(u, "PACKAGES", {PKG: "og-fakepkg"})
    monkeypatch.setattr(u, "LABELS", {PKG: "og-fakepkg"})
    monkeypatch.setattr(u, "_bundled_cache", {})
    monkeypatch.setattr(u, "_latest_cache", {})
    monkeypatch.setattr(u, "_preferred_source", None)
    monkeypatch.setattr(u, "_proxies", lambda: None)
    monkeypatch.setattr(u, "_run_import_test", lambda pkg, d, version: None)
    monkeypatch.setattr(u, "TIMEOUT", 3)
    _purge_modules()
    u._install_finder({})
    yield {"bundled": bundled_root, "appdata": fresh_appdata, "tmp": og_tmp, "ex": u.extractors_dir()}
    _purge_modules()
    u._install_finder({})


class _Server:
    """Serves ``routes`` {path: (content-type, bytes)}; anything else is 404."""

    def __init__(self):
        self.routes: dict[str, tuple[str, bytes]] = {}
        routes = self.routes

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                hit = routes.get(self.path.split("?")[0])
                if hit is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                ctype, body = hit
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.port = self.srv.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"

    def json(self, path: str, obj) -> None:
        self.routes[path] = ("application/json", json.dumps(obj).encode("utf-8"))

    def file(self, path: str, data: bytes) -> None:
        self.routes[path] = ("application/octet-stream", data)

    def source(self, name: str) -> dict:
        return {"name": name, "json": self.base + "/pypi/{pkg}/json", "files": self.base + "/files/"}

    def stop(self):
        self.srv.shutdown()


def _pypi_json(version: str, wheel: dict, url: str, sha: str | None = None, filename: str | None = None) -> dict:
    return {"info": {"version": version},
            "urls": [{"filename": filename or wheel["filename"], "packagetype": "bdist_wheel", "url": url,
                      "digests": {"sha256": sha or wheel["sha256"]}, "size": wheel["size"], "yanked": False}]}


@pytest.fixture
def two_sources(monkeypatch, og_tmp):
    """SOURCES = [fake pypi.org, fake mirror].  Both list the same 2.0.0 wheel (served by the
    mirror); the mirror's digest is WRONG, pypi.org's is right."""
    w = make_wheel(og_tmp / "wheels", "2.0.0")
    pypi, mirror = _Server(), _Server()
    wheel_url = mirror.base + "/files/" + w["filename"]
    mirror.file("/files/" + w["filename"], w["path"].read_bytes())
    pypi.json("/pypi/og-fakepkg/json", _pypi_json("2.0.0", w, wheel_url))
    mirror.json("/pypi/og-fakepkg/json", _pypi_json("2.0.0", w, wheel_url, sha="0" * 64))
    monkeypatch.setattr(u, "SOURCES", [pypi.source("pypi.org"), mirror.source("mirror.test")])
    yield {"pypi": pypi, "mirror": mirror, "wheel": w, "url": wheel_url}
    pypi.stop()
    mirror.stop()


INFO = {PKG: {"update_available": True, "current": "1.0.0"}, "error": None}


def _cached(version: str, wheel: dict, source: dict | None = None) -> dict:
    return {"version": version, "wheel": {k: wheel[k] for k in ("filename", "url", "sha256", "size")},
            "source": source or u.SOURCES[0]}


# ====================================================================== metadata -> path validation
def test_valid_version_and_wheel_name():
    for v in ("1.32.19", "2026.10.26", "2026.9.27.232945.dev0", "1.0rc1", "1.0+local.3", "1!2.0", "3.0.post1"):
        assert u._valid_version(v), v
    for v in ("", None, "9999.0/../../x", "1\\2", "1..2", "v1.0", "../1", "1.0 ", " 1.0", "1.0\n", "x" * 70):
        assert not u._valid_version(v), repr(v)
    assert u._safe_wheel_name("x-1.0-py3-none-any.whl") == "x-1.0-py3-none-any.whl"
    assert u._safe_wheel_name("../../evil-py3-none-any.whl") == "evil-py3-none-any.whl"
    assert u._safe_wheel_name("..\\..\\evil-py3-none-any.whl") == "evil-py3-none-any.whl"
    for bad in ("", "evil.exe", "..", "a b.whl", ".whl", "x/y", "x.whl/", "é.whl"):
        with pytest.raises(ValueError, match="文件名非法"):
            u._safe_wheel_name(bad)


def test_is_inside_and_unpack_guard(fake_pkg, og_tmp):
    ex = fake_pkg["ex"]
    assert u._is_inside(ex, ex / f"{PKG}-2.0.0")
    assert u._is_inside(ex, ex / "a" / "b")
    assert not u._is_inside(ex, ex), "the base itself is never a target"
    assert not u._is_inside(ex, ex.parent)
    assert not u._is_inside(ex, ex / ".." / "x")
    assert not u._is_inside(ex, ex / f"{PKG}-9999.0" / ".." / ".." / "x")
    assert not u._is_inside(ex, og_tmp / "elsewhere")
    assert not u._is_inside(ex, "Z:\\nowhere") and not u._is_inside(ex, "")

    w = make_wheel(og_tmp / "w", "2.0.0")
    outside = og_tmp / "outside" / f"{PKG}-2.0.0"
    outside.mkdir(parents=True)
    (outside / "keep.txt").write_text("x", "utf-8")
    with pytest.raises(ValueError, match="不在 extractors 目录内"):
        u._unpack(w["path"], outside, PKG, base=ex)
    assert (outside / "keep.txt").exists(), "the guard must fire before rmtree"
    with pytest.raises(ValueError, match="不在 extractors 目录内"):
        u._unpack(w["path"], ex, PKG, base=ex)
    u._unpack(w["path"], ex / f"{PKG}-2.0.0", PKG, base=ex)          # inside: fine
    assert u._pkg_dir_ok(ex / f"{PKG}-2.0.0", PKG)


def _ejs_pair_dirs(root: Path) -> tuple[Path, Path]:
    d, other = root / "yt_dlp-2026.10.26-ejs0.8.1", root / "yt_dlp-2026.10.26-ejs0.8.10"
    for p in (d, other):
        (p / u.EJS).mkdir(parents=True)
        (p / u.EJS / "__init__.py").write_text("", "utf-8")
    return d, other


def test_inside_dir_compares_whole_path_parts(og_tmp):
    """The import test's 'resolved inside the folder under test' check: a file of ``…-ejs0.8.10`` is not inside
    ``…-ejs0.8.1`` (a plain string prefix said it was)."""
    d, other = _ejs_pair_dirs(og_tmp / "extractors")
    assert u._inside_dir(d / u.EJS / "__init__.py", d)
    assert u._inside_dir(str(d / u.EJS / "__init__.py").upper(), str(d) + os.sep)
    assert not u._inside_dir(other / u.EJS / "__init__.py", d)
    assert not u._inside_dir(other, d) and not u._inside_dir(d, d)
    assert not u._inside_dir("", d) and not u._inside_dir(None, d) and not u._inside_dir("Z:\\x\\y.py", d)


def test_ejs_pairing_refuses_an_ejs_from_a_folder_that_only_shares_the_prefix(og_tmp, monkeypatch):
    pytest.importorskip("yt_dlp.extractor.youtube.jsc._builtin.vendor._info")
    from yt_dlp.extractor.youtube.jsc._builtin.vendor import _info as vendor

    d, other = _ejs_pair_dirs(og_tmp / "extractors")
    fake = type(sys)("yt_dlp_ejs")
    fake.version, fake.__file__ = str(vendor.VERSION), str(other / u.EJS / "__init__.py")
    real = importlib.import_module
    monkeypatch.setattr(u.importlib, "import_module", lambda name, *a: fake if name == u.EJS else real(name, *a))
    with pytest.raises(ImportError, match="resolved to"):
        u.ejs_pairing(str(d))
    fake.__file__ = str(d / u.EJS / "__init__.py")
    assert u.ejs_pairing(str(d)) == str(vendor.VERSION)


def test_hostile_version_in_cache_is_rejected_before_any_path_is_touched(fake_pkg, og_tmp, two_sources):
    ex = fake_pkg["ex"]
    w = two_sources["wheel"]
    victim = ex.parent / "x"                                           # where "9999.0/../../x" would land
    victim.mkdir()
    (victim / "precious.txt").write_text("do not delete", "utf-8")
    for bad in ("9999.0/../../x", "9999.0\\..\\..\\x", "9999.0/../x", "1..2"):
        u._latest_cache[PKG] = _cached(bad, dict(w, url=two_sources["url"]))
        res = u.apply_updates(None, INFO)
        assert res[PKG]["status"] == "failed" and "版本号非法" in res[PKG]["message"], res
        assert res["error"] and "版本号非法" in res["error"]
    assert (victim / "precious.txt").read_text("utf-8") == "do not delete"
    assert not u._read_record(), "nothing may be recorded"
    assert sorted(p.name for p in ex.iterdir()) == ["tmp"], list(ex.iterdir())
    assert not list((ex / "tmp").iterdir())


def test_hostile_version_from_metadata_is_rejected_by_check(fake_pkg, two_sources):
    w = two_sources["wheel"]
    two_sources["pypi"].json("/pypi/og-fakepkg/json", _pypi_json("9999.0/../../../x", w, two_sources["url"]))
    info = u.check()
    assert info[PKG]["update_available"] is False and info[PKG]["latest"] is None
    assert "版本号非法" in (info["error"] or "")
    assert PKG not in u._latest_cache


def test_hostile_wheel_filename_stays_inside_tmp(fake_pkg, two_sources):
    ex = fake_pkg["ex"]
    w = two_sources["wheel"]
    for hostile in ("../../evil-py3-none-any.whl", "..\\..\\evil-py3-none-any.whl", "/abs/evil-py3-none-any.whl"):
        u._latest_cache[PKG] = _cached("2.0.0", dict(w, filename=hostile, url=two_sources["url"]))
        res = u.apply_updates(None, INFO)
        assert res[PKG]["status"] == "updated", res
        for root in (ex.parent.parent, ex.parent, ex):
            assert not list(root.glob("evil*")), list(root.glob("evil*"))
        assert not list((ex / "tmp").iterdir()), "downloaded wheel must be removed"
        u.restore_bundled()
    # a name that is not a wheel at all is refused outright
    u._latest_cache[PKG] = _cached("2.0.0", dict(w, filename="evil.exe", url=two_sources["url"]))
    res = u.apply_updates(None, INFO)
    assert res[PKG]["status"] == "failed" and "文件名非法" in res[PKG]["message"], res


def test_apply_uses_unique_tmp_names_per_call(fake_pkg, two_sources, monkeypatch):
    seen = []
    orig = u._download

    def spy(wheel, source, dest, cb, base, span):
        seen.append(dest.name)
        return orig(wheel, source, dest, cb, base, span)

    monkeypatch.setattr(u, "_download", spy)
    w = two_sources["wheel"]
    for _ in range(2):
        u._latest_cache[PKG] = _cached("2.0.0", dict(w, url=two_sources["url"]))
        assert u.apply_updates(None, INFO)[PKG]["status"] == "updated"
        u.restore_bundled()
    assert len(seen) == 2 and seen[0] != seen[1] and all(n.endswith(w["filename"]) for n in seen), seen


# ====================================================================== digest trust anchor
def test_check_prefers_pypi_digest_when_a_mirror_answered(fake_pkg, two_sources):
    u._preferred_source = 1                                   # the mirror worked last time -> asked first
    info = u.check()
    assert info["error"] is None, info
    item = info[PKG]
    assert item["mirror"] == "mirror.test" and item["latest"] == "2.0.0" and item["update_available"] is True
    assert item["digest_source"] == "pypi.org"
    cached = u._latest_cache[PKG]
    assert cached["wheel"]["sha256"] == two_sources["wheel"]["sha256"], "must be pypi.org's digest, not the mirror's"
    assert cached["wheel"]["digest_source"] == "pypi.org" and cached["source"]["name"] == "mirror.test"
    # and the download (from the mirror) verifies against it
    res = u.apply_updates(None, info)
    assert res[PKG]["status"] == "updated" and "pypi.org" in res[PKG]["message"], res
    assert u._read_record()[PKG]["digest_source"] == "pypi.org"


def test_check_uses_pypi_digest_when_pypi_answers_itself(fake_pkg, two_sources):
    info = u.check()
    assert info[PKG]["mirror"] == "pypi.org" and info[PKG]["digest_source"] == "pypi.org"
    assert u._latest_cache[PKG]["wheel"]["sha256"] == two_sources["wheel"]["sha256"]


def test_check_falls_back_to_mirror_digest_when_pypi_unreachable(fake_pkg, two_sources, caplog):
    two_sources["pypi"].stop()                                 # pypi.org "down"
    caplog.set_level(logging.WARNING, logger="cozone.updater")
    info = u.check()
    item = info[PKG]
    assert item["mirror"] == "mirror.test" and item["update_available"] is True
    assert item["digest_source"] == "mirror.test"
    assert u._latest_cache[PKG]["wheel"]["sha256"] == "0" * 64, "only the mirror's digest is available"
    assert any("pypi.org" in r.getMessage() and "mirror.test" in r.getMessage() for r in caplog.records), caplog.text
    # the wrong mirror digest then fails the download verification (nothing installed)
    res = u.apply_updates(None, info)
    assert res[PKG]["status"] == "failed" and "sha256" in res[PKG]["message"], res
    assert not u._read_record()


def test_check_refuses_wheel_pypi_does_not_list(fake_pkg, two_sources):
    w = two_sources["wheel"]
    u._preferred_source = 1
    # pypi.org knows 2.0.0 only as another file name -> the mirror offers something PyPI has not
    two_sources["pypi"].json("/pypi/og-fakepkg/json",
                             _pypi_json("2.0.0", w, two_sources["url"], filename=f"{PKG}-2.0.0-py2.py3-none-any.whl"))
    info = u.check()
    assert info[PKG]["update_available"] is False
    assert "未列出" in (info["error"] or ""), info
    assert PKG not in u._latest_cache


# ====================================================================== mutual exclusion
def test_concurrent_apply_second_caller_gets_busy(fake_pkg, two_sources, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def slow_import_test(pkg, d, version):
        entered.set()
        assert release.wait(30)

    monkeypatch.setattr(u, "_run_import_test", slow_import_test)
    u._latest_cache[PKG] = _cached("2.0.0", dict(two_sources["wheel"], url=two_sources["url"]))
    first: dict = {}
    t = threading.Thread(target=lambda: first.update(u.apply_updates(None, INFO)), daemon=True)
    t.start()
    assert entered.wait(30), "first apply did not reach the import test"
    steps = []
    second = u.apply_updates(lambda p, m: steps.append((p, m)), INFO)
    assert second["error"] == u.BUSY and second[PKG]["status"] == "busy", second
    assert steps == [(100, u.BUSY)]
    assert not u._read_record(), "the busy caller must not have touched anything"
    release.set()
    t.join(30)
    assert first[PKG]["status"] == "updated", first
    assert u._apply_lock.acquire(blocking=False), "lock must be released afterwards"
    u._apply_lock.release()
    # and a plain second run works again
    u._latest_cache[PKG] = _cached("2.0.0", dict(two_sources["wheel"], url=two_sources["url"]))
    monkeypatch.setattr(u, "_run_import_test", lambda pkg, d, version: None)
    assert u.apply_updates(None, INFO)[PKG]["status"] == "updated"


def test_busy_result_when_lock_is_held(fake_pkg):
    assert u._apply_lock.acquire(blocking=False)
    try:
        res = u.apply_updates(None, INFO)
        assert res["error"] == u.BUSY and res[PKG] == {"status": "busy", "version": None, "message": "另一个更新正在进行"}
    finally:
        u._apply_lock.release()


# ====================================================================== prune grace
def _age(d: Path, seconds: float) -> None:
    t = time.time() - seconds
    os.utime(d, (t, t))


def test_prune_keeps_directories_active_within_grace(fake_pkg, monkeypatch):
    ex = fake_pkg["ex"]
    old, recent, keep = ex / f"{PKG}-1.0", ex / f"{PKG}-2.0", ex / f"{PKG}-3.0"
    for d in (old, recent, keep):
        d.mkdir()
    _age(old, 2 * HOUR)
    u._prune(PKG, {keep.name})
    assert not old.exists(), "retired long ago -> removed"
    assert recent.exists(), "active less than an hour ago -> kept (a worker may still import from it)"
    assert keep.exists()
    monkeypatch.setattr(u, "PRUNE_GRACE", 0)
    u._prune(PKG, {keep.name})
    assert not recent.exists() and keep.exists()


def test_apply_keeps_just_retired_dir_and_next_check_prunes_it(fake_pkg, two_sources, monkeypatch):
    ex = fake_pkg["ex"]
    w = two_sources["wheel"]
    for v in ("2.0.0", "2.1.0", "2.2.0"):
        wv = make_wheel(fake_pkg["tmp"] / "wheels", v)
        two_sources["mirror"].file("/files/" + wv["filename"], wv["path"].read_bytes())
        u._latest_cache[PKG] = _cached(v, dict(wv, url=two_sources["mirror"].base + "/files/" + wv["filename"]))
        assert u.apply_updates(None, INFO)[PKG]["status"] == "updated"
    rec = u._read_record()[PKG]
    assert rec["version"] == "2.2.0" and rec["previous"]["dir"] == f"{PKG}-2.1.0"
    assert sorted(p.name for p in ex.glob(f"{PKG}-*")) == [f"{PKG}-2.0.0", f"{PKG}-2.1.0", f"{PKG}-2.2.0"], \
        "2.0.0 was the active version a moment ago: a running worker may still need it"
    # time passes: the next check() / start-up removes it, current + previous stay
    _age(ex / f"{PKG}-2.0.0", 2 * HOUR)
    u._prune_stale()
    assert sorted(p.name for p in ex.glob(f"{PKG}-*")) == [f"{PKG}-2.1.0", f"{PKG}-2.2.0"]
    _age(ex / f"{PKG}-2.1.0", 2 * HOUR)
    u._prune_stale()
    assert sorted(p.name for p in ex.glob(f"{PKG}-*")) == [f"{PKG}-2.1.0", f"{PKG}-2.2.0"], "previous is always kept"
    assert w  # (unused 2.0.0 wheel from the fixture)


def test_restore_bundled_keeps_active_dir_until_grace_passes(fake_pkg, two_sources):
    ex = fake_pkg["ex"]
    u._latest_cache[PKG] = _cached("2.0.0", dict(two_sources["wheel"], url=two_sources["url"]))
    assert u.apply_updates(None, INFO)[PKG]["status"] == "updated"
    d = ex / f"{PKG}-2.0.0"
    _age(d, 2 * HOUR)                                 # installed "long ago", but active until now
    u.restore_bundled()
    assert not u._record_path().exists() and u.active_versions()[PKG] == ("1.0.0", u.BUILTIN)
    assert d.exists(), "a directory that was active until now must survive restore_bundled"
    assert not (ex / "tmp").exists()
    _age(d, 2 * HOUR)
    u._prune_stale()
    assert not d.exists()


# ====================================================================== v0.14 yt-dlp-ejs beside yt-dlp
def _zip(path: Path, files: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return path


EJS_OK = {"yt_dlp_ejs/__init__.py": "version = '0.8.0'\n", "yt_dlp_ejs-0.8.0.dist-info/METADATA": "Version: 0.8.0\n"}


@pytest.mark.parametrize("extra", ["yt_dlp/__init__.py", "../evil.py", "other-1.0.dist-info/METADATA", "x.py",
                                   "C:/evil.py"])
def test_the_ejs_wheel_may_only_add_its_own_package(og_tmp, extra):
    """The companion wheel is unpacked into yt-dlp's folder: a file of another package (an overwrite of yt-dlp), a path
    out of the folder or anything at the top level refuses the whole wheel before a byte is written."""
    target = og_tmp / "ex" / "yt_dlp-2026.10.26"
    (target / "yt_dlp").mkdir(parents=True)
    (target / "yt_dlp" / "__init__.py").write_text("ORIGINAL = 1\n", "utf-8")
    whl = _zip(og_tmp / "w" / "yt_dlp_ejs-0.8.0-py3-none-any.whl", {**EJS_OK, extra: "print('x')\n"})
    with pytest.raises(ValueError):
        u._unpack_companion(whl, target, u.EJS, base=og_tmp / "ex")
    assert (target / "yt_dlp" / "__init__.py").read_text("utf-8") == "ORIGINAL = 1\n"
    assert not (target / "yt_dlp_ejs").exists() and not (og_tmp / "evil.py").exists()
    assert sorted(p.name for p in target.iterdir()) == ["yt_dlp"]
    good = _zip(og_tmp / "w" / "good.whl", EJS_OK)
    u._unpack_companion(good, target, u.EJS, base=og_tmp / "ex")
    assert (target / "yt_dlp_ejs" / "__init__.py").is_file()
    with pytest.raises(ValueError, match="已有"):
        u._unpack_companion(good, target, u.EJS, base=og_tmp / "ex")    # never over an existing copy
    with pytest.raises(ValueError, match="不在 extractors 目录内"):
        u._unpack_companion(good, og_tmp / "elsewhere", u.EJS, base=og_tmp / "ex")


def test_a_source_that_offers_another_file_for_the_ejs_is_refused(fake_pkg, monkeypatch):
    srv = _Server()
    try:
        w = make_wheel(fake_pkg["tmp"] / "w", "2.0.0")                 # (some other project's wheel)
        srv.json("/pypi/yt-dlp-ejs/0.8.0/json", _pypi_json("0.8.0", w, srv.base + "/files/" + w["filename"]))
        monkeypatch.setattr(u, "SOURCES", [srv.source("pypi.org")])
        with pytest.raises(ValueError, match="不是 yt-dlp-ejs 0.8.0"):
            u.companion_wheel(u.EJS, "0.8.0")
    finally:
        srv.stop()


def test_a_hostile_ejs_pin_is_refused_before_any_path_or_request(fake_pkg, monkeypatch):
    """A yt-dlp whose METADATA pins ``yt-dlp-ejs==9.0/../../x``: refused with 「版本号非法」, nothing is requested for
    the ejs and no folder is made."""
    srv = _Server()
    try:
        ex = fake_pkg["ex"]
        monkeypatch.setattr(u, "PACKAGES", {"yt_dlp": "yt-dlp"})
        monkeypatch.setattr(u, "LABELS", {"yt_dlp": "yt-dlp"})
        meta = "Metadata-Version: 2.1\nName: yt-dlp\nVersion: 2099.1.1\nRequires-Dist: yt-dlp-ejs==9.0/../../x\n"
        whl = _zip(fake_pkg["tmp"] / "w" / "yt_dlp-2099.1.1-py3-none-any.whl",
                   {"yt_dlp/__init__.py": "", "yt_dlp-2099.1.1.dist-info/METADATA": meta})
        data = whl.read_bytes()
        srv.file("/files/" + whl.name, data)
        monkeypatch.setattr(u, "SOURCES", [srv.source("pypi.org")])
        wheel = {"filename": whl.name, "url": srv.base + "/files/" + whl.name,
                 "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        u._latest_cache["yt_dlp"] = {"version": "2099.1.1", "wheel": wheel, "source": u.SOURCES[0]}
        res = u.apply_updates(None, {"yt_dlp": {"update_available": True, "current": "1.0"}, "error": None})
        assert res["yt_dlp"]["status"] == "failed" and "版本号非法" in res["yt_dlp"]["message"], res
        # (v0.14 review core-1: the lasting refusal is remembered - refused.json, nothing else)
        assert sorted(p.name for p in ex.iterdir()) == [u.REFUSED_FILE, "tmp"] and not list((ex / "tmp").iterdir())
        assert not u._read_record() and "版本号非法" in u.held_back("yt_dlp", "2099.1.1")
    finally:
        srv.stop()
