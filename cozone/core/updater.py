"""Self-update of the bundled extractor libraries (gallery-dl / yt-dlp) without a reinstall.

Layout (under ``extractors_dir()`` = %APPDATA%\\COZONE\\extractors):

    current.json                 record of the active version per package (written atomically)
    last_check.json              timestamp + result of the last automatic PyPI check
    gallery_dl-1.32.19/          an unpacked pure-Python wheel (gallery_dl/ + *.dist-info/)
    yt_dlp-2026.11.1/
    tmp/                         downloads in progress

How the updated package wins over the bundled one
-------------------------------------------------
``bootstrap()`` must run before anything imports gallery_dl / yt_dlp.  It reads current.json and
inserts ``_UpdatedFinder`` at ``sys.meta_path[0]``.  That finder only answers for the *top-level*
names ``gallery_dl`` / ``yt_dlp`` and delegates to ``importlib.machinery.PathFinder.find_spec(name,
[<unpacked dir>])``; submodules are then resolved by the normal machinery through the parent's
``__path__`` (which already points into the unpacked dir).  Being first on ``sys.meta_path`` it
beats PyInstaller's importer whether that is a meta-path FrozenImporter (PyInstaller < 6) or the
``PyiFrozenFinder`` path-entry finder for ``sys._MEIPASS`` (PyInstaller >= 6), which is only
consulted by the standard PathFinder later in the list.

Every step is guarded: a corrupt record, a missing directory or a package that fails to execute
marks the record ``bad`` and falls back to the bundled copy, so a broken update can never prevent
start-up.

Only the standard library + ``requests`` are used (``requests`` is imported lazily, so bootstrap()
stays cheap).

v0.11: the import test also checks the contract table (``engines/gdl_compat.py``: the gallery-dl / yt-dlp
internals COZONE's wrappers call or replace); a version that lacks one of them is refused like a version
that fails to import (nothing recorded, the unpacked directory removed).

v0.14: yt-dlp solves YouTube's JS challenges with the yt-dlp-ejs scripts its METADATA pins (``yt-dlp-ejs==X``) and a
JS runtime (the bundled deno).  A yt-dlp update therefore also installs that yt-dlp-ejs version - from the same
sources, its sha256 taken from pypi.org like today - into the same folder (``yt_dlp-<version>-ejs<X>``), and the
finder routes ``yt_dlp_ejs`` there too.  The yt-dlp update is refused (the old one stays, the message says why) when
that ejs version cannot be had, when the new yt-dlp needs a deno newer than the bundled one (its ``deno>=``
requirement, or ``DenoJsRuntime.MIN_SUPPORTED_VERSION`` in the import test), when its own ejs version
(``vendor._info.VERSION``) and the installed yt-dlp-ejs differ in major.minor, or when one offline solver run with the
bundled deno fails (``js_selftest``, the import test).  A yt-dlp installed by v0.13 (no ejs beside it) whose pin is not
the bundled ejs counts as an available update, so the next update brings its pair.
"""
from __future__ import annotations

import hashlib
import importlib
import importlib.abc
import importlib.machinery
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from pathlib import Path
from typing import Callable, Optional

from .durable import atomic_write_text
from .settings import Settings, extractors_dir

log = logging.getLogger("cozone.updater")

# import name -> PyPI project name
PACKAGES = {"gallery_dl": "gallery-dl", "yt_dlp": "yt-dlp"}
LABELS = {"gallery_dl": "gallery-dl", "yt_dlp": "yt-dlp"}
# v0.14: a package installed with another one, in the same folder (import name -> PyPI project), and its owner
EJS = "yt_dlp_ejs"
COMPANIONS = {"yt_dlp": EJS}
COMPANION_PROJECTS = {EJS: "yt-dlp-ejs"}
OWNERS = {EJS: "yt_dlp"}

BUILTIN, UPDATED = "内置", "已更新"
BUSY = "正在更新中"                 # apply_updates() result "error" when another update is running

TIMEOUT = 10                      # seconds, per request
# v0.44: hard download cap -- a wheel stream is aborted as soon as it passes the declared size or 2 GiB,
# so a hostile / broken mirror cannot fill the disk before the post-download size check ever runs.
MAX_WHEEL_BYTES = 2 * 1024**3
CHECK_INTERVAL = 24 * 3600        # automatic check at most once per day
RECORD = "current.json"
STAMP = "last_check.json"
CANONICAL = "pypi.org"            # the source whose sha256 is trusted when it is reachable
# A directory that was the active version less than this long ago is not pruned: a worker that
# started from it may still lazily import extractor modules (gallery-dl / yt-dlp import on demand).
PRUNE_GRACE = 3600

# Metadata fields that end up in file-system paths are validated before use (a compromised
# mirror must not be able to pick where we rmtree / unpack).
_VERSION_RE = re.compile(r"^[0-9][0-9A-Za-z.\-+!]*$")             # PEP 440-ish; no / \ or ..
_WHEEL_NAME_RE = re.compile(r"^[0-9A-Za-z._+\-]+\.whl$")

# Metadata sources, tried in order.  ``json`` is the PyPI-compatible JSON API, ``files`` replaces
# ``https://files.pythonhosted.org/packages/`` in wheel URLs so the download also goes through the
# mirror.  Verified 2026-11: aliyun / tencent / ustc serve an up-to-date JSON API; TUNA's JSON API
# (pypi.tuna.tsinghua.edu.cn/pypi/<pkg>/json) is stale (years behind), so it is not used.
PYPI_FILES = "https://files.pythonhosted.org/packages/"
SOURCES = [
    {"name": "pypi.org", "json": "https://pypi.org/pypi/{pkg}/json", "files": PYPI_FILES},
    {"name": "mirrors.aliyun.com", "json": "https://mirrors.aliyun.com/pypi/web/pypi/{pkg}/json",
     "files": "https://mirrors.aliyun.com/pypi/packages/"},
    {"name": "mirrors.cloud.tencent.com", "json": "https://mirrors.cloud.tencent.com/pypi/pypi/{pkg}/json",
     "files": "https://mirrors.cloud.tencent.com/pypi/packages/"},
    {"name": "mirrors.ustc.edu.cn", "json": "https://mirrors.ustc.edu.cn/pypi/json/{pkg}",
     "files": "https://mirrors.ustc.edu.cn/pypi/packages/"},
]

_lock = threading.RLock()
_apply_lock = threading.Lock()              # one apply_updates() at a time, GUI and scheduler alike
_preferred_source: Optional[int] = None     # index into SOURCES that worked last time
_latest_cache: dict = {}                    # import name -> wheel info from the last check()


# ====================================================================== path / metadata guards
def _valid_version(v) -> bool:
    s = str(v or "")
    return bool(_VERSION_RE.fullmatch(s)) and ".." not in s and len(s) <= 64


def _safe_wheel_name(filename) -> str:
    """The bare file name of a wheel from metadata (no directory part), or ValueError."""
    name = os.path.basename(str(filename or "").replace("\\", "/"))
    if not _WHEEL_NAME_RE.fullmatch(name):
        raise ValueError(f"wheel 文件名非法: {str(filename)[:80]!r}")
    return name


def _is_inside(base, target) -> bool:
    """True when ``target`` is a strict descendant of ``base`` (after resolving, case-folded)."""
    try:
        b = os.path.normcase(os.path.realpath(str(base)))
        t = os.path.normcase(os.path.realpath(str(target)))
        return t != b and os.path.commonpath([b, t]) == b
    except (ValueError, OSError):
        return False


def _check_inside(base, target) -> None:
    if not _is_inside(base, target):
        raise ValueError(f"目标目录不在 extractors 目录内: {target}")


# ====================================================================== record helpers
def _record_path() -> Path:
    return extractors_dir() / RECORD


