"""v0.14 G1: the YouTube JS challenge solver (engines/js_runtime.py) and the chain yt-dlp runs it in, offline.

* ``runtime_status`` never starts a process: the frozen layout (``_internal\\deno\\deno.exe`` + ``VERSION``), the
  source layout (the venv's ``Scripts\\deno.exe``), and what is missing / unusable - no deno, a deno older than the
  running yt-dlp's minimum, no yt-dlp-ejs, an ejs of another major.minor than yt-dlp pairs with, scripts whose hashes
  yt-dlp would reject.
* ``ytdlp_params``: deno by its explicit path (a deno planted in the current folder is never used), no remote
  components, yt-dlp's cache in the temp %APPDATA%.
* the real chain (deno 2.9.8 + yt-dlp-ejs 0.8.0 in og\\venv-test) with the engine's params and environment: an n and
  a sig challenge of our own small player solved through yt-dlp's deno provider with HTTP(S)_PROXY pointing at a local
  recording proxy that gets no connection; DENO_DIR and the yt-dlp cache stay in the temp %APPDATA%; the clients
  yt-dlp asks are ('tv_samsung', 'visionos', 'web') with the runtime and ('visionos',) without it (with yt-dlp's
  warning).  What ``--selfcheck`` / the probes read of this module (``runtime_status``, ``deno_path``,
  ``deno_version``) writes nothing into %APPDATA%.
* the engine refuses before any request when the solver is missing or cannot run.
"""
from __future__ import annotations

import hashlib
import io
import socket
import subprocess
import sys
import threading
import types
from pathlib import Path

import pytest

import native_deps
from cozone.core.errors import ErrorKind, PermanentError
from cozone.core.events import Emitter
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import js_runtime as JR

ROOT = Path(__file__).resolve().parents[1]


class Log:
    def __init__(self):
        self.lines: list[tuple[str, str]] = []

    def debug(self, m):
        self.lines.append(("debug", str(m)))

    info = debug

    def warning(self, m):
        self.lines.append(("warning", str(m)))

    def error(self, m):
        self.lines.append(("error", str(m)))


def no_process(monkeypatch):
    import yt_dlp.utils._jsruntime  # noqa: F401  (imported first: yt-dlp subclasses subprocess.Popen at import)
    from yt_dlp.extractor.youtube.jsc._builtin.vendor import _info  # noqa: F401

    def refuse(*a, **k):
        raise AssertionError("runtime_status started a process")

    monkeypatch.setattr(subprocess, "Popen", refuse)


def fake_ejs(monkeypatch, version="0.8.0", core=None, lib=None):
    """A yt-dlp-ejs package with these scripts (default: the installed ones, else the hashes' own placeholders)."""
    real = None
    try:
        from yt_dlp_ejs.yt import solver as real
    except ImportError:
        pass
    solver = types.SimpleNamespace(core=lambda: core if core is not None else real.core(),
                                   lib=lambda: lib if lib is not None else real.lib())
    yt = types.SimpleNamespace(solver=solver)
    pkg = types.SimpleNamespace(version=version, yt=yt)
    monkeypatch.setitem(sys.modules, "yt_dlp_ejs", pkg)
    monkeypatch.setitem(sys.modules, "yt_dlp_ejs.yt", yt)
    monkeypatch.setitem(sys.modules, "yt_dlp_ejs.yt.solver", solver)


def frozen(monkeypatch, og_tmp: Path, version: str = "2.9.8\n", exe: bool = True) -> Path:
    internal = og_tmp / "_internal"
    (internal / "deno").mkdir(parents=True, exist_ok=True)
    if exe:
        (internal / "deno" / "deno.exe").write_bytes(b"MZ")
    if version is not None:
        (internal / "deno" / "VERSION").write_text(version, "utf-8")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(internal), raising=False)
    return internal


