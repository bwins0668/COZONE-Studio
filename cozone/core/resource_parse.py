"""Hard, disposable-process boundary around the pure resource parsers.

The absolute fetch deadline also bounds parsing. The parent owns the original
Popen and a strict Windows Job, assigns it while suspended, and reaps it before
returning a DTO or releasing capacity. Only bounded JSON crosses the boundary.
No Qt, settings, accounts, network session or downloaded Python is imported.
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

from .resource_browser import _OwnedJob, _environment
from .resource_models import ApiMapping, MAX_PER_SOURCE, ResourceHit, ResourceSource, SearchPage
from .resource_transport import ResourceCancelled, ResourceFetchError, _check, _deadline

MAX_TEXT_BYTES = 4 * 1024 * 1024
MAX_REQUEST = 28 * 1024 * 1024  # text's worst-case JSON escapes plus bounded source fields
MAX_REPLY = 6 * 1024 * 1024
MAX_WORKERS = 4  # v0.44: matches the search controller's four physical fetch+parse slots
_SLOTS = threading.BoundedSemaphore(MAX_WORKERS)
_SOURCE_FIELDS = frozenset(ResourceSource.__dataclass_fields__)
_API_FIELDS = frozenset(ApiMapping.__dataclass_fields__)
_HIT_FIELDS = frozenset(ResourceHit.__dataclass_fields__)
_PAGE_FIELDS = frozenset(SearchPage.__dataclass_fields__)


class _CleanupError(ResourceFetchError):
    """Unverified cleanup retains the physical permit instead of claiming reuse."""


def _json_bytes(value, limit):
    output = bytearray()
    for part in json.JSONEncoder(ensure_ascii=True, allow_nan=False, separators=(",", ":")).iterencode(value):
        chunk = part.encode("ascii")
        if len(output) + len(chunk) > limit:
            raise ResourceFetchError("资源解析 IPC 超过字节上限")
        output.extend(chunk)
    return bytes(output)


def _json_loads(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def constant(value):
        raise ValueError("non-finite JSON number")

    return json.loads(raw, object_pairs_hook=pairs, parse_constant=constant)


def _source(value):
    if not isinstance(value, dict) or set(value) != _SOURCE_FIELDS:
        raise ResourceFetchError("资源解析源 DTO 字段无效")
    api = value.get("api")
    if api is not None and (not isinstance(api, dict) or set(api) != _API_FIELDS):
        raise ResourceFetchError("资源解析 API DTO 字段无效")
    try:
        return ResourceSource.from_dict(value)
    except (ValueError, TypeError, OverflowError):
        raise ResourceFetchError("资源解析源 DTO 内容无效") from None


def _source_dict(source):
    if not isinstance(source, ResourceSource):
        raise ResourceFetchError("资源解析需要 ResourceSource")
    value = {key: getattr(source, key) for key in _SOURCE_FIELDS}
    if value["api"] is not None:
        if not isinstance(value["api"], ApiMapping):
            raise ResourceFetchError("资源解析需要 API 映射 DTO")
        value["api"] = {key: getattr(source.api, key) for key in _API_FIELDS}
    _source(value)
    return value


def _hit(value, source_id):
    if not isinstance(value, dict) or set(value) != _HIT_FIELDS:
        raise ResourceFetchError("资源解析结果 DTO 字段无效")
    try:
        hit = ResourceHit.from_dict(value)
    except (ValueError, TypeError, OverflowError):
        raise ResourceFetchError("资源解析结果 DTO 内容无效") from None
    if hit.source_id != source_id:
        raise ResourceFetchError("资源解析结果来源无效")
    return hit


def _hit_dict(hit, source_id):
    if not isinstance(hit, ResourceHit):
        raise ResourceFetchError("资源解析器没有返回 ResourceHit")
    value = {key: getattr(hit, key) for key in _HIT_FIELDS}
    _hit(value, source_id)
    value["sources"] = list(value["sources"])
    value["origin_keys"] = list(value["origin_keys"])
    return value


def _hits(value, source_id):
    if not isinstance(value, list) or len(value) > MAX_PER_SOURCE:
        raise ResourceFetchError("资源解析结果条数无效或超限")
    return tuple(_hit(hit, source_id) for hit in value)


def _page(value, source_id, page):
    if not isinstance(value, dict) or set(value) != _PAGE_FIELDS:
        raise ResourceFetchError("资源解析页面 DTO 字段无效")
    if value["source_id"] != source_id or type(value["page"]) is not int or value["page"] != page:
        raise ResourceFetchError("资源解析页面来源或页码无效")
    if type(value["has_more"]) is not bool:
        raise ResourceFetchError("资源解析分页状态无效")
    total = value["total"]
    if total is not None and (type(total) is not int or not 0 <= total <= 2**63 - 1):
        raise ResourceFetchError("资源解析总数无效")
    error, warnings = value["error"], value["warnings"]
    if not isinstance(error, str) or len(error) > 300 or "\x00" in error:
        raise ResourceFetchError("资源解析页面错误字段无效")
    if (not isinstance(warnings, list) or len(warnings) > 128
            or any(not isinstance(item, str) or len(item) > 512 or "\x00" in item for item in warnings)):
        raise ResourceFetchError("资源解析页面提示字段无效")
    return SearchPage(source_id, _hits(value["hits"], source_id), page, value["has_more"], total, error, tuple(warnings))


def _page_dict(result, source_id, page):
    if not isinstance(result, SearchPage):
        raise ResourceFetchError("资源解析器没有返回 SearchPage")
    value = {key: getattr(result, key) for key in _PAGE_FIELDS}
    if not isinstance(result.hits, (tuple, list)) or len(result.hits) > MAX_PER_SOURCE:
        raise ResourceFetchError("资源解析结果条数超限")
    value["hits"] = [_hit_dict(hit, source_id) for hit in result.hits]
    if not isinstance(result.warnings, (tuple, list)) or len(result.warnings) > 128:
        raise ResourceFetchError("资源解析提示条数超限")
    value["warnings"] = list(result.warnings)
    _page(value, source_id, page)
    return value


def _worker_command():
    if getattr(sys, "frozen", False):
        return [sys.executable, "--resource-parse"]
    return [sys.executable, "-s", "-B", "-X", "utf8", "-m", "cozone.core.resource_parse_worker"]


def _resume(process):
    import ctypes
    from ctypes import wintypes
    library = ctypes.WinDLL("ntdll", use_last_error=True)
    function = library.NtResumeProcess
    function.argtypes, function.restype = [wintypes.HANDLE], wintypes.LONG
    if function(int(process._handle)) != 0:
        raise ResourceFetchError("资源解析进程无法恢复运行")


def _run_owned(request, stop, deadline):
    process = job = None
    reader = writer = None
    output = bytearray()
    overflow, read_failed, write_failed = threading.Event(), threading.Event(), threading.Event()
    failure = None
    profile = tempfile.TemporaryDirectory(prefix="og_resource_parse_")
    try:
        try:
            _check(stop, deadline)
            job = _OwnedJob()
            payload = _json_bytes(dict(request, _job_name=job.name), MAX_REQUEST)
            _check(stop, deadline)
            process = subprocess.Popen(_worker_command(), cwd=str(Path(__file__).resolve().parents[2]),
                env=_environment(profile.name), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW | 0x4)  # CREATE_SUSPENDED
            job.assign(process)
            _resume(process)

            def read_reply():
                try:
                    while True:
                        chunk = process.stdout.read1(16384)
                        if not chunk:
                            return
                        if len(output) + len(chunk) > MAX_REPLY:
                            overflow.set()
                            return
                        output.extend(chunk)
                except (OSError, ValueError):
                    read_failed.set()

            def write_request():
                try:
                    if process.stdin.write(payload) != len(payload):
                        write_failed.set()
                    process.stdin.close()
                except (OSError, ValueError):
                    write_failed.set()

            reader = threading.Thread(target=read_reply, name="resource-parse-read", daemon=True)
            writer = threading.Thread(target=write_request, name="resource-parse-write", daemon=True)
            reader.start()
            writer.start()
            while process.poll() is None:
                _check(stop, deadline)
                if overflow.is_set() or read_failed.is_set() or write_failed.is_set():
                    raise ResourceFetchError("资源解析 IPC 超限或通信失败")
                time.sleep(.01)
            reader.join(.5)
            writer.join(.5)
            _check(stop, deadline)
            if (reader.is_alive() or writer.is_alive() or overflow.is_set()
                    or read_failed.is_set() or write_failed.is_set() or process.returncode != 0):
                raise ResourceFetchError("资源解析后台进程或 IPC 失败")
        finally:
            if job is not None:
                try:
                    job.drain()
                except Exception:
                    failure = _CleanupError("资源解析 Job 清理失败")
                try:
                    # KILL_ON_JOB_CLOSE also runs before joining either pipe, in
                    # case a failed drain left an inherited pipe in a descendant.
                    job.close()
                except Exception:
                    failure = failure or _CleanupError("资源解析 Job 句柄关闭失败")
            if process is not None:
                try:
                    if process.poll() is None:
                        process.kill()  # original owned Popen, including assignment/resume failure
                    process.wait(timeout=5)
                except Exception:
                    failure = failure or _CleanupError("资源解析原进程回收失败")
            for thread in (reader, writer):
                if thread is not None and thread.ident is not None:
                    try:
                        thread.join(5)
                    except Exception:
                        failure = failure or _CleanupError("资源解析 IPC 线程回收失败")
                    if thread.is_alive():
                        failure = failure or _CleanupError("资源解析 IPC 线程未退出")
            if process is not None:
                for stream, owner in ((process.stdin, writer), (process.stdout, reader), (process.stderr, None)):
                    if stream is not None:
                        if owner is not None and owner.is_alive():
                            continue  # BufferedIO.close would take the blocked read/write lock.
                        try:
                            stream.close()
                        except Exception:
                            failure = failure or _CleanupError("资源解析管道关闭失败")
                handle = getattr(process, "_handle", None)
                if handle is not None:
                    try:
                        handle.Close()
                    except Exception:
                        failure = failure or _CleanupError("资源解析原进程句柄关闭失败")
            if failure is not None:
                raise failure
    finally:
        try:
            profile.cleanup()
        except Exception:
            if failure is not None:
                raise failure
            raise _CleanupError("资源解析临时 profile 清理失败") from None
    return bytes(output)


def _parse(operation, source, text, page, url, stop, deadline):
    deadline = _deadline(deadline)
    _check(stop, deadline)
    source_value = _source_dict(source)
    if not isinstance(text, str) or len(text) > MAX_TEXT_BYTES:
        raise ResourceFetchError("资源解析文本超过上限或类型无效")
    try:
        if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
            raise ResourceFetchError("资源解析文本超过字节上限")
    except UnicodeError:
        raise ResourceFetchError("资源解析文本编码无效") from None
    if type(page) is not int or not 1 <= page <= 1000000:
        raise ResourceFetchError("资源解析页码无效")
    if not isinstance(url, str) or len(url) > 16384 or "\x00" in url:
        raise ResourceFetchError("资源解析 URL 无效")
    _check(stop, deadline)
    if not _SLOTS.acquire(blocking=False):
        raise ResourceFetchError("资源解析后台物理槽已满，请稍后重试")
    release_slot = True
    try:
        raw = _run_owned({"operation": operation, "source": source_value, "text": text,
                          "page": page, "url": url, "deadline": deadline}, stop, deadline)
        _check(stop, deadline)
        result = _json_loads(raw)
        if not isinstance(result, dict) or type(result.get("ok")) is not bool:
            raise ResourceFetchError("资源解析后台返回无效响应")
        if not result["ok"]:
            if (set(result) != {"ok", "kind", "error"} or result["kind"] not in {"ResourceFetchError", "ResourceCancelled"}
                    or not isinstance(result["error"], str) or len(result["error"]) > 300 or "\x00" in result["error"]):
                raise ResourceFetchError("资源解析后台错误响应无效")
            if result["kind"] == "ResourceCancelled":
                raise ResourceCancelled(result["error"])
            raise ResourceFetchError(result["error"])
        if set(result) != {"ok", "operation", "value"} or result["operation"] != operation:
            raise ResourceFetchError("资源解析后台响应操作无效")
        value = _page(result["value"], source.id, page) if operation == "page" else _hits(result["value"], source.id)
        _check(stop, deadline)
        return value
    except _CleanupError:
        release_slot = False
        raise
    except ResourceFetchError:
        raise
    except (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError):
        raise ResourceFetchError("资源解析后台无法启动或返回无效数据") from None
    finally:
        if release_slot:
            _SLOTS.release()


def parse_page(source, text, page=1, url="", *, stop=None, deadline=None):
    return _parse("page", source, text, page, url, stop, deadline)


def parse_detail(source, text, url="", *, stop=None, deadline=None):
    return _parse("detail", source, text, 1, url, stop, deadline)