def _read_record() -> dict:
    """{"gallery_dl": {"version", "dir", "status": "ok"|"bad", "previous": {...}|None}, ...} (may be {})."""
    try:
        p = _record_path()
        if not p.exists():
            return {}
        data = json.loads(p.read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_record(rec: dict) -> None:
    """v0.44: durable atomic write (core.durable: temp file, flush + fsync, replace, busy retry) so a worker
    starting mid-write never sees a half file and a power cut leaves the old or the new record, never a cut one."""
    atomic_write_text(_record_path(), json.dumps(rec, ensure_ascii=False, indent=2))


def _mark_bad(pkg: str, reason: str, d: Optional[str] = None) -> None:
    """Mark the recorded entry of ``pkg`` bad -- only if it is the entry that points at ``d``
    (so a test of some other directory never touches the active record)."""
    with _lock:
        try:
            rec = _read_record()
            e = rec.get(pkg)
            if isinstance(e, dict) and (d is None or os.path.basename(os.path.normpath(d)) == e.get("dir")):
                e["status"] = "bad"
                e["error"] = reason[:500]
                _write_record(rec)
            log.warning("updater: %s marked bad: %s", pkg, reason)
        except Exception:
            pass


def _entry_dir(entry: dict) -> Optional[Path]:
    """Directory of a record entry, or None if it is unusable."""
    try:
        if not isinstance(entry, dict) or entry.get("status") != "ok":
            return None
        d = extractors_dir() / str(entry.get("dir") or "")
        if not str(entry.get("dir") or "") or not d.is_dir():
            return None
        return d
    except Exception:
        return None


def _pkg_dir_ok(d: Path, pkg: str) -> bool:
    return (d / pkg / "__init__.py").is_file()


# ====================================================================== the finder
class _GuardedLoader(importlib.abc.Loader):
    """Wraps the real loader of the updated top-level package.  If executing it fails, mark the
    record bad and transparently fall back to the bundled package for this process too."""

    def __init__(self, finder: "_UpdatedFinder", inner, pkg: str):
        self._finder, self._inner, self._pkg = finder, inner, pkg

    def create_module(self, spec):
        return self._inner.create_module(spec)

    def exec_module(self, module):
        try:
            self._inner.exec_module(module)
        except Exception as e:  # noqa: BLE001
            reason = f"{type(e).__name__}: {e}"
            self._finder._failed(self._pkg, reason)
            for name in [n for n in sys.modules if n == self._pkg or n.startswith(self._pkg + ".")]:
                sys.modules.pop(name, None)
            fallback = importlib.import_module(self._pkg)          # bundled copy
            # _load_unlocked() returns sys.modules[spec.name] after exec_module(); hand it the fallback.
            sys.modules[self._pkg] = fallback

    def __getattr__(self, item):                                   # get_code, get_source, is_package ...
        return getattr(self._inner, item)


class _UpdatedFinder(importlib.abc.MetaPathFinder):
    """Meta-path finder that redirects the top-level names in ``dirs`` to unpacked wheels."""

    def __init__(self, dirs: dict[str, str], record: bool = True):
        self.dirs = dict(dirs)
        self.record = record                  # False for an import test: never touch current.json
        self.errors: dict[str, str] = {}      # pkg -> why it fell back to the bundled copy

    def __repr__(self):
        return f"COZONEUpdatedFinder({self.dirs})"

    def _failed(self, pkg: str, reason: str) -> None:
        d = self.dirs.pop(pkg, None)
        self.errors[pkg] = reason
        if self.record and d:
            _mark_bad(OWNERS.get(pkg, pkg), reason, d)      # (v0.14: a broken companion marks its owner's record)
        else:
            log.warning("updater: %s failed in %s: %s", pkg, d, reason)

    def find_spec(self, fullname, path=None, target=None):
        d = self.dirs.get(fullname)
        if d is None:                       # submodules carry the parent's __path__: PathFinder handles them
            return None
        try:
            spec = importlib.machinery.PathFinder.find_spec(fullname, [d])
            if spec is None or spec.loader is None:
                raise ImportError(f"{fullname} not found in {d}")
            spec.loader = _GuardedLoader(self, spec.loader, fullname)
            return spec
        except Exception as e:  # noqa: BLE001
            self._failed(fullname, f"{type(e).__name__}: {e}")
            return None

    def invalidate_caches(self):
        pass


def _install_finder(dirs: dict[str, str], record: bool = True) -> Optional[_UpdatedFinder]:
    for f in list(sys.meta_path):           # idempotent
        if isinstance(f, _UpdatedFinder):
            sys.meta_path.remove(f)
    if not dirs:
        return None
    finder = _UpdatedFinder(dirs, record=record)
    sys.meta_path.insert(0, finder)
    for d in dirs.values():
        sys.path_importer_cache.pop(d, None)
    importlib.invalidate_caches()
    return finder


def bootstrap() -> None:
    """Make recorded updated packages win over the bundled ones.  Never raises."""
    try:
        rec = _read_record()
        dirs: dict[str, str] = {}
        for pkg in PACKAGES:
            e = rec.get(pkg)
            if not isinstance(e, dict):
                continue
            if e.get("status") != "ok":
                continue
            d = _entry_dir(e)
            if d is None or not _pkg_dir_ok(d, pkg):
                _mark_bad(pkg, "目录缺失或不完整", str(extractors_dir() / str(e.get("dir") or "")))
                continue
            if pkg in sys.modules:                  # too late for this process
                log.warning("updater: %s already imported before bootstrap()", pkg)
                continue
            dirs[pkg] = str(d)
            dirs.update(_companion_dirs(pkg, d))     # v0.14: yt_dlp_ejs from the same folder
        _install_finder(dirs)
    except Exception as e:  # noqa: BLE001
        log.warning("updater.bootstrap failed: %s", e)


def _companion_dirs(pkg: str, d: Path) -> dict[str, str]:
    """v0.14: {companion: dir} for the companion package unpacked beside ``pkg`` in ``d`` (not yet imported here)."""
    comp = COMPANIONS.get(pkg)
    if not comp or not _pkg_dir_ok(d, comp):
        return {}
    if comp in sys.modules:
        log.warning("updater: %s already imported before bootstrap()", comp)
        return {}
    return {comp: str(d)}


def active_dirs() -> dict[str, str]:
    """{pkg: dir} of the updated packages currently routed by the finder (empty if none)."""
    for f in sys.meta_path:
        if isinstance(f, _UpdatedFinder):
            return dict(f.dirs)
    return {}


# ====================================================================== versions
def _vkey(v: str) -> tuple:
    """Order key for PEP 440-ish versions ('2026.10.26', '1.32.19', '2026.9.27.232945.dev0')."""
    m = re.match(r"^\s*v?(\d+(?:\.\d+)*)(.*)$", str(v or ""))
    if not m:
        return ((0,) * 6, -2, ())
    nums = [int(x) for x in m.group(1).split(".")]
    nums = tuple((nums + [0] * 6)[:6])
    rest = m.group(2).lower()
    pre = -1 if re.search(r"(dev|a|b|rc|alpha|beta|pre)\d*", rest) else 0
    return (nums, pre, tuple(int(x) for x in re.findall(r"\d+", rest)))


def version_newer(a: str, b: str) -> bool:
    """True if version a is newer than b."""
    return _vkey(a) > _vkey(b)


def _bundled_search_path() -> list[str]:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return [sys._MEIPASS]
    try:
        ex = os.path.normcase(str(extractors_dir()))
    except Exception:
        ex = None
    out = []
    for p in sys.path:
        if not p:
            p = os.getcwd()
        if ex and os.path.normcase(os.path.abspath(p)).startswith(ex):
            continue
        out.append(p)
    return out


def _version_from_path(pkg: str, search_path: list[str]) -> Optional[str]:
    """Read <pkg>.version.__version__ by executing only that tiny module (no package import).
    Works with the frozen PYZ loader too (it implements get_code)."""
    try:
        spec = importlib.machinery.PathFinder.find_spec(pkg, search_path)
        if spec is None or not spec.submodule_search_locations:
            return None
        locs = list(spec.submodule_search_locations)
        vspec = importlib.machinery.PathFinder.find_spec(pkg + ".version", locs)
        if vspec is None or vspec.loader is None:
            return None
        code = vspec.loader.get_code(pkg + ".version")
        ns = {"__name__": pkg + ".version", "__file__": vspec.origin}
        exec(code, ns)
        v = ns.get("__version__")
        return str(v) if v else None
    except Exception:
        return None


_bundled_cache: dict[str, Optional[str]] = {}


def bundled_version(pkg: str) -> Optional[str]:
    """Version of the copy shipped with the app (even if an update is active)."""
    if pkg not in _bundled_cache:
        v = _version_from_path(pkg, _bundled_search_path())
        if v is None:   # last resort: import it (only if nothing updated is active for it)
            try:
                if pkg not in active_dirs():
                    v = str(importlib.import_module(pkg + ".version").__version__)
            except Exception:
                v = None
        _bundled_cache[pkg] = v
    return _bundled_cache[pkg]


def recorded_dirs() -> dict[str, str]:
    """{pkg: dir} of the usable updated packages in current.json = what a *new* worker process will use."""
    out = {}
    rec = _read_record()
    for pkg in PACKAGES:
        d = _entry_dir(rec.get(pkg))
        if d is not None and _pkg_dir_ok(d, pkg):
            out[pkg] = str(d)
    return out


def active_versions() -> dict[str, tuple[str, str]]:
    """{pkg: (version, "内置"|"已更新")} for what new tasks will use.  Based on current.json (every
    task is a new process that reads it), not on what this process happens to have imported."""
    out = {}
    dirs = recorded_dirs()
    rec = _read_record()
    for pkg in PACKAGES:
        if pkg in dirs:
            e = rec.get(pkg) or {}
            v = e.get("version") or _version_from_path(pkg, [dirs[pkg]]) or "?"
            out[pkg] = (str(v), UPDATED)
        else:
            out[pkg] = (bundled_version(pkg) or "?", BUILTIN)
    return out


def recorded_versions() -> dict[str, tuple[str, str]]:
    """v0.18: what :func:`active_versions` says, but never importing a kernel (the GUI thread's 平台 page): an updated
    package's version from current.json, else the bundled copy's version module read alone, else '?'."""
    out = {}
    dirs = recorded_dirs()
    rec = _read_record()
    for pkg in PACKAGES:
        if pkg in dirs:
            e = rec.get(pkg) or {}
            out[pkg] = (str(e.get("version") or _version_from_path(pkg, [dirs[pkg]]) or "?"), UPDATED)
        else:
            v = _bundled_cache.get(pkg) or _version_from_path(pkg, _bundled_search_path())
            out[pkg] = (str(v or "?"), BUILTIN)
    return out


# ====================================================================== network
def _proxies() -> Optional[dict]:
    try:
        p = Settings.load().effective_proxy()
    except Exception:
        p = None
    return {"http": p, "https": p} if p else None


def _session():
    import requests  # bundled; lazy so bootstrap() stays cheap

    s = requests.Session()
    s.trust_env = False                       # proxy comes from our settings only
    s.headers["User-Agent"] = "COZONE-updater (+https://pypi.org)"
    return s


def _fetch_metadata(pkg: str) -> tuple[dict, dict]:
    """Return (pypi_json, source) trying pypi.org then the China mirrors; with the configured proxy
    first, then (if a proxy is set) once more without it."""
    global _preferred_source
    proxies = _proxies()
    name = PACKAGES[pkg]
    order = list(range(len(SOURCES)))
    if _preferred_source is not None and _preferred_source in order:
        order.remove(_preferred_source)
        order.insert(0, _preferred_source)
    attempts = [(i, proxies) for i in order] + ([(i, None) for i in order] if proxies else [])
    errors = []
    with _session() as s:
        for i, px in attempts:
            src = SOURCES[i]
            try:
                data = _fetch_one(s, src, name, px)
                _preferred_source = i
                return data, src
            except Exception as e:  # noqa: BLE001
                errors.append(f"{src['name']}: {type(e).__name__}: {str(e)[:120]}")
    raise ConnectionError("; ".join(errors) or "no sources")


def _fetch_one(s, src: dict, name: str, proxies: Optional[dict]) -> dict:
    """The PyPI JSON of project ``name`` from one source (raises on any problem)."""
    r = s.get(src["json"].format(pkg=name), timeout=TIMEOUT, proxies=proxies)
    r.raise_for_status()
    data = r.json()
    if not isinstance(data, dict) or "info" not in data or "version" not in data["info"]:
        raise ValueError("unexpected JSON")
    return data


def _canonical_digest(pkg: str, filename: str) -> tuple[Optional[str], Optional[str]]:
    """``(sha256, error)`` of ``filename`` as listed by the canonical source (pypi.org).

    ``(None, None)``   pypi.org is not reachable (or not configured) -> caller falls back
    ``(None, msg)``    pypi.org answered but does not list that file -> the mirror offers
                       something PyPI does not: refuse the update
    """
    src = next((s for s in SOURCES if s.get("name") == CANONICAL), None)
    if src is None:
        return None, None
    proxies = _proxies()
    try:
        with _session() as s:
            try:
                data = _fetch_one(s, src, PACKAGES[pkg], proxies)
            except Exception:  # noqa: BLE001
                if not proxies:
                    raise
                data = _fetch_one(s, src, PACKAGES[pkg], None)
    except Exception as e:  # noqa: BLE001
        log.warning("updater: %s unreachable (%s: %s); the mirror's sha256 will be used",
                    CANONICAL, type(e).__name__, str(e)[:120])
        return None, None
    for f in data.get("urls") or []:
        if str(f.get("filename", "")) == filename:
            sha = (f.get("digests") or {}).get("sha256")
            if sha:
                return str(sha).lower(), None
            break
    return None, f"{CANONICAL} 未列出 {filename}（镜像提供的文件与 PyPI 不一致）"


def _pick_wheel(data: dict) -> Optional[dict]:
    for f in data.get("urls") or []:
        fn = str(f.get("filename", ""))
        if f.get("packagetype") == "bdist_wheel" and fn.endswith("py3-none-any.whl") and not f.get("yanked"):
            sha = (f.get("digests") or {}).get("sha256")
            if sha and f.get("url"):
                return {"filename": fn, "url": f["url"], "sha256": sha.lower(), "size": f.get("size")}
    return None


# ====================================================================== v0.14: yt-dlp's yt-dlp-ejs
_REQ_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*\(?([^;)]*)\)?")
METADATA_MAX = 2 * 1024 * 1024


