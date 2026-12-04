"""The JS runtime yt-dlp solves YouTube's n / sig challenges with (v0.14).

deno 2.9.8 (MIT) runs the yt-dlp-ejs solver scripts.  Where deno is:

* frozen (COZONE.exe): ``_internal\\deno\\deno.exe``, its version in ``_internal\\deno\\VERSION`` (COZONE.spec
  puts both there; ``_internal`` is PyInstaller's ``sys._MEIPASS``);
* from source: the ``deno`` wheel's binary next to the interpreter (the venv's ``Scripts\\deno.exe``), its version
  from the wheel's metadata.

yt-dlp gets that path explicitly (never a lookup in the current folder or on PATH), no remote components, and its
cache in ``%APPDATA%\\COZONE\\cache`` (``yt_compat``).  yt-dlp starts deno with ``--no-remote --no-npm --cached-only
--no-prompt --no-config`` and no ``--allow-*`` flag: the player JS runs without file or network access.

* :func:`runtime_status` -> ``{"runtime", "version", "path", "ejs", "ok", "note"}`` without starting a process
  (设置 → YouTube shows it, the engine refuses to start without it): deno is there and not older than the minimum
  the running yt-dlp accepts (``DenoJsRuntime.MIN_SUPPORTED_VERSION``), yt-dlp-ejs has the major.minor version
  yt-dlp pairs with and its two scripts have the hashes yt-dlp checks (the same rule yt-dlp applies before it uses
  them);
* :func:`ytdlp_params` -> the YoutubeDL params of a YouTube run (``js_runtimes`` / ``remote_components`` /
  ``cachedir``);
* :func:`deno_path` / :func:`deno_version` also tell ``--selfcheck`` where deno is, and the kernel update which deno
  a new yt-dlp must accept.  The offline solver run of ``--native-probe js`` and of the kernel update's import test is
  ``core.updater.js_selftest`` (its deno cache in a temporary folder, never the app's).

This module starts no process.
"""
from __future__ import annotations

import hashlib
import importlib.metadata
import sys
import sysconfig
from pathlib import Path

RUNTIME = "deno"
DENO_DIR = "deno"                         # below _internal in the frozen build
VERSION_FILE = "VERSION"
MISSING_DENO = "没有找到 YouTube 解题器 deno"
MISSING_EJS = "没有找到 YouTube 解题脚本 yt-dlp-ejs"
OLD_DENO = "YouTube 解题器 deno {have} 太旧（至少需要 {need}）"
BAD_EJS = "YouTube 解题脚本 yt-dlp-ejs {have} 与内核不配套（需要 {need}）"
BROKEN_EJS = "YouTube 解题脚本 yt-dlp-ejs 已损坏（校验值不符）"
REINSTALL = "请重新安装应用"
# the engine's error when the solver is missing or cannot run (before any request)
SOLVER_MISSING = "YouTube 解题器缺失，请重新安装应用"
# v0.14 review core-3: an updated yt-dlp (a kernel update in %APPDATA%, e.g. one v0.13 installed) whose ejs is not the
# bundled one - a reinstall keeps that kernel, the kernel update window fixes it
UNPAIRED = ("当前的 yt-dlp 内核（已更新）与内置的 yt-dlp-ejs 不配套：点「内核更新」补装，或在内核更新窗口"
            "「恢复内置版本」")
SOLVER_UNPAIRED = "YouTube 解题器与当前的 yt-dlp 内核不配套"
# the minified scripts of the python package, as yt-dlp's EJS provider names their hashes
EJS_SCRIPTS = (("core", "yt.solver.core.min.js"), ("lib", "yt.solver.lib.min.js"))


def _frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def _bundle() -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent / "_internal"))


def deno_path() -> str:
    """The deno binary this COZONE would use ('' when there is none)."""
    exe = "deno" + (sysconfig.get_config_var("EXE") or (".exe" if sys.platform == "win32" else ""))
    p = _bundle() / DENO_DIR / exe if _frozen() else Path(sysconfig.get_path("scripts")) / exe
    return str(p) if p.is_file() else ""


def deno_version() -> str:
    """deno's version ('' = unknown): the frozen build's VERSION file, else the deno wheel's metadata."""
    if _frozen():
        try:
            return (_bundle() / DENO_DIR / VERSION_FILE).read_text("utf-8").strip()[:40]
        except OSError:
            return ""
    try:
        return importlib.metadata.version("deno")
    except importlib.metadata.PackageNotFoundError:
        return ""