# ====================================================================== runtime_status (no process)
@native_deps.requires_deno_ejs
def test_status_from_source_names_the_venv_deno_and_the_real_ejs(monkeypatch):
    import importlib.metadata

    import yt_dlp_ejs

    no_process(monkeypatch)
    st = JR.runtime_status()
    assert set(st) == {"runtime", "version", "path", "ejs", "ok", "note"}
    assert Path(st["path"]) == native_deps.deno_exe() and st["version"] == importlib.metadata.version("deno")
    assert st["ejs"] == yt_dlp_ejs.version and st["ok"] is True and st["note"] == ""
    assert JR.ejs_problem() == "" and JR.deno_problem(st["version"]) == ""


def test_frozen_layout_is_read_from_the_bundle(monkeypatch, og_tmp, fresh_appdata):
    internal = frozen(monkeypatch, og_tmp)
    fake_ejs(monkeypatch)
    no_process(monkeypatch)
    st = JR.runtime_status()
    if JR.ejs_problem():                         # (no yt-dlp-ejs scripts in this venv to hash: nothing more to see)
        pytest.skip("this venv has no yt-dlp-ejs scripts")
    assert (st["path"], st["version"], st["ejs"], st["ok"], st["note"]) == (
        str(internal / "deno" / "deno.exe"), "2.9.8", "0.8.0", True, "")


@pytest.mark.parametrize("case", ["no-deno", "old-deno", "unknown-version", "no-ejs", "ejs-version", "ejs-hash"])
def test_what_is_missing_or_unusable(monkeypatch, og_tmp, fresh_appdata, case):
    from yt_dlp.extractor.youtube.jsc._builtin.vendor._info import VERSION

    frozen(monkeypatch, og_tmp, version={"old-deno": "2.2.9", "unknown-version": None}.get(case, "2.9.8"),
           exe=case != "no-deno")
    no_process(monkeypatch)
    if case == "no-ejs":
        monkeypatch.setitem(sys.modules, "yt_dlp_ejs", None)            # (the import fails)
    elif case == "ejs-version":
        fake_ejs(monkeypatch, version="0.7.1", core="x", lib="y")
    elif case == "ejs-hash":
        fake_ejs(monkeypatch, version=VERSION, core="console.log(1)", lib="var lib = {};")
    else:
        fake_ejs(monkeypatch)
        if JR.ejs_problem():
            pytest.skip("this venv has no yt-dlp-ejs scripts")
    st = JR.runtime_status()
    want_ok = case == "unknown-version"          # (an unknown VERSION is judged by yt-dlp when it starts deno)
    assert st["ok"] is want_ok, st
    if want_ok:
        assert st["note"] == "" and st["version"] == ""
        return
    assert st["note"].endswith(JR.REINSTALL)
    expect = {"no-deno": JR.MISSING_DENO, "old-deno": "deno 2.2.9 太旧（至少需要 2.3.0）", "no-ejs": JR.MISSING_EJS,
              "ejs-version": f"yt-dlp-ejs 0.7.1 与内核不配套（需要 {VERSION}）", "ejs-hash": JR.BROKEN_EJS}[case]
    assert expect in st["note"], st["note"]
    if case == "no-deno":
        assert (st["path"], st["version"]) == ("", "")


def test_a_patch_release_and_the_minimum_deno_are_fine(monkeypatch, og_tmp, fresh_appdata):
    """yt-dlp pairs ejs by major.minor (a patch release with the same scripts is used) and accepts deno at exactly its
    minimum."""
    need = ".".join(map(str, JR.min_deno()))
    frozen(monkeypatch, og_tmp, version=need)
    fake_ejs(monkeypatch, version="0.8.1")
    no_process(monkeypatch)
    if JR.ejs_problem() == JR.MISSING_EJS:
        pytest.skip("this venv has no yt-dlp-ejs scripts")
    st = JR.runtime_status()
    assert (st["ok"], st["note"], st["version"], st["ejs"]) == (True, "", need, "0.8.1"), st
    assert JR.deno_problem(need) == "" and JR.deno_problem("2.2.99") != ""