def _norm_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", str(name or "")).lower()


def wheel_metadata(whl: Path, pkg: str) -> str:
    """The METADATA text of the wheel ``whl`` of ``pkg`` ('' when it has none)."""
    with zipfile.ZipFile(whl) as z:
        for info in z.infolist():
            parts = info.filename.replace("\\", "/").split("/")
            if (len(parts) == 2 and parts[1] == "METADATA" and parts[0].endswith(".dist-info")
                    and _norm_name(parts[0].split("-", 1)[0]) == _norm_name(pkg) and info.file_size <= METADATA_MAX):
                return z.read(info).decode("utf-8", "replace")
    return ""


_EXTRA_RE = re.compile(r";.*\bextra\s*==", re.I)


def requirements(metadata: str, extras: bool = True) -> list[tuple[str, list[tuple[str, str]]]]:
    """``[(normalised project name, [(operator, version), ...]), ...]`` of the ``Requires-Dist`` lines of a METADATA
    text (markers ignored; v0.14 review core-1: ``extras`` False leaves out the lines of an optional extra -
    ``; extra == 'deno'``)."""
    out = []
    for line in metadata.splitlines():
        if not line.lower().startswith("requires-dist:"):
            continue
        if not extras and _EXTRA_RE.search(line):
            continue
        m = _REQ_RE.match(line.split(":", 1)[1])
        if not m:
            continue
        specs = []
        for s in m.group(2).split(","):
            sm = re.match(r"^\s*(===|==|>=|<=|~=|!=|>|<)\s*([^\s,]+)\s*$", s)
            if sm:
                specs.append((sm.group(1), sm.group(2)))
        out.append((_norm_name(m.group(1)), specs))
    return out


def ejs_pin(metadata: str) -> Optional[str]:
    """The yt-dlp-ejs version a yt-dlp METADATA pins (``yt-dlp-ejs==X``), None when it pins none; ValueError when it
    pins two different ones or a version that is no version."""
    pins = {v for name, specs in requirements(metadata) if name == "yt-dlp-ejs" for op, v in specs if op == "=="}
    if len(pins) > 1:
        raise ValueError(f"METADATA 锁定了多个 yt-dlp-ejs 版本：{', '.join(sorted(pins))}")
    pin = next(iter(pins), None)
    if pin is not None and not _valid_version(pin):
        raise ValueError(f"yt-dlp-ejs 版本号非法: {pin[:60]!r}")
    return pin


def deno_minimum(metadata: str) -> Optional[str]:
    """The highest ``deno>=`` / ``deno>`` version a METADATA requires (None when it names none).  v0.14 review core-1:
    not the optional extras' - yt-dlp 2026.10.26's ``deno>=2.9.8; extra == 'deno'`` names the newest deno of its day,
    not what it needs (``DenoJsRuntime.MIN_SUPPORTED_VERSION``, :func:`wheel_deno_minimum`)."""
    found = [v for name, specs in requirements(metadata, extras=False) if name == "deno"
             for op, v in specs if op in (">=", ">")]
    return max(found, key=_vkey) if found else None


