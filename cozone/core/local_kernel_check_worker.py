"""DRAFT: fresh local-only kernel calls, never updates/downloads/authenticates.

Read the original application's *kernel record only*, then isolate all writable
locations. Updated sources must be inside that application's extractors tree.
The parent owns timeout/cancellation and the original process handle.
"""
from __future__ import annotations

import contextlib
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import hashlib
import importlib
import importlib.util
import inspect as _py_inspect
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import traceback

_WIN32_CREATE_NO_WINDOW = 0x08000000


def _win32_creationflags(existing_flags: int = 0) -> int:
    """Bitwise-merge CREATE_NO_WINDOW into *existing_flags* on win32 without overwriting existing flags."""
    flags = int(existing_flags or 0)
    if sys.platform == "win32":
        flags |= int(getattr(subprocess, "CREATE_NO_WINDOW", _WIN32_CREATE_NO_WINDOW))
    return flags


def _accepts_creationflags(fn) -> bool:
    try:
        sig = _py_inspect.signature(fn)
    except (TypeError, ValueError):
        return True
    for param in sig.parameters.values():
        if param.kind == _py_inspect.Parameter.VAR_KEYWORD or param.name == "creationflags":
            return True
    return False


def _subprocess_nowindow_kwargs(kwargs: dict | None = None, *, existing_flags: int = 0, target_fn=None) -> dict:
    """Return subprocess kwargs with CREATE_NO_WINDOW merged on win32 while remaining compatible with narrow mocks."""
    out = dict(kwargs or {})
    merged = int(out.pop("creationflags", 0) or 0) | int(existing_flags or 0)
    if sys.platform == "win32":
        merged = _win32_creationflags(merged)
        if target_fn is None or _accepts_creationflags(target_fn):
            out["creationflags"] = merged
    elif merged and (target_fn is None or _accepts_creationflags(target_fn)):
        out["creationflags"] = merged
    return out


def _run_no_window(cmd, *args, **kwargs):
    fn = subprocess.run
    return fn(cmd, *args, **_subprocess_nowindow_kwargs(kwargs, target_fn=fn))


def _popen_no_window(cmd, *args, **kwargs):
    fn = subprocess.Popen
    return fn(cmd, *args, **_subprocess_nowindow_kwargs(kwargs, target_fn=fn))


def _check_output_no_window(cmd, *args, **kwargs):
    fn = subprocess.check_output
    return fn(cmd, *args, **_subprocess_nowindow_kwargs(kwargs, target_fn=fn))


def helper_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--local-kernel-check-helper"]
    return [sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).resolve())]


def spawn_helper_process(**kwargs) -> subprocess.Popen:
    """Spawn this isolated kernel check worker process without console window flicker on Windows."""
    kw = dict(kwargs)
    kw.setdefault("stdin", subprocess.PIPE)
    kw.setdefault("stdout", subprocess.PIPE)
    kw.setdefault("stderr", subprocess.DEVNULL)
    return _popen_no_window(helper_command(), **kw)


def run_helper_process(payload: bytes, **kwargs) -> subprocess.CompletedProcess:
    """Run this isolated kernel check worker synchronously without console window flicker on Windows."""
    kw = dict(kwargs)
    kw.setdefault("capture_output", True)
    kw.setdefault("timeout", 20)
    kw.setdefault("check", False)
    return _run_no_window(helper_command(), input=payload, **kw)

if not __package__:
    sys.path.insert(0, str(Path(__file__).parents[2]))

from cozone.core.local_kernel_check import (MAX_WIRE_BYTES, KernelObservation, LocalCallCheck, actual_version_known,
    LocalKernelCheckRequest, LocalKernelCheckResponse)  # noqa: E402

_DIAGNOSTIC_STREAM = sys.stderr

MAX_SOURCE_FILES = 12000
MAX_SOURCE_BYTES = 256 * 1024 * 1024
FIXTURE = {"id": "probe", "title": "Application local metadata fixture", "ext": "mp4",
           "url": "http://127.0.0.1:9/not-requested.mp4", "upload_date": "20260101"}
FIXTURE_SHA256 = hashlib.sha256(json.dumps(FIXTURE, sort_keys=True).encode()).hexdigest()