def test_the_scripts_are_checked_like_yt_dlp_checks_them():
    """The hash rule is yt-dlp's own: sha3-512 of the minified python-package scripts against vendor._info.HASHES."""
    from yt_dlp.extractor.youtube.jsc._builtin import ejs
    from yt_dlp.extractor.youtube.jsc._builtin.vendor._info import HASHES

    assert ejs.EJSBaseJCP._ALLOWED_HASHES[ejs.ScriptType.CORE][ejs.ScriptVariant.MINIFIED] == \
        HASHES[dict(JR.EJS_SCRIPTS)["core"]]
    assert ejs.EJSBaseJCP._ALLOWED_HASHES[ejs.ScriptType.LIB][ejs.ScriptVariant.MINIFIED] == \
        HASHES[dict(JR.EJS_SCRIPTS)["lib"]]
    assert ejs.Script(ejs.ScriptType.CORE, ejs.ScriptVariant.MINIFIED, ejs.ScriptSource.PYPACKAGE, "0", "x").hash == \
        hashlib.sha3_512(b"x").hexdigest()


# ====================================================================== ytdlp_params
def test_ytdlp_params_name_deno_explicitly_and_keep_the_cache_in_appdata(monkeypatch, og_tmp, fresh_appdata):
    internal = frozen(monkeypatch, og_tmp)
    p = JR.ytdlp_params()
    assert p == {"js_runtimes": {"deno": {"path": str(internal / "deno" / "deno.exe")}}, "remote_components": [],
                 "cachedir": str(fresh_appdata / "cache" / "yt-dlp")}
    assert Path(p["cachedir"]).is_dir()


@native_deps.requires_deno_ejs
def test_a_deno_planted_in_the_current_folder_is_never_used(monkeypatch, og_tmp, fresh_appdata):
    import yt_dlp

    planted = og_tmp / "deno.exe"
    planted.write_bytes(b"MZ not deno")
    (og_tmp / "deno.bat").write_text("@echo deno 9.9.9\r\n", "ascii")
    monkeypatch.chdir(og_tmp)
    with yt_dlp.YoutubeDL({"quiet": True, "logger": Log(), **JR.ytdlp_params()}) as ydl:
        info = ydl._js_runtimes["deno"].info
        assert info is not None and info.supported
        assert Path(info.path) == native_deps.deno_exe() and info.version == JR.deno_version()
        assert ydl.params["remote_components"] == set()
    # (without the explicit path yt-dlp looks in the current folder and on PATH: what OmniGrab never lets it do)
    from yt_dlp.utils._jsruntime import _determine_runtime_path

    assert _determine_runtime_path(JR.deno_path(), "deno") == JR.deno_path()