def wheel_deno_minimum(whl: Path) -> Optional[str]:
    """v0.14 review core-1: ``DenoJsRuntime.MIN_SUPPORTED_VERSION`` of the yt-dlp in the wheel ``whl`` ('2.3.0'), read
    from its ``yt_dlp/utils/_jsruntime.py`` without running anything; None when it cannot be read (the import test's
    ``deno_gate`` checks the imported value anyway)."""
    import ast

    try:
        with zipfile.ZipFile(whl) as z:
            info = z.getinfo("yt_dlp/utils/_jsruntime.py")
            if info.file_size > METADATA_MAX:
                return None
            tree = ast.parse(z.read(info).decode("utf-8", "replace"))
    except (KeyError, OSError, ValueError, SyntaxError, RecursionError, MemoryError, zipfile.BadZipFile):
        return None
    for node in tree.body:
        if not (isinstance(node, ast.ClassDef) and node.name == "DenoJsRuntime"):
            continue
        for st in node.body:
            if isinstance(st, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "MIN_SUPPORTED_VERSION"
                                                  for t in st.targets):
                try:
                    v = ast.literal_eval(st.value)
                except (ValueError, TypeError, SyntaxError, RecursionError, MemoryError):
                    return None
                if isinstance(v, tuple) and v and all(
                        isinstance(x, int) and not isinstance(x, bool) and 0 <= x < 10 ** 6 for x in v):
                    return ".".join(str(x) for x in v)
                return None
    return None


def bundled_deno_version() -> str:
    """The deno this COZONE runs YouTube's solver with ('' when there is none): engines/js_runtime."""
    try:
        from ..engines import js_runtime

        return str(js_runtime.deno_version() or "") if js_runtime.deno_path() else ""
    except Exception:  # noqa: BLE001
        return ""


def bundled_ejs_version() -> str:
    """The yt-dlp-ejs the app ships ('' when it ships none): its dist-info, nothing imported."""
    try:
        import importlib.metadata as md

        return str(md.version("yt-dlp-ejs"))
    except Exception:  # noqa: BLE001
        return ""


def _major_minor(v: str) -> tuple:
    return _vkey(v)[0][:2]


def _legacy_unpaired() -> Optional[str]:
    """v0.14: the yt-dlp-ejs version the active updated yt-dlp pins when it was installed without it (by v0.13) and the
    bundled one is not that version - the next update brings the pair; None otherwise."""
    try:
        e = _read_record().get("yt_dlp")
        d = _entry_dir(e) if isinstance(e, dict) else None
        if d is None or e.get("ejs") or _pkg_dir_ok(d, EJS):
            return None
        meta = ""
        for info in d.glob("yt_dlp-*.dist-info/METADATA"):
            meta = info.read_text("utf-8", "replace")
            break
        pin = ejs_pin(meta) if meta else None
        return pin if pin and pin != bundled_ejs_version() else None
    except Exception:  # noqa: BLE001
        return None


def _release_url(src: dict, name: str, version: str) -> Optional[str]:
    """The JSON of one release of ``name`` at ``src`` (``…/{pkg}/{version}/json``), None when its API has no such
    form."""
    tpl = str(src.get("json") or "")
    if "{pkg}/json" not in tpl:
        return None
    return tpl.replace("{pkg}/json", "{pkg}/{version}/json").format(pkg=name, version=version)


class _NoRelease(ValueError):
    """The source answered, but it has no such release (``_fetch_release_one``)."""


def _fetch_release_one(s, src: dict, name: str, version: str, proxies: Optional[dict]) -> dict:
    """``{"info": {"version"}, "urls": [...]}`` of release ``version`` of project ``name`` at one source."""
    url = _release_url(src, name, version)
    if url:
        try:
            r = s.get(url, timeout=TIMEOUT, proxies=proxies)
            r.raise_for_status()
            data = r.json()
            if isinstance(data, dict) and str((data.get("info") or {}).get("version")) == version:
                return {"info": {"version": version}, "urls": list(data.get("urls") or [])}
        except Exception:  # noqa: BLE001 - try the project JSON
            pass
    data = _fetch_one(s, src, name, proxies)
    if str(data["info"]["version"]) == version:
        return {"info": {"version": version}, "urls": list(data.get("urls") or [])}
    files = (data.get("releases") or {}).get(version)
    if isinstance(files, list) and files:
        return {"info": {"version": version}, "urls": files}
    raise _NoRelease(f"{src['name']} 没有 {name} {version}")


def _canonical_release_digest(name: str, version: str, filename: str) -> tuple[Optional[str], Optional[str]]:
    """Like ``_canonical_digest``, for one release of ``name``.  pypi.org answering without that release is a refusal
    as well (``(None, msg)``), not an unreachable pypi.org."""
    src = next((s for s in SOURCES if s.get("name") == CANONICAL), None)
    if src is None:
        return None, None
    proxies = _proxies()
    try:
        with _session() as s:
            try:
                data = _fetch_release_one(s, src, name, version, proxies)
            except _NoRelease:
                raise
            except Exception:  # noqa: BLE001
                if not proxies:
                    raise
                data = _fetch_release_one(s, src, name, version, None)
    except _NoRelease:
        return None, f"{CANONICAL} 没有 {name} {version}（镜像提供的版本与 PyPI 不一致）"
    except Exception as e:  # noqa: BLE001
        log.warning("updater: %s unreachable for %s %s (%s: %s); the mirror's sha256 will be used",
                    CANONICAL, name, version, type(e).__name__, str(e)[:120])
        return None, None
    for f in data.get("urls") or []:
        if str(f.get("filename", "")) == filename:
            sha = (f.get("digests") or {}).get("sha256")
            if sha:
                return str(sha).lower(), None
            break
    return None, f"{CANONICAL} 未列出 {filename}（镜像提供的文件与 PyPI 不一致）"


def companion_wheel(comp: str, version: str) -> dict:
    """``{"version", "wheel", "source"}`` for release ``version`` of the companion package ``comp`` (yt_dlp_ejs): the
    sources in the usual order, the sha256 from pypi.org when another source answered.  Raises with the reason."""
    global _preferred_source
    name = COMPANION_PROJECTS[comp]
    proxies = _proxies()
    order = list(range(len(SOURCES)))
    if _preferred_source is not None and _preferred_source in order:
        order.remove(_preferred_source)
        order.insert(0, _preferred_source)
    attempts = [(i, proxies) for i in order] + ([(i, None) for i in order] if proxies else [])
    errors = []
    with _session() as s:
        for i, px in attempts:
            src = SOURCES[i]
            try:
                data = _fetch_release_one(s, src, name, version, px)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{src['name']}: {type(e).__name__}: {str(e)[:120]}")
                continue
            wheel = _pick_wheel(data)
            if not wheel:
                errors.append(f"{src['name']}: 没有 {name} {version} 的纯 Python wheel")
                continue
            wheel["filename"] = _safe_wheel_name(wheel["filename"])
            if not _norm_name(wheel["filename"]).startswith(_norm_name(f"{comp}-{version}-")):
                raise ValueError(f"{src['name']} 给出的文件不是 {name} {version}: {wheel['filename'][:80]}")
            wheel["digest_source"] = src["name"]
            if src["name"] != CANONICAL:
                sha, err = _canonical_release_digest(name, version, wheel["filename"])
                if err:
                    raise ValueError(err)
                if sha:
                    wheel["sha256"], wheel["digest_source"] = sha, CANONICAL
                else:
                    log.warning("updater: %s sha256 for %s comes from %s (%s unreachable)",
                                name, wheel["filename"], src["name"], CANONICAL)
            _preferred_source = i
            return {"version": version, "wheel": wheel, "source": src}
    raise ConnectionError("; ".join(errors) or "no sources")


class UpdateRefused(Exception):
    """v0.14: this update is not installed (the version in use stays); ``str(e)`` says why, in Chinese.  v0.14 review
    core-1: ``lasting`` - the same version is refused again whenever it is tried with this COZONE (what it needs, not
    a network error): it is no longer offered (:func:`held_back`)."""

    def __init__(self, msg: str = "", lasting: bool = False):
        super().__init__(msg)
        self.lasting = bool(lasting)


REFUSED_FILE = "refused.json"