def _inside(path, root):
    return Path(path).resolve().is_relative_to(Path(root).resolve())


def _local_path(value):
    """Reject UNC and existing junction/symlink ancestors before resolve/open.

    This is a point-in-time source check, not a hostile filesystem lease.
    """
    raw = os.fspath(value)
    if raw.startswith(("\\\\", "//")):
        raise ValueError("nonlocal_source")
    path = Path(raw).absolute()
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            break
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("source_reparse_point")
    return path.resolve()


def _file_hash(path):
    h = hashlib.sha256()
    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _source_file_hash(path, directory, expected_size):
    # Recheck in the reader immediately before open. The helper's audit hook
    # independently performs its original fresh path checks for every open.
    if path.is_symlink() or not path.resolve().is_relative_to(directory):
        raise ValueError("source_symlink")
    if path.stat().st_size != expected_size:
        raise ValueError("source_changed")
    return _file_hash(path)


def source_digest(directory):
    """Bounded actual source tree digest, including bytecode/resources in use."""
    directory = Path(directory).resolve()
    h, count, size = hashlib.sha256(), 0, 0

    def entries():
        nonlocal count, size
        for current, directories, files in os.walk(directory, followlinks=False):
            for name in directories:
                if (Path(current) / name).is_symlink():
                    raise ValueError("source_symlink")
            for name in sorted(files):
                path = Path(current) / name
                if path.is_symlink() or not path.resolve().is_relative_to(directory):
                    raise ValueError("source_symlink")
                count += 1
                file_size = path.stat().st_size
                size += file_size
                if count > MAX_SOURCE_FILES or size > MAX_SOURCE_BYTES:
                    raise ValueError("source_budget")
                yield path, str(path.relative_to(directory)).replace("\\", "/"), file_size
            directories.sort()

    if directory.is_dir():
        # Keep at most four reads in flight, not one future for every file.
        # Consume in the original walk order so fingerprints are unchanged.
        # No content/digest cache survives this single complete pass.
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="kernel-source-hash") as pool:
            pending = deque()
            for path, relative, file_size in entries():
                pending.append((relative, pool.submit(_source_file_hash, path, directory, file_size)))
                if len(pending) == 4:
                    name, result = pending.popleft()
                    h.update(name.encode())
                    h.update(result.result().encode())
            for name, result in pending:
                h.update(name.encode())
                h.update(result.result().encode())
    if getattr(sys, "frozen", False):
        h.update(_file_hash(sys.executable).encode())  # includes frozen Python archive/code
    if not count and not getattr(sys, "frozen", False):
        raise ValueError("source_missing")
    return h.hexdigest()


def _record(path):
    try:
        with open(path, "rb") as source:
            data = source.read(1024 * 1024 + 1)
    except FileNotFoundError:
        data = b""
    if len(data) > 1024 * 1024:
        raise ValueError("record_budget")
    value = json.loads(data) if data else {}
    if not isinstance(value, dict):
        raise ValueError("record")
    return value, hashlib.sha256(data).hexdigest()


def _approved_dirs(record, base, kernels):
    dirs = {}
    for name in kernels:
        entry = record.get(name)
        if not isinstance(entry, dict) or entry.get("status") != "ok":
            continue
        directory = entry.get("dir")
        if not isinstance(directory, str) or not re.fullmatch(r"[A-Za-z0-9_.+!-]{1,180}", directory) \
                or directory in {".", ".."}:
            raise ValueError("record_source")
        path = _local_path(base / directory)
        _local_path(path / name / "__init__.py")
        if not _inside(path, base) or not (path / name / "__init__.py").is_file():
            raise ValueError("record_source")
        dirs[name] = str(path)
        if name == "yt_dlp" and (path / "yt_dlp_ejs" / "__init__.py").is_file():
            dirs["yt_dlp_ejs"] = str(path)
    return dirs