# ====================================================================== the real chain
class RecordingProxy:
    """A TCP listener on 127.0.0.1 that only counts the connections it gets."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.connections = 0
        self._stop = False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self._stop:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            c.close()

    def close(self):
        self._stop = True
        self.sock.close()


# A small player of our own in the shape yt-dlp-ejs looks for (one function wrapper, a URL helper whose body calls
# x.y("alr", "yes"), an object with set / get / clone and one method that applies both transforms).  Its n transform
# reverses the text and appends "_og", its sig transform moves the first two characters to the end.
PLAYER = r"""(function(g){
var rev=function(a){return a.split("").reverse().join("")+"_og"};
var rot=function(a){return a.slice(2)+a.slice(0,2)};
function Q(){this.q={}}
Q.prototype.apply=function(){if(this.q.n)this.q.n=rev(this.q.n);if(this.q.s)this.q.s=rot(this.q.s)};
Q.prototype.set=function(k,v){this.q[k]=v};
Q.prototype.get=function(k){return this.q[k]};
Q.prototype.clone=function(){return this};
var mk=function(u,sp,s){var o=new Q();g.t("alr","yes");if(s!==undefined)o.set(sp,decodeURIComponent(s));return o};
}).call(this,{t:function(){}});
"""
PLAYER_URL = "https://www.youtube.com/s/player/0g000000/player_ias.vflset/en_US/base.js"
N_IN, SIG_IN = "OmniGrabSelfTest", "0123456789abcdef"


def solve_offline(proxy: str) -> tuple[str, str, list]:
    """One n and one sig challenge of :data:`PLAYER` through yt-dlp's own deno provider with the engine's params (the
    provider gets the player instead of a download) -> (n, sig, the warnings / errors yt-dlp logged)."""
    import yt_dlp
    from yt_dlp.extractor.youtube.jsc._director import initialize_jsc_director
    from yt_dlp.extractor.youtube.jsc.provider import (JsChallengeRequest, JsChallengeType, NChallengeInput,
                                                       SigChallengeInput)

    log = Log()
    out = {"n": "", "sig": ""}
    with yt_dlp.YoutubeDL({"quiet": True, "logger": log, **JR.ytdlp_params(), "proxy": proxy}) as ydl:
        director = initialize_jsc_director(ydl.get_info_extractor("Youtube"))
        for p in director.providers.values():
            p._get_player = lambda video_id, player_url: PLAYER
        reqs = [JsChallengeRequest(type=JsChallengeType.N, video_id="selftest",
                                   input=NChallengeInput(challenges=[N_IN], player_url=PLAYER_URL)),
                JsChallengeRequest(type=JsChallengeType.SIG, video_id="selftest",
                                   input=SigChallengeInput(challenges=[SIG_IN], player_url=PLAYER_URL))]
        for req, res in director.bulk_solve(reqs):
            out["n" if req.type == JsChallengeType.N else "sig"] = str(
                dict(res.output.results).get(req.input.challenges[0]) or "")
    return out["n"], out["sig"], [m for lv, m in log.lines if lv in ("warning", "error")]


@native_deps.requires_deno_ejs
def test_the_solver_solves_offline_through_yt_dlps_deno_provider(fresh_appdata, monkeypatch):
    from cozone.engines import yt_compat

    for k, v in yt_compat.deno_env().items():                 # (what the engine sets in its worker)
        monkeypatch.setenv(k, v)
    proxy = RecordingProxy()
    try:
        n, sig, warns = solve_offline(f"http://127.0.0.1:{proxy.port}")
    finally:
        proxy.close()
    assert (n, sig) == (N_IN[::-1] + "_og", SIG_IN[2:] + SIG_IN[:2]) and not warns, (n, sig, warns)
    assert proxy.connections == 0                           # deno ran with --no-remote / --cached-only: no request
    deno_dir = fresh_appdata / "cache" / "deno"
    assert deno_dir.is_dir() and any(deno_dir.iterdir()), "deno's cache went somewhere else"


def test_what_the_probes_read_writes_nothing_into_appdata(fresh_appdata):
    """``--selfcheck``, the updater's deno check and its solver run read ``deno_path`` / ``deno_version`` (设置 reads
    ``runtime_status``): none of them makes a folder in %APPDATA% (the solver run's deno cache is a temporary one)."""
    before = sorted(p.relative_to(fresh_appdata) for p in fresh_appdata.rglob("*"))
    JR.deno_path(), JR.deno_version(), JR.runtime_status(), JR.ejs_version()
    assert sorted(p.relative_to(fresh_appdata) for p in fresh_appdata.rglob("*")) == before
    assert not hasattr(JR, "selftest")                       # (the probes' solver run is core.updater.js_selftest)


@native_deps.requires_deno_ejs
def test_the_deno_provider_gets_our_environment_and_cache(fresh_appdata, monkeypatch):
    import yt_dlp
    from yt_dlp.extractor.youtube.jsc._builtin.ejs import ScriptType
    from yt_dlp.extractor.youtube.jsc._director import initialize_jsc_director

    from cozone.engines import yt_compat

    for k, v in yt_compat.deno_env().items():
        monkeypatch.setenv(k, v)
    with yt_dlp.YoutubeDL({"quiet": True, "logger": Log(), **JR.ytdlp_params(),
                           "proxy": "http://127.0.0.1:9"}) as ydl:
        ie = ydl.get_info_extractor("Youtube")
        deno = initialize_jsc_director(ie).providers["Deno"]
        env = deno._get_env_options()
        assert env["DENO_DIR"] == str(fresh_appdata / "cache" / "deno") and env["DENO_NO_UPDATE_CHECK"] == "1"
        assert env["HTTP_PROXY"] == env["HTTPS_PROXY"] == "http://127.0.0.1:9"
        assert deno.is_available() and "ejs:github" not in ydl.params["remote_components"]
        assert deno._web_release_source(ScriptType.LIB).component == "ejs:github"      # (skipped, never fetched)
        ydl.cache.store("og-test", "k", {"v": 1})
        assert (fresh_appdata / "cache" / "yt-dlp" / "og-test" / "k.json").is_file()
        assert ydl.cache.load("og-test", "k") == {"v": 1}


@native_deps.requires_deno_ejs
def test_clients_with_and_without_the_runtime(fresh_appdata):
    import yt_dlp

    def clients(params) -> tuple:
        log = Log()
        with yt_dlp.YoutubeDL({"quiet": True, "logger": log, "cachedir": False, **params}) as ydl:
            ie = ydl.get_info_extractor("Youtube")
            ie._real_initialize()                       # (cookies + the solver director: no request)
            got = tuple(ie._get_requested_clients("https://www.youtube.com/watch?v=jNQXAC9IVRw", {}, False))
        return got, [m for lv, m in log.lines if lv == "warning"]

    with_rt, warns = clients(JR.ytdlp_params())
    assert with_rt == ("tv_samsung", "visionos", "web") and not warns
    without, warns = clients({"js_runtimes": {}, "remote_components": []})
    assert without == ("visionos",)
    assert any("No supported JavaScript runtime could be found" in w for w in warns), warns


# ====================================================================== the engine refuses first
def _engine_spec(og_tmp) -> TaskSpec:
    return TaskSpec(url="https://www.youtube.com/watch?v=jNQXAC9IVRw", platform="youtube", kind="single",
                    out_dir=str(og_tmp / "dl"), options=TaskOptions(sleep=0, timeout=5))


def test_the_engine_refuses_without_the_solver_before_any_request(monkeypatch, og_tmp, fresh_appdata):
    import yt_local as YT

    from cozone.engines import youtube_engine as YE

    fake = YT.FakeYouTube(monkeypatch)
    monkeypatch.setattr(JR, "runtime_status", lambda: {"runtime": "deno", "version": "", "path": "", "ejs": "",
                                                       "ok": False, "note": f"{JR.MISSING_DENO}，{JR.REINSTALL}"})
    with pytest.raises(PermanentError) as e:
        YE.YouTubeEngine().run(_engine_spec(og_tmp), Emitter(io.StringIO()))
    assert str(e.value).splitlines()[0] == JR.SOLVER_MISSING and JR.MISSING_DENO in str(e.value)
    assert e.value.kind == ErrorKind.PERMANENT and fake.calls == [] and not (og_tmp / "dl").exists()


def test_the_engine_refuses_a_deno_that_does_not_run(monkeypatch, og_tmp, fresh_appdata):
    import yt_local as YT

    from cozone.engines import youtube_engine as YE

    fake = YT.FakeYouTube(monkeypatch)
    broken = og_tmp / "deno.exe"
    broken.write_bytes(b"not a program")
    monkeypatch.setattr(JR, "runtime_status", lambda: {"runtime": "deno", "version": "2.9.8", "path": str(broken),
                                                       "ejs": "0.8.0", "ok": True, "note": ""})
    monkeypatch.setattr(JR, "deno_path", lambda: str(broken))
    with pytest.raises(PermanentError) as e:
        YE.YouTubeEngine().run(_engine_spec(og_tmp), Emitter(io.StringIO()))
    assert str(e.value).splitlines()[0] == JR.SOLVER_MISSING and str(broken) in str(e.value)
    assert fake.calls == []