def _refusals() -> dict:
    try:
        d = json.loads((extractors_dir() / REFUSED_FILE).read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _remember_refusal(pkg: str, version: str, reason: str) -> None:
    """v0.14 review core-1: a lasting refusal of ``version`` of ``pkg``, with the deno and ejs it was judged against."""
    try:
        d = _refusals()
        d[pkg] = {"version": str(version), "reason": str(reason)[:300], "deno": bundled_deno_version(),
                  "ejs": bundled_ejs_version()}
        p = extractors_dir() / REFUSED_FILE
        tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False), "utf-8")
        os.replace(tmp, p)
    except OSError:
        pass


def held_back(pkg: str, latest) -> str:
    """Why ``latest`` of ``pkg`` is not offered ('' = it is): this COZONE refused that very version for good (the
    same bundled deno and yt-dlp-ejs; a new COZONE or a newer version is offered again)."""
    r = _refusals().get(pkg)
    if not isinstance(r, dict) or not latest or str(r.get("version")) != str(latest):
        return ""
    if r.get("deno") != bundled_deno_version() or r.get("ejs") != bundled_ejs_version():
        return ""
    return str(r.get("reason") or "")


def _hold(pkg: str, item: dict) -> None:
    """``item`` of check() / refresh_cached(): an update this COZONE refused for good is no update (its note says
    why, once, instead of an offer that fails every time)."""
    why = held_back(pkg, item.get("latest")) if item.get("update_available") else ""
    if why:
        item["update_available"] = False
        item["note"] = f"{item.get('latest')} 不能安装：{why}"


def _companion_for(pkg: str, version: str, whl: Path, tmp: Path, cb: Callable[[int, str], None], base_pct: int,
                   span: int) -> Optional[dict]:
    """v0.14: what the downloaded (verified) wheel ``whl`` of ``pkg`` needs beside it: refuses a yt-dlp that needs a
    deno newer than the bundled one, and downloads the yt-dlp-ejs it pins -> ``{"name", "version", "whl",
    "digest_source"}`` (None when it pins none).  v0.14 review core-1: what it needs of deno is its
    ``DenoJsRuntime.MIN_SUPPORTED_VERSION`` (read from the wheel) and a ``deno>=`` outside any extra."""
    label = LABELS.get(pkg, pkg)
    keep = f"暂不更新 {label}，继续使用当前版本"
    meta = wheel_metadata(whl, PACKAGES.get(pkg, pkg))
    if not meta:
        raise UpdateRefused(f"{label} {version} 的 wheel 里没有 METADATA：{keep}", lasting=True)
    found = [v for v in (deno_minimum(meta), wheel_deno_minimum(whl) if pkg == "yt_dlp" else None) if v]
    need, have = (max(found, key=_vkey) if found else None), bundled_deno_version()
    if need and have and version_newer(need, have):
        raise UpdateRefused(f"新版 {label} {version} 需要 deno ≥ {need}，内置的是 {have}：{keep}", lasting=True)
    try:
        pin = ejs_pin(meta)
    except ValueError as e:
        raise UpdateRefused(f"{e}：{keep}", lasting=True) from e
    if pin is None:
        return None
    comp = COMPANIONS[pkg]
    project = COMPANION_PROJECTS[comp]
    cb(base_pct, f"获取配套的 {project} {pin}…")
    try:
        rel = companion_wheel(comp, pin)
    except Exception as e:  # noqa: BLE001
        raise UpdateRefused(f"新版 {label} {version} 需要 {project} {pin}，但无法获取（{str(e)[:200]}）：{keep}") from e
    dest = tmp / f"{os.getpid()}-{uuid.uuid4().hex[:8]}-{rel['wheel']['filename']}"
    try:
        _download(rel["wheel"], rel["source"], dest, cb, base_pct, span)
    except Exception as e:  # noqa: BLE001
        try:
            dest.unlink()
        except OSError:
            pass
        raise UpdateRefused(f"新版 {label} {version} 需要的 {project} {pin} 下载或校验失败（{str(e)[:200]}）："
                            f"{keep}") from e
    return {"name": comp, "version": pin, "whl": dest,
            "digest_source": rel["wheel"].get("digest_source") or rel["source"].get("name")}


def _unpack_companion(whl: Path, target: Path, comp: str, base: Optional[Path] = None) -> None:
    """Extract the companion wheel ``whl`` into the existing folder ``target`` (beside its owner): only ``comp/`` and
    its ``*.dist-info`` may be in it, nothing else is written or replaced."""
    if base is not None:
        _check_inside(base, target)
    root = os.path.realpath(target)
    with zipfile.ZipFile(whl) as z:
        names = [i.filename.replace("\\", "/") for i in z.infolist()]
        for name in names:
            parts = name.split("/")
            if not name or name.startswith("/") or ".." in parts or ":" in parts[0]:
                raise ValueError(f"wheel 含有非法路径: {name}")
            top = parts[0]
            info_dir = top.endswith(".dist-info") and _norm_name(top.split("-", 1)[0]) == _norm_name(comp)
            if top != comp and not info_dir:
                raise ValueError(f"{COMPANION_PROJECTS.get(comp, comp)} wheel 含有别的包的文件: {name[:80]}")
            out = os.path.realpath(os.path.join(root, *parts))
            if os.path.commonpath([root, out]) != root:
                raise ValueError(f"wheel 含有非法路径: {name}")
        if (Path(root) / comp).exists():
            raise ValueError(f"{target.name} 里已有 {comp}")
        for info in z.infolist():
            z.extract(info, root)
    if not _pkg_dir_ok(target, comp):
        raise ValueError(f"wheel 中没有 {comp}/__init__.py")


def _flag_unpaired(pkg: str, item: dict, have_wheel: bool) -> None:
    """v0.14: an updated yt-dlp installed without its yt-dlp-ejs (by v0.13) whose pin the bundled ejs is not: the latest
    version (not older than the current one) counts as an update, so its pair comes with it."""
    if pkg not in COMPANIONS or item.get("update_available") or not have_wheel:
        return
    cur, latest = str(item.get("current") or "?"), str(item.get("latest") or "")
    if cur == "?" or not latest or version_newer(cur, latest):
        return
    pin = _legacy_unpaired()
    if pin:
        item["update_available"] = True
        item["note"] = f"补装配套的 yt-dlp-ejs（当前的 yt-dlp 需要 {pin}）"


def check() -> dict:
    """Latest versions from PyPI.  Shape:
    {"gallery_dl": {"current", "latest", "update_available", "bundled", "source"}, "yt_dlp": {...},
     "error": str|None}.  'current' is the version new tasks use right now."""
    out: dict = {"error": None}
    errs = []
    _prune_stale()
    active = active_versions()
    for pkg in PACKAGES:
        cur, source_kind = active[pkg]
        item = {"current": cur, "latest": None, "update_available": False,
                "bundled": bundled_version(pkg), "source": source_kind}
        try:
            data, src = _fetch_metadata(pkg)
            latest = str(data["info"]["version"])
            if not _valid_version(latest):
                raise ValueError(f"版本号非法: {latest[:60]!r}")
            wheel = _pick_wheel(data)
            item["latest"] = latest
            item["mirror"] = src["name"]
            item["update_available"] = bool(wheel) and cur != "?" and version_newer(latest, cur)
            _flag_unpaired(pkg, item, bool(wheel))
            _hold(pkg, item)
            if wheel:
                wheel["filename"] = _safe_wheel_name(wheel["filename"])
                wheel["digest_source"] = src["name"]
                if src["name"] != CANONICAL:
                    # a mirror answered: prefer PyPI's own digest for the same file when reachable
                    sha, err = _canonical_digest(pkg, wheel["filename"])
                    if err:
                        raise ValueError(err)
                    if sha:
                        wheel["sha256"], wheel["digest_source"] = sha, CANONICAL
                    else:
                        log.warning("updater: %s sha256 for %s comes from %s (%s unreachable)",
                                    LABELS[pkg], wheel["filename"], src["name"], CANONICAL)
                item["digest_source"] = wheel["digest_source"]
                with _lock:
                    _latest_cache[pkg] = {"version": latest, "wheel": wheel, "source": src}
            else:
                item["update_available"] = False
                errs.append(f"{LABELS[pkg]} {latest}: 未找到纯 Python wheel")
        except Exception as e:  # noqa: BLE001
            item["update_available"] = False
            errs.append(f"{LABELS[pkg]}: {e}")
        out[pkg] = item
    if errs:
        out["error"] = "; ".join(errs)
    return out