def _isolate(home):
    for path in (home / "AppData/Roaming", home / "AppData/Local", home / "tmp", home / "deno"):
        path.mkdir(parents=True, exist_ok=True)
    drive, tail = os.path.splitdrive(str(home))
    os.environ.update(USERPROFILE=str(home), HOME=str(home), APPDATA=str(home / "AppData/Roaming"),
        LOCALAPPDATA=str(home / "AppData/Local"), TEMP=str(home / "tmp"), TMP=str(home / "tmp"),
        HOMEDRIVE=drive, HOMEPATH=tail, DENO_DIR=str(home / "deno"), DENO_NO_UPDATE_CHECK="1",
        DENO_NO_PACKAGE_JSON="1", PIP_NO_INDEX="1", PIP_DISABLE_PIP_VERSION_CHECK="1",
        PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1", YTDLP_NO_PLUGINS="1",
        HTTP_PROXY="", HTTPS_PROXY="", ALL_PROXY="")
    sys.dont_write_bytecode = True


def _diagnostic_error(name):
    # Helper inputs are local metadata only; preserve a bounded traceback on the
    # dedicated stderr pipe without corrupting the strict JSON stdout protocol.
    try:
        error = sys.exc_info()[1]
        # Frozen code filenames may be relative/unavailable. Formatting source
        # lines would try to open them outside the read scope, losing the very
        # diagnostic we need. Frame metadata and the original exception require
        # no linecache/source-file access, and keep the audit boundary intact.
        frames = deque(maxlen=8)
        for frame, lineno in traceback.walk_tb(error.__traceback__):
            frames.append(f'  File "{frame.f_code.co_filename}", line {lineno}, in {frame.f_code.co_name}')
        message = "\n".join((name, "Traceback (most recent call last):", *frames,
                             type(error).__name__ + ": " + str(error)))
        _DIAGNOSTIC_STREAM.write(message[:16000] + "\n")
        _DIAGNOSTIC_STREAM.flush()
    except Exception:
        pass


def _call(checks, name, function):
    try:
        function()
        checks.append(LocalCallCheck(name, "passed"))
    except Exception as error:
        _diagnostic_error(name)
        checks.append(LocalCallCheck(name, "failed", type(error).__name__))


def _gallery_calls(work, checks):
    from gallery_dl import config, extractor, formatter, job, path

    def config_roundtrip():
        config.clear()
        config.set(("extractor",), "cookies", {})
        config.set(("extractor",), "base-directory", str(work))
        config.set(("cozone-local-check",), "sentinel", "local-only")
        if config.get(("cozone-local-check",), "sentinel") != "local-only":
            raise ValueError("roundtrip")

    def objects():
        # Same no-request construction interface as updater.missing_gallery_dl.
        ex = extractor.find("https://www.instagram.com/instagram/")
        if ex is None:
            raise ValueError("extractor")
        pf = path.PathFormat(ex)
        instance = job.DownloadJob("https://www.instagram.com/instagram/")
        if not hasattr(pf, "build_filename") or not hasattr(instance, "run"):
            raise ValueError("objects")
        session = ex.__dict__.get("session")
        if session is not None and hasattr(session, "close"):
            session.close()

    _call(checks, "gallery_config_roundtrip", config_roundtrip)
    def format_local_metadata():
        if formatter.parse("{id}").format_map({"id": "probe"}) != "probe":
            raise ValueError("formatter_roundtrip")

    _call(checks, "gallery_formatter_parse", format_local_metadata)
    _call(checks, "gallery_job_path_construct_without_run", objects)
    config.clear()


def _ytdlp_calls(work, checks):
    from yt_dlp import YoutubeDL
    from yt_dlp.extractor.common import InfoExtractor

    class LocalFixtureIE(InfoExtractor):
        IE_NAME = "oglocalcheck"
        _VALID_URL = r"oglocalcheck:(?P<id>probe)"

        def _real_extract(self, url):
            return dict(FIXTURE)

    def metadata_pipeline():
        options = dict(quiet=True, no_warnings=True, noprogress=True, cachedir=False,
            cookiefile=None, cookiesfrombrowser=None, skip_download=True, simulate=True,
            # A single local fixture does not need default merge selection,
            # which would probe FFmpeg and exceed this no-native-check scope.
            outtmpl=str(work / "local_%(id)s.%(ext)s"), js_runtimes={}, format="best", check_formats=False)
        with YoutubeDL(options, auto_init=False) as ydl:
            ydl.add_info_extractor(LocalFixtureIE())
            info = ydl.extract_info("oglocalcheck:probe", download=False)
            if info.get("id") != FIXTURE["id"]:
                raise ValueError("local_info")
            filename = ydl.prepare_filename(info)
            if not str(filename).endswith("local_probe.mp4") or Path(filename).exists():
                raise ValueError("filename_or_write")

    _call(checks, "ytdlp_local_extract_process_prepare_no_download", metadata_pipeline)