def ejs_version() -> str:
    """The version of the yt-dlp-ejs package yt-dlp would load ('' = not there)."""
    try:
        import yt_dlp_ejs
    except ImportError:
        return ""
    return str(getattr(yt_dlp_ejs, "version", "") or "")


def _vtuple(v: str) -> tuple:
    from yt_dlp.utils import version_tuple

    return tuple(version_tuple(str(v or ""), lenient=True))


def min_deno() -> tuple:
    """The oldest deno the running yt-dlp accepts."""
    from yt_dlp.utils._jsruntime import DenoJsRuntime

    return tuple(DenoJsRuntime.MIN_SUPPORTED_VERSION)


def deno_problem(version: str) -> str:
    """'' when ``version`` is new enough (or unknown: yt-dlp then judges it itself when it starts deno)."""
    have = _vtuple(version) if version else ()
    if not have:
        return ""
    need = min_deno()
    return "" if have >= need else OLD_DENO.format(have=version, need=".".join(map(str, need)))


def ejs_problem() -> str:
    """'' when yt-dlp would use the installed yt-dlp-ejs scripts: the same major.minor version as the solver yt-dlp
    pairs with (``vendor._info.VERSION``) and the hashes it checks (``vendor._info.HASHES``).  Reads files only."""
    try:
        import yt_dlp_ejs
        from yt_dlp.extractor.youtube.jsc._builtin.vendor._info import HASHES, VERSION
    except ImportError:
        return MISSING_EJS
    have = str(getattr(yt_dlp_ejs, "version", "") or "")
    if not have:
        return MISSING_EJS
    if _vtuple(have)[:2] != _vtuple(VERSION)[:2]:
        return BAD_EJS.format(have=have, need=VERSION)
    try:
        from yt_dlp_ejs.yt import solver

        for fn, name in EJS_SCRIPTS:
            code = getattr(solver, fn)()
            if hashlib.sha3_512(code.encode()).hexdigest() != HASHES.get(name):
                return BROKEN_EJS
    except Exception:  # noqa: BLE001 - a package that cannot hand out its scripts is as good as missing
        return MISSING_EJS
    return ""


def updated_kernel() -> bool:
    """v0.14 review core-3: new tasks run an updated yt-dlp (``core.updater``'s record in %APPDATA%), not the bundled
    one."""
    try:
        from ..core.updater import recorded_dirs

        return "yt_dlp" in recorded_dirs()
    except Exception:  # noqa: BLE001
        return False


def runtime_status() -> dict:
    """``{"runtime": "deno", "version", "path", "ejs" (yt-dlp-ejs version), "ok", "note"}`` without starting a process;
    ``ok`` = deno is there and new enough and the solver scripts are usable; ``note`` says in Chinese what is wrong
    ('' if ok).  v0.14 review core-3: when the scripts do not pair with an updated yt-dlp (deno is fine) the note is
    :data:`UNPAIRED` - the kernel update, never a reinstall (which keeps that kernel)."""
    path, ejs = deno_path(), ejs_version()
    version = deno_version() if path else ""
    problems = []
    if not path:
        problems.append(MISSING_DENO)
    else:
        try:
            bad = deno_problem(version)
        except Exception:  # noqa: BLE001 - a yt-dlp without the minimum: its import test reports that
            bad = ""
        if bad:
            problems.append(bad)
    bad = ejs_problem() if ejs else MISSING_EJS
    unpaired = bool(bad) and not problems and (bad == BROKEN_EJS or "不配套" in bad) and updated_kernel()
    if unpaired:
        return {"runtime": RUNTIME, "version": version, "path": path, "ejs": ejs, "ok": False, "note": UNPAIRED}
    if bad:
        problems.append(bad)
    return {"runtime": RUNTIME, "version": version, "path": path, "ejs": ejs, "ok": not problems,
            "note": "；".join(problems) + (f"，{REINSTALL}" if problems else "")}


def ytdlp_params() -> dict:
    """The JS-runtime part of a YouTube run's YoutubeDL params: deno by its explicit path ('' when there is none: the
    engine refuses to run then), no remote components, yt-dlp's cache in %APPDATA%\\COZONE\\cache\\yt-dlp."""
    from .yt_compat import ytdlp_cachedir

    return {"js_runtimes": {RUNTIME: {"path": deno_path()}}, "remote_components": [], "cachedir": ytdlp_cachedir()}