# ====================================================================== apply
def _candidate_urls(wheel: dict, source: dict) -> list[str]:
    url = wheel["url"]
    urls = []
    if url.startswith(PYPI_FILES):
        tail = url[len(PYPI_FILES):]
        urls.append(source["files"] + tail)             # the source that answered, first
        for s in SOURCES:
            u = s["files"] + tail
            if u not in urls:
                urls.append(u)
    if url not in urls:
        urls.append(url)
    return urls


def _download(wheel: dict, source: dict, dest: Path, cb: Callable[[int, str], None], base: int, span: int) -> None:
    proxies = _proxies()
    expected = wheel["sha256"]
    size = int(wheel.get("size") or 0)
    errors = []
    with _session() as s:
        for url in _candidate_urls(wheel, source):
            host = url.split("/")[2]
            try:
                cb(base, f"下载 {wheel['filename']}（{host}）…")
                h = hashlib.sha256()
                got, last = 0, -1
                with s.get(url, stream=True, timeout=TIMEOUT, proxies=proxies) as r:
                    r.raise_for_status()
                    total = size or int(r.headers.get("Content-Length") or 0)
                    # v0.44: abort early -- over the declared size, or over the hard cap when none is declared
                    limit = min(size, MAX_WHEEL_BYTES) if size else MAX_WHEEL_BYTES
                    if total > limit:
                        raise ValueError(f"声明体积超过上限 {total} > {limit}")
                    with open(dest, "wb") as f:
                        for chunk in r.iter_content(1 << 16):
                            if not chunk:
                                continue
                            got += len(chunk)
                            if got > limit:
                                raise ValueError(f"下载体积超过上限（{got} > {limit}）")
                            f.write(chunk)
                            h.update(chunk)
                            if total:
                                pct = base + int(span * min(got, total) / total)
                                if pct != last:          # throttle: one callback per percent step
                                    last = pct
                                    cb(pct, f"下载 {wheel['filename']}  {got / 1e6:.1f}/{total / 1e6:.1f} MB")
                if h.hexdigest().lower() != expected:
                    raise ValueError("sha256 校验失败")
                if size and got != size:
                    raise ValueError(f"大小不符 {got} != {size}")
                return
            except Exception as e:  # noqa: BLE001
                errors.append(f"{host}: {type(e).__name__}: {str(e)[:100]}")
                try:
                    dest.unlink()
                except OSError:
                    pass
    raise ConnectionError("下载失败: " + "; ".join(errors))


def _unpack(whl: Path, target: Path, pkg: str, base: Optional[Path] = None) -> None:
    """Extract ``whl`` into ``target`` (replacing it).  With ``base`` given, ``target`` must lie
    strictly inside it -- nothing outside the extractors directory is ever removed."""
    if base is not None:
        _check_inside(base, target)
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    root = os.path.realpath(target)
    with zipfile.ZipFile(whl) as z:
        for info in z.infolist():
            name = info.filename.replace("\\", "/")
            if not name or name.startswith("/") or ".." in name.split("/"):
                raise ValueError(f"wheel 含有非法路径: {name}")
            out = os.path.realpath(os.path.join(root, *name.split("/")))
            if os.path.commonpath([root, out]) != root:
                raise ValueError(f"wheel 含有非法路径: {name}")
            z.extract(info, root)
    if not _pkg_dir_ok(target, pkg):
        raise ValueError(f"wheel 中没有 {pkg}/__init__.py")


def _compile_all(target: Path, pkg: str) -> None:
    """Byte-compile once (validates syntax; later worker start-ups skip the compile)."""
    import compileall

    ok = compileall.compile_dir(str(target / pkg), quiet=2, workers=1, force=False)
    if not ok:
        raise SyntaxError("字节码编译失败（源码有语法错误）")


def _import_test_command() -> tuple[list[str], Optional[str]]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--import-test"], None
    root = str(Path(__file__).resolve().parents[2])
    return [sys.executable, "-m", "cozone", "--import-test"], root


def _run_import_test(pkg: str, d: Path, version: str) -> None:
    """Spawn a fresh interpreter that routes ``pkg`` to ``d`` and imports/uses it."""
    cmd, cwd = _import_test_command()
    cmd = cmd + [pkg, str(d), version]
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, timeout=300, env=env, **kw)
    except subprocess.TimeoutExpired as e:
        raise RuntimeError("导入测试超时") from e
    out = (p.stdout or b"").decode("utf-8", "replace").strip().splitlines()
    err = (p.stderr or b"").decode("utf-8", "replace").strip()
    result = None
    for line in reversed(out):
        if line.startswith("@@IMPORT_TEST "):
            try:
                result = json.loads(line[len("@@IMPORT_TEST "):])
            except Exception:
                pass
            break
    if p.returncode != 0 or not result or not result.get("ok"):
        msg = (result or {}).get("error") or err[-800:] or f"exit code {p.returncode}"
        raise RuntimeError(f"导入测试失败: {msg}")


def contract_missing(pkg: str) -> list[str]:
    """v0.11: names COZONE's runtime wrappers need from ``pkg`` that the imported copy lacks
    (``engines/gdl_compat.py``); [] = compatible (or a package without a table)."""
    from ..engines import gdl_compat

    if pkg not in gdl_compat.TABLES:
        return []
    return gdl_compat.missing(pkg)


def _inside_dir(path, d) -> bool:
    """True when the file ``path`` lies in the folder ``d``, compared by whole path parts (a file in
    ``…-ejs0.8.10`` is not in ``…-ejs0.8.1``)."""
    return bool(path) and _is_inside(d, path)


def ejs_pairing(d: Optional[str] = None) -> str:
    """v0.14 (import test): the yt-dlp-ejs version the imported yt-dlp goes with; ImportError when there is none, when
    it is not the one in ``d`` while ``d`` has one, or when yt-dlp's own ejs version (``vendor._info.VERSION``, the
    scripts it accepts) differs from it in major.minor."""
    from yt_dlp.extractor.youtube.jsc._builtin.vendor import _info as vendor

    try:
        ejs = importlib.import_module(EJS)
    except ImportError as e:
        raise ImportError(f"没有 yt-dlp-ejs（YouTube 解题脚本）：{e}") from e
    have = str(getattr(ejs, "version", "") or "")
    if d is not None and _pkg_dir_ok(Path(d), EJS) and not _inside_dir(getattr(ejs, "__file__", ""), d):
        raise ImportError(f"{EJS} resolved to {getattr(ejs, '__file__', '')}, not {d}")
    if not have or _major_minor(have) != _major_minor(str(vendor.VERSION)):
        raise ImportError(f"yt-dlp 的解题脚本版本 {vendor.VERSION} 与 yt-dlp-ejs {have or '?'} 不配套")
    return have


def deno_gate() -> None:
    """v0.14 (import test): ImportError when the imported yt-dlp needs a deno newer than the bundled one
    (``DenoJsRuntime.MIN_SUPPORTED_VERSION``); nothing to check without a bundled deno."""
    from yt_dlp.utils._jsruntime import DenoJsRuntime

    have = bundled_deno_version()
    need = ".".join(str(x) for x in tuple(DenoJsRuntime.MIN_SUPPORTED_VERSION))
    if have and version_newer(need, have):
        raise ImportError(f"这个 yt-dlp 需要 deno ≥ {need}，内置的是 {have}")


# an empty player in the layout of YouTube's base.js: the solver parses it and solves nothing (an empty request)
EMPTY_PLAYER = "(function(g){}).call(this);"


class _QuietLog:
    def __init__(self):
        self.lines: list[str] = []

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        self.lines.append(str(msg))

    def error(self, msg):
        self.lines.append(str(msg))