def inspect(request):
    if not request.check:
        return LocalKernelCheckResponse.failure(request, "unchecked", "not_requested")
    pins = {pin.name: pin for pin in request.context.pins}
    if request.phase == "check" and (set(pins) != {k.name for k in request.context.kernels}
                                      or not request.context.record_sha256):
        return LocalKernelCheckResponse.failure(request, "unknown", "source_snapshot_required")
    # Absolute import: this file also runs as a bare script (helper_command(),
    # ``python cozone/core/local_kernel_check_worker.py``) where relative imports fail.
    from cozone.core.legacy_names import profile_directory

    original_app = _local_path(profile_directory())
    if _local_path(request.context.app_root) != original_app:
        return LocalKernelCheckResponse.failure(request, "unknown", "app_source_changed")
    extractors = _local_path(original_app / "extractors")
    record_path = _local_path(extractors / "current.json")
    record, record_before = _record(record_path)
    if request.context.record_sha256 and record_before != request.context.record_sha256:
        return LocalKernelCheckResponse.failure(request, "unknown", "source_changed")
    names = tuple(k.name for k in request.context.kernels)
    dirs = _approved_dirs(record, extractors, names)
    observations = []
    with tempfile.TemporaryDirectory(prefix="og-local-kernel-") as folder:
        home = Path(folder).resolve()
        _isolate(home)
        read_roots = (home, Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve(),
                      Path(__file__).parents[1].resolve(),
                      *(Path(path).resolve() for path in dirs.values()))
        if getattr(sys, "frozen", False):
            read_roots = (*read_roots, Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)).resolve())
        # These roots are resolved for this helper attempt only. Each opened
        # target is still resolved afresh; no file content/digest is cached.
        read_roots = tuple(dict.fromkeys(read_roots))
        write_root = home
        approved_source_roots = tuple(Path(path).resolve() for path in dirs.values())
        allowed_read_files = frozenset((record_path, Path(sys.executable).resolve()))

        def audit(event, args):
            if event.startswith("socket.") or event in {"subprocess.Popen", "os.system", "os.posix_spawn",
                                                       "os.startfile", "os.startfile/2"}:
                raise RuntimeError("local_kernel_network_or_process_forbidden")
            if event == "open" and isinstance(args[0], (str, bytes, os.PathLike)):
                target = Path(os.fsdecode(args[0])).resolve()
                mode, flags = args[1], args[2]
                writing = (isinstance(mode, str) and any(c in mode for c in "wa+")) or (
                    isinstance(flags, int) and bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC)))
                if writing and not target.is_relative_to(write_root) and str(target) != os.devnull:
                    raise RuntimeError("local_kernel_external_write_forbidden")
                if target.is_relative_to(original_app) and target != record_path \
                        and not any(target.is_relative_to(path) for path in approved_source_roots):
                    raise RuntimeError("local_kernel_account_read_forbidden")
                if not writing and target not in allowed_read_files \
                        and str(args[0]) != os.devnull and not any(target.is_relative_to(path) for path in read_roots):
                    raise RuntimeError("local_kernel_unrelated_read_forbidden")

        sys.addaudithook(audit)
        from cozone.core import updater
        from cozone.engines import gdl_compat

        # No bootstrap(), current-record mutations, network or updater checks.
        # The existing finder is used only for already approved sources and may
        # report fallback errors without recording them in the user's app dir.
        finder = updater._install_finder(dirs, record=False) if dirs else None
        source_changed = False
        for expected in request.context.kernels:
            checks = []
            name = expected.name
            source = "updated" if name in dirs else "frozen" if getattr(sys, "frozen", False) else "builtin"
            origin, version, before = "", "", ""
            try:
                spec = importlib.util.find_spec(name)
                if spec is None:
                    observations.append(KernelObservation(name, "", "unknown", "", "",
                        (LocalCallCheck("kernel_import", "missing", "kernel_not_installed"),)))
                    continue
                origin = str(spec.origin or "")
                directory = Path(next(iter(spec.submodule_search_locations), Path(origin).parent))
                before = source_digest(directory)
                if request.phase == "snapshot":
                    observations.append(KernelObservation(name, "", source, origin, before,
                        (LocalCallCheck("actual_source_snapshot", "passed"),)))
                    continue
                pin = pins[name]
                if (os.path.normcase(os.path.abspath(origin)), before, source) != (
                        os.path.normcase(os.path.abspath(pin.origin)), pin.fingerprint, pin.source):
                    source_changed = True
                    checks.append(LocalCallCheck("actual_source_pin", "unknown", "source_changed"))
                    observations.append(KernelObservation(name, "", source, origin, before, tuple(checks)))
                    continue
                checks.append(LocalCallCheck("actual_source_pin", "passed"))
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    module = importlib.import_module(name)
                    actual = str(getattr(module, "__file__", "") or "")
                    if actual and not _inside(actual, directory):
                        raise ValueError("source_origin")
                    raw_version = getattr(importlib.import_module(name + ".version"), "__version__", None)
                    version = raw_version if isinstance(raw_version, str) else ""
                    if not actual_version_known(version):
                        checks.append(LocalCallCheck("actual_version", "unknown", "unknown_actual_version"))
                    if finder is not None and name in finder.errors:
                        raise ValueError("updated_source_fell_back")
                    if expected.version not in ("", "?") and expected.version != version:
                        source_changed = True
                    if expected.source != "unknown" and expected.source != source:
                        source_changed = True
                    missing = gdl_compat.missing(name)
                    checks.append(LocalCallCheck("cozone_existing_compat_names", "failed" if missing else "passed",
                                                 ", ".join(missing[:6])[:1024]))
                    if name == "gallery_dl":
                        _gallery_calls(home, checks)
                    else:
                        _ytdlp_calls(home, checks)
                if source_digest(directory) != before:
                    source_changed = True
            except ModuleNotFoundError:
                checks.append(LocalCallCheck("kernel_import", "missing", "module_or_dependency_missing"))
            except Exception as error:
                _diagnostic_error("kernel_calls:" + name)
                checks.append(LocalCallCheck("kernel_calls", "failed", type(error).__name__))
            observations.append(KernelObservation(name, version, source, origin, before, tuple(checks)))
        if _record(record_path)[1] != record_before:
            source_changed = True
        unknown_version = any(c.name == "actual_version" and c.state == "unknown"
                              for o in observations for c in o.checks)
        state = ("unknown" if source_changed or unknown_version else "missing" if any(c.state == "missing" for o in observations for c in o.checks)
                 else "failed" if any(c.state != "passed" for o in observations for c in o.checks)
                 else "snapshot" if request.phase == "snapshot" else "passed")
        reason = ("source_changed" if source_changed else "unknown_actual_version" if unknown_version else "source_snapshot" if state == "snapshot"
                  else "local_calls" if state == "passed" else "local_calls_incomplete")
        return LocalKernelCheckResponse(request.request_id, request.generation, request.context.platform_key,
            request.context.digest(), state, reason, tuple(observations),
            ("这里只核对实际本地接口调用；没有验证站点、账号、下载、FFmpeg或JS解题器运行。",
             "来源改变时刷新详情后再查；接口失败可使用内置版本或由用户另行检查内核更新。",
             "内置本地样例 SHA256=" + FIXTURE_SHA256), record_before)


def main():
    request = None
    try:
        request = LocalKernelCheckRequest.from_bytes(sys.stdin.buffer.read(MAX_WIRE_BYTES + 1))
        response = inspect(request)
    except Exception:
        _diagnostic_error("local_check_failed")
        if request is None:
            return 2
        response = LocalKernelCheckResponse.failure(request, "error", "local_check_failed")
    try:
        sys.stdout.buffer.write(response.to_bytes())
        sys.stdout.buffer.flush()
        return 0
    except Exception:
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