def js_selftest(deno: str = "") -> dict:
    """v0.14: one offline run of yt-dlp's deno challenge solver - the yt-dlp-ejs scripts yt-dlp loads (it checks their
    version and hash) and an empty request - with the bundled deno (``engines/js_runtime``), started the way yt-dlp
    starts it (no file or network permission), its cache in a temporary folder.  For ``--native-probe js`` (the bundled
    yt-dlp) and the import test (a downloaded one).  -> ``{"ok", "deno" (version), "path", "ejs", "source" (where the
    scripts came from), "seconds", "note"}``; nothing raises."""
    import tempfile

    out = {"ok": False, "deno": "", "path": "", "ejs": "", "source": "", "seconds": 0.0, "note": ""}
    try:
        from ..engines import js_runtime

        deno = deno or js_runtime.deno_path()
    except Exception as e:  # noqa: BLE001
        out["note"] = f"js_runtime: {type(e).__name__}: {e}"
        return out
    out["path"] = deno
    if not deno:
        out["note"] = "没有找到 deno"
        return out
    keys = ("DENO_DIR", "DENO_NO_UPDATE_CHECK")
    saved = {k: os.environ.get(k) for k in keys}
    log_ = _QuietLog()
    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="og-deno-", ignore_cleanup_errors=True) as cache:
        os.environ.update({"DENO_DIR": cache, "DENO_NO_UPDATE_CHECK": "1"})
        try:
            import yt_dlp
            from yt_dlp.extractor.youtube.jsc._director import initialize_jsc_director

            params = {"quiet": True, "no_warnings": False, "noprogress": True, "logger": log_, "cachedir": False,
                      "js_runtimes": {"deno": {"path": deno}}, "remote_components": []}
            with yt_dlp.YoutubeDL(params) as ydl:
                director = initialize_jsc_director(ydl.get_info_extractor("Youtube"))
                prov = next((p for p in director.providers.values()
                             if getattr(p, "JS_RUNTIME_NAME", "") == "deno"), None)
                if prov is None:
                    raise RuntimeError("yt-dlp 没有 deno 解题器")
                info = prov.runtime_info
                if info is None:
                    raise RuntimeError("yt-dlp 认不出这个 deno（缺失或版本太旧）")
                out["deno"] = str(info.version or "")
                lib, core = prov._lib_script, prov._core_script     # (yt-dlp checks their version and hash)
                out["ejs"], out["source"] = str(core.version), str(core.source.value)
                if lib.source != core.source:
                    out["source"] += f" / {lib.source.value}"
                res = json.loads(prov._run_js_runtime(prov._construct_stdin(EMPTY_PLAYER, False, [])))
                if not isinstance(res, dict) or res.get("type") != "result" or res.get("responses") != []:
                    raise RuntimeError(f"解题脚本的回答不对：{str(res)[:160]}")
            out["ok"] = True
        except Exception as e:  # noqa: BLE001
            more = f"（{'；'.join(log_.lines)[-300:]}）" if log_.lines else ""
            out["note"] = f"{type(e).__name__}: {str(e)[:300]}{more}"
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
    out["seconds"] = round(time.perf_counter() - t0, 3)
    return out


def import_test_main(argv: list[str]) -> int:
    """Entry of the ``--import-test <pkg> <dir> <version>`` subprocess (see __main__.py).
    Runs *without* bootstrap() so only the directory under test is routed.
    v0.11: also the contract table (``contract_missing``): one missing name and the version is refused.
    v0.14 (yt-dlp): yt_dlp_ejs is routed to the same folder when it is there, and the pair is checked
    (``ejs_pairing``, ``deno_gate``, one offline solver run ``js_selftest``)."""
    result = {"ok": False}
    try:
        pkg, d, version = argv[0], argv[1], (argv[2] if len(argv) > 2 else None)
        if pkg not in PACKAGES:
            raise ValueError(f"unknown package {pkg}")
        dirs = {pkg: d}
        comp = COMPANIONS.get(pkg)
        if comp and _pkg_dir_ok(Path(d), comp):
            dirs[comp] = d
        finder = _install_finder(dirs, record=False)
        mod = importlib.import_module(pkg)
        if finder is not None and pkg in finder.errors:        # GuardedLoader fell back to the bundled copy
            raise ImportError(f"执行 {pkg} 失败: {finder.errors[pkg]}")
        if not _inside_dir(getattr(mod, "__file__", "") or "", d):
            raise ImportError(f"{pkg} resolved to {mod.__file__}, not {d}")
        vmod = importlib.import_module(pkg + ".version")
        got = str(getattr(vmod, "__version__", ""))
        if version and got != version:
            raise ImportError(f"version mismatch: {got} != {version}")
        extra: dict = {}
        if pkg == "yt_dlp":
            ydl = mod.YoutubeDL({"quiet": True, "no_warnings": True, "noprogress": True})
            from yt_dlp.extractor import gen_extractor_classes  # noqa: F401
            from yt_dlp.cookies import extract_cookies_from_browser  # noqa: F401
            ydl.close()
        else:
            from gallery_dl import config, extractor, job, output  # noqa: F401
            if extractor.find("https://www.instagram.com/instagram/") is None:
                raise ImportError("gallery_dl.extractor.find() returned None")
        missing = contract_missing(pkg)
        if missing:
            from ..engines.gdl_compat import describe

            raise ImportError(f"缺少当前版本所需的接口（{len(missing)} 项）：{describe(missing, 10)}")
        if pkg == "yt_dlp":
            if finder is not None and comp in finder.errors:
                raise ImportError(f"执行 {comp} 失败: {finder.errors[comp]}")
            extra["ejs"] = ejs_pairing(d)
            deno_gate()
            js = js_selftest()
            if js["path"] and not js["ok"]:
                raise ImportError(f"解题器自检失败：{js['note']}")
            extra["js"] = {k: js[k] for k in ("ok", "deno", "ejs", "source", "seconds", "note")}
        result = {"ok": True, "version": got, "file": mod.__file__, **extra}
    except BaseException as e:  # noqa: BLE001
        result = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    try:   # ASCII only: must survive any console code page (the parent decodes the JSON escapes)
        sys.stdout.write("@@IMPORT_TEST " + json.dumps(result, ensure_ascii=True) + "\n")
        sys.stdout.flush()
    except Exception:
        pass
    return 0 if result.get("ok") else 1


def _retire(d: Path) -> None:
    """Mark ``d`` as "was active until now" (its mtime) so _prune keeps it for PRUNE_GRACE."""
    try:
        if d.is_dir():
            os.utime(d, None)
    except OSError:
        pass


def _prune(pkg: str, keep: set[str]) -> None:
    """Remove unpacked versions of ``pkg`` except ``keep`` and those that were active (or
    installed) less than PRUNE_GRACE ago -- a worker started from them may still import lazily."""
    base = extractors_dir()
    now = time.time()
    for d in base.glob(f"{pkg}-*"):
        if not d.is_dir() or d.name in keep or not _is_inside(base, d):
            continue
        try:
            if PRUNE_GRACE > 0 and now - d.stat().st_mtime < PRUNE_GRACE:
                continue
        except OSError:
            continue
        shutil.rmtree(d, ignore_errors=True)


def _prune_stale() -> None:
    """Remove directories neither current nor previous that the grace period spared earlier
    (run at check time, i.e. at start-up and when the user opens the update dialog)."""
    try:
        rec = _read_record()
        for pkg in PACKAGES:
            e = rec.get(pkg) if isinstance(rec.get(pkg), dict) else {}
            keep = {str(e.get("dir") or "")}
            prev = e.get("previous") if isinstance(e.get("previous"), dict) else {}
            keep.add(str(prev.get("dir") or ""))
            _prune(pkg, keep - {""})
    except Exception as e:  # noqa: BLE001
        log.debug("updater: prune skipped: %s", e)


def apply_updates(progress_cb: Optional[Callable[[int, str], None]] = None, info: Optional[dict] = None) -> dict:
    """Download + verify + unpack + import-test + record every package with an update available.
    ``progress_cb(percent 0..100, message)`` is called from the calling thread.
    Returns {"gallery_dl": {"status": "updated"|"up_to_date"|"failed"|"busy", "version", "message"},
             "yt_dlp": {...}, "error": str|None}.

    Only one update runs at a time, process-wide (the dialog's QThread and the scheduler's
    automatic update share the same tmp / target directories and the record): a second caller
    gets ``{"error": BUSY, <pkg>: {"status": "busy"}}`` at once and does nothing."""
    cb = progress_cb or (lambda p, m: None)
    if not _apply_lock.acquire(blocking=False):
        cb(100, BUSY)
        return {"error": BUSY, **{pkg: {"status": "busy", "version": None, "message": "另一个更新正在进行"}
                                  for pkg in PACKAGES}}
    try:
        return _apply_updates(cb, info)
    finally:
        _apply_lock.release()


def _apply_updates(cb: Callable[[int, str], None], info: Optional[dict]) -> dict:
    if info is None or any(pkg not in _latest_cache for pkg in PACKAGES if (info.get(pkg) or {}).get("update_available")):
        cb(0, "正在检查最新版本…")
        info = check()
    result: dict = {"error": None}
    todo = [pkg for pkg in PACKAGES if (info.get(pkg) or {}).get("update_available") and pkg in _latest_cache]
    for pkg in PACKAGES:
        if pkg not in todo:
            result[pkg] = {"status": "up_to_date", "version": (info.get(pkg) or {}).get("current"), "message": "已是最新"}
    if not todo:
        cb(100, "没有可用更新")
        if info.get("error"):
            result["error"] = info["error"]
        return result

    base = extractors_dir()
    tmp = base / "tmp"
    tmp.mkdir(exist_ok=True)
    span = 100 // len(todo)
    failures = []
    for n, pkg in enumerate(todo):
        lo = n * span
        label = LABELS[pkg]
        with _lock:
            latest = dict(_latest_cache[pkg])
        version, wheel, source = str(latest["version"]), dict(latest["wheel"]), latest["source"]
        target: Optional[Path] = None
        whl: Optional[Path] = None
        companion: Optional[dict] = None
        try:
            # metadata -> paths: validated here even if check() already did (the cache may be
            # filled by other code paths), and the target must stay inside extractors_dir
            if not _valid_version(version):
                raise ValueError(f"版本号非法: {version[:60]!r}")
            fname = _safe_wheel_name(wheel["filename"])
            dirname = f"{pkg}-{version}"
            _check_inside(base, base / dirname)
            whl = tmp / f"{os.getpid()}-{uuid.uuid4().hex[:8]}-{fname}"   # unique per call
            digest_src = wheel.get("digest_source") or source.get("name") or "?"
            part = 0.45 if pkg in COMPANIONS else 0.55
            _download(wheel, source, whl, cb, lo, int(span * part))
            if pkg in COMPANIONS:
                # v0.14: the yt-dlp-ejs this yt-dlp pins, into the same folder (or a clear refusal)
                companion = _companion_for(pkg, version, whl, tmp, cb, lo + int(span * part), int(span * 0.12))
                if companion is not None:
                    dirname = f"{pkg}-{version}-ejs{companion['version']}"
            target = base / dirname
            _check_inside(base, target)
            cb(lo + int(span * 0.6), f"校验通过（sha256 来源：{digest_src}），解压 {label} {version}…")
            _unpack(whl, target, pkg, base)
            if companion is not None:
                _unpack_companion(companion["whl"], target, companion["name"], base)
            cb(lo + int(span * 0.7), f"编译 {label} {version}…")
            _compile_all(target, pkg)
            if companion is not None:
                _compile_all(target, companion["name"])
            cb(lo + int(span * 0.8), f"在独立进程中测试导入 {label} {version}…")
            _run_import_test(pkg, target, version)
            with _lock:
                rec = _read_record()
                old = rec.get(pkg) if isinstance(rec.get(pkg), dict) else None
                prev = None
                if old and old.get("dir") and old.get("dir") != dirname and old.get("status") == "ok":
                    prev = {"version": old.get("version"), "dir": old.get("dir")}
                    _retire(base / str(old["dir"]))      # was active until now: keep it a while
                rec[pkg] = {"version": version, "dir": dirname, "status": "ok",
                            "installed": time.strftime("%Y-%m-%d %H:%M:%S"), "previous": prev,
                            "digest_source": digest_src}
                if companion is not None:
                    rec[pkg]["ejs"] = companion["version"]
                    rec[pkg]["ejs_digest_source"] = companion["digest_source"]
                _write_record(rec)
                keep = {dirname} | ({prev["dir"]} if prev else set())
                _prune(pkg, keep)
            with_ejs = f"，yt-dlp-ejs {companion['version']}" if companion is not None else ""
            result[pkg] = {"status": "updated", "version": version,
                           "message": f"已更新到 {version}{with_ejs}（sha256 来源：{digest_src}）"}
            cb(lo + span, f"{label} {version} 更新完成")
        except Exception as e:  # noqa: BLE001
            plain = isinstance(e, UpdateRefused) or str(e).startswith(("下载失败", "导入测试"))
            msg = str(e) if plain else f"{type(e).__name__}: {e}"
            log.warning("updater: %s failed: %s", pkg, msg)
            if isinstance(e, UpdateRefused) and e.lasting:
                _remember_refusal(pkg, version, msg)        # (v0.14 review core-1: not offered again)
            if target is not None and _is_inside(base, target):
                shutil.rmtree(target, ignore_errors=True)  # roll back: nothing recorded, dir removed
            result[pkg] = {"status": "failed", "version": version, "message": msg}
            failures.append(f"{label}: {msg}")
            cb(lo + span, f"{label} 更新失败：{msg}")
        finally:
            for f in (whl, (companion or {}).get("whl")):
                try:
                    if f is not None:
                        f.unlink()
                except OSError:
                    pass
    if failures:
        result["error"] = "; ".join(failures)
    bootstrap()        # re-route this process too (only packages it has not imported yet)
    cb(100, "完成")
    return result


def last_installed_time() -> float:
    """Unix time of the most recent recorded update (0.0 when none / unreadable).  Used by the
    scheduler to avoid re-running an automatic update shortly after one was applied."""
    best = 0.0
    try:
        for e in _read_record().values():
            if isinstance(e, dict) and e.get("installed"):
                try:
                    best = max(best, time.mktime(time.strptime(str(e["installed"]), "%Y-%m-%d %H:%M:%S")))
                except (ValueError, OverflowError):
                    pass
    except Exception:  # noqa: BLE001
        pass
    return best


def restore_bundled() -> None:
    """Forget all updates: new processes use the bundled packages again.  Directories are removed
    best-effort; the ones that were active less than PRUNE_GRACE ago stay until a later check()
    (a worker still running from them imports extractor modules lazily and would break)."""
    with _lock:
        rec = _read_record()
        try:
            _record_path().unlink()
        except OSError:
            pass
        try:
            _install_finder({})          # this process: not-yet-imported packages come from the bundle again
        except Exception:
            pass
        for pkg in PACKAGES:
            e = rec.get(pkg) if isinstance(rec.get(pkg), dict) else {}
            if e.get("dir"):
                _retire(extractors_dir() / str(e["dir"]))
            _prune(pkg, set())
        shutil.rmtree(extractors_dir() / "tmp", ignore_errors=True)


# ====================================================================== background check
def _stamp_path() -> Path:
    return extractors_dir() / STAMP


def refresh_cached(info: dict) -> dict:
    """Re-evaluate 'current'/'update_available' of a cached check() result against what is active now."""
    try:
        active = active_versions()
        for pkg in PACKAGES:
            item = info.get(pkg)
            if not isinstance(item, dict):
                continue
            cur, kind = active[pkg]
            item["current"], item["source"], item["bundled"] = cur, kind, bundled_version(pkg)
            latest = item.get("latest")
            item["update_available"] = bool(latest) and cur != "?" and version_newer(latest, cur)
            item.pop("note", None)
            _flag_unpaired(pkg, item, bool(latest))
            _hold(pkg, item)
    except Exception:
        pass
    return info


def start_background_check(callback: Callable[[dict], None], force: bool = False) -> threading.Thread:
    """Run check() in a daemon thread and call ``callback(info)`` from that thread.  Automatic checks
    are limited to one per 24 h (timestamp file); within that window the cached result is delivered
    (re-evaluated against the active versions).  ``force=True`` ignores the limit."""

    def run():
        if not force and os.environ.get("OG_SKIP_UPDATE_CHECK", "").strip().lower() in ("1", "true", "yes"):
            return
        info = None
        _prune_stale()                        # start-up: drop versions retired long enough ago
        try:
            if not force:
                p = _stamp_path()
                if p.exists():
                    st = json.loads(p.read_text("utf-8"))
                    if time.time() - float(st.get("ts", 0)) < CHECK_INTERVAL and isinstance(st.get("result"), dict):
                        info = refresh_cached(st["result"])
            if info is None:
                info = check()
                if not info.get("error"):
                    try:
                        tmp = _stamp_path().with_suffix(".json.tmp")
                        tmp.write_text(json.dumps({"ts": time.time(), "result": info}, ensure_ascii=False), "utf-8")
                        os.replace(tmp, _stamp_path())
                    except Exception:
                        pass
        except Exception as e:  # noqa: BLE001
            info = {pkg: {"current": active_versions().get(pkg, ("?", BUILTIN))[0], "latest": None,
                          "update_available": False} for pkg in PACKAGES}
            info["error"] = str(e)
        try:
            callback(info)
        except Exception as e:  # noqa: BLE001
            log.warning("updater: callback failed: %s", e)

    t = threading.Thread(target=run, daemon=True, name="og-update-check")
    t.start()
    return t
