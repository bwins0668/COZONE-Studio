"""Resource details and .torrent export, without starting a payload downloader.

Network work belongs to an owned, deadline-bounded helper process. The helper uses
bt_session's guarded factory, permanently holds upload_mode, and never imports
BtEngine. BEP 9 only supplies the info dictionary: missing BEP 52 piece layers
are reported explicitly and never exported as a complete v2/hybrid torrent.
"""
from __future__ import annotations

# v0.44: the metadata probes run again behind the single-point policy gate (core/bt_policy.py).  Gate closed:
# public/worker probes return unsupported before any cache, file or native work (the historical retirement value).

import base64
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

from . import torrent_meta as TM

DEFAULT_TIMEOUT = 30.0
MAX_TIMEOUT = 120.0
MAX_FILES = 20_000
MAX_WIRE = 24 * 1024 * 1024
MAX_REQUEST = 256 * 1024


class ResourceBtError(ValueError):
    """An invalid or unsupported resource metadata operation."""


def _failure(status, error, **fields):
    return {"ok": False, "status": status, "error": str(error), **fields}


def _stopped(stop):
    return bool(stop is not None and (stop.is_set() if hasattr(stop, "is_set") else stop()))


def _until(deadline):
    now = time.monotonic()
    if deadline is None:
        return now + DEFAULT_TIMEOUT
    if isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or not math.isfinite(deadline):
        raise ResourceBtError("元数据截止时间无效（需 monotonic 绝对时间）")
    return min(float(deadline), now + MAX_TIMEOUT)


def _magnet(text):
    if not isinstance(text, str) or len(text) > TM.MAX_MAGNET or "\x00" in text:
        raise ResourceBtError("磁力链接无效或超过长度限制，不会截断")
    value = TM.parse_magnet(text)
    if not value.ident:
        raise ResourceBtError("磁力链接缺少有效 BT 哈希")
    return value


def _peers(values):
    if not isinstance(values, (tuple, list)) or len(values) > 1000:
        raise ResourceBtError("节点列表无效或过长")
    out = []
    for value in values:
        if not isinstance(value, str) or len(value) > 128:
            raise ResourceBtError("节点必须是 IPv4:端口")
        host, sep, port = value.rpartition(":")
        try:
            addr = ipaddress.IPv4Address(host)
            number = int(port)
        except (ValueError, ipaddress.AddressValueError):
            raise ResourceBtError("节点必须是 IPv4:端口") from None
        if not sep or not 0 < number < 65536 or str(addr) != host:
            raise ResourceBtError("节点必须是 IPv4:端口")
        if (host, number) not in out:
            out.append((host, number))
    return out


def _matches(info, magnet):
    # Both explicitly requested hashes must match. An ident match alone cannot
    # authenticate a hybrid's second hash or a cache file stored under a lie.
    return (not magnet.btih or info.btih == magnet.btih) and (not magnet.btmh or info.btmh == magnet.btmh)


def _export_integrity(data, info):
    """Check v2 piece-layer coverage and roots, not just read_torrent's info hash."""
    if not info.btmh:
        return True, []
    root = TM.bdecode(data)
    meta = root[b"info"]
    plen = meta[b"piece length"]
    if plen < 16384 or plen & (plen - 1):
        return False, ["v2 分块大小不是合法的 16 KiB 以上二次幂"]
    layers = root.get(b"piece layers", {})
    if not isinstance(layers, dict):
        return False, ["v2 piece layers 格式无效"]
    problems = []

    def walk(node):
        if not isinstance(node, dict):
            raise ResourceBtError("v2 文件树无效")
        for key, value in node.items():
            if key == b"":
                if not isinstance(value, dict):
                    raise ResourceBtError("v2 文件属性无效")
                size = value.get(b"length")
                if type(size) is not int or size < 0:
                    raise ResourceBtError("v2 文件大小无效")
                if not size:
                    continue
                digest = value.get(b"pieces root")
                if not isinstance(digest, bytes) or len(digest) != 32:
                    problems.append("v2 文件缺少 pieces root")
                    continue
                if size <= plen:
                    continue
                raw = layers.get(digest)
                count = (size + plen - 1) // plen
                if not isinstance(raw, bytes) or len(raw) != count * 32:
                    problems.append("BEP 9 元数据未包含完整 v2 piece layers；不能导出完整种子")
                    continue
                hashes = [raw[i:i + 32] for i in range(0, len(raw), 32)]
                pad = bytes(32)
                for _ in range((plen // 16384).bit_length() - 1):
                    pad = hashlib.sha256(pad + pad).digest()
                hashes += [pad] * ((1 << (count - 1).bit_length()) - count)
                while len(hashes) > 1:
                    hashes = [hashlib.sha256(hashes[i] + hashes[i + 1]).digest() for i in range(0, len(hashes), 2)]
                if hashes[0] != digest:
                    problems.append("v2 piece layers 与 pieces root 不匹配")
            else:
                walk(value)

    walk(meta.get(b"file tree"))
    return not problems, list(dict.fromkeys(problems))


def _details(data, magnet, source, destination=None, evidence=None):
    info = TM.read_torrent(data)
    if not _matches(info, magnet):
        raise ResourceBtError("元数据哈希与磁力链接不匹配")
    if len(info.files) > MAX_FILES:
        raise ResourceBtError("种子文件数量超过 20000")
    complete, warnings = _export_integrity(data, info)
    # Only validated bytes enter the shared cache. store_torrent preserves full
    # metainfo (including piece layers), unlike store_metadata's info-only cache.
    TM.store_torrent(data)
    cache = TM.torrent_path(info.ident)
    exported = ""
    if destination is not None:
        if not complete:
            return _failure("incomplete", "不能导出缺少完整校验信息的 v2/hybrid 种子", ident=info.ident,
                            export_complete=False, warnings=warnings, cache_path=str(cache))
        dest = Path(destination)
        if not dest.name or dest.is_dir():
            raise ResourceBtError("请选择 .torrent 文件保存路径")
        # Explicit export is create-only: never silently overwrite a user's file.
        with dest.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        exported = str(dest)
    return {"ok": True, "status": "ready", "error": "", "ident": info.ident, "name": info.name,
            "version": info.version, "total": info.total, "size_bytes": info.total, "private": info.private,
            "files": [{"path": "/".join(f.path), "size": f.size, "pad": f.pad, "attr": f.attr}
                      for f in info.files], "source": source, "cache_path": str(cache), "destination": exported,
            "magnet": TM.magnet_uri(info), "export_complete": complete, "warnings": warnings,
            "download_payload": 0, "upload_payload": 0, "evidence": evidence or {"mode": "cache"}}


def _command():
    if getattr(sys, "frozen", False):
        return [sys.executable, "--resource-bt-probe"], None
    return [sys.executable, "-m", "cozone", "--resource-bt-probe"], str(Path(__file__).resolve().parents[2])


def _close_job(job):
    if job.handle is not None and job._k32 is not None:
        job._k32.CloseHandle(job.handle)
        job.handle = None


def _exchange(request, stop, until):
    from .bt_policy import require_bt_available

    require_bt_available()
    """Own the original Popen, pipes, communication thread and Windows Job to exit."""
    from .worker_proc import _JobObject

    proc = pump = None
    job = _JobObject()
    done = threading.Event()
    output = {}
    try:
        cmd, cwd = _command()
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1", PYTHONDONTWRITEBYTECODE="1")
        from .bandwidth_budget import ENV_KEY
        env.pop(ENV_KEY, None)
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if os.name == "nt" and not job.assign(proc):
            return _failure("error", "元数据助手无法加入 Windows Job，未开始探测")
        # Child waits for this request before opening a session; cancellation
        # during a slow Popen therefore cannot start native network work.
        if _stopped(stop) or time.monotonic() >= until:
            return _failure("cancelled" if _stopped(stop) else "timeout", "元数据探测已取消或超时")
        payload = json.dumps(request).encode("utf-8")

        def exchange():
            try:
                proc.stdin.write(payload)
                proc.stdin.close()
                output["raw"] = proc.stdout.read(MAX_WIRE + 1)
            except (OSError, ValueError) as error:
                output["error"] = type(error).__name__
            finally:
                done.set()

        pump = threading.Thread(target=exchange, name="resource-bt-pipe", daemon=True)
        pump.start()
        while True:
            if _stopped(stop):
                return _failure("cancelled", "元数据探测已取消")
            if time.monotonic() >= until:
                return _failure("timeout", "元数据探测超时；没有开始内容下载")
            if done.wait(.025):
                if len(output.get("raw", b"")) > MAX_WIRE:
                    return _failure("error", "元数据助手响应过大")
                if proc.poll() is not None:
                    if proc.returncode != 0 or "error" in output:
                        return _failure("error", "元数据助手异常退出")
                    value = json.loads(output.get("raw", b""))
                    if not isinstance(value, dict):
                        raise ResourceBtError("元数据助手响应无效")
                    return value
    finally:
        if proc is not None:
            if proc.poll() is None:
                try:
                    proc.kill()  # original HANDLE, no PID/name-based kill
                except OSError:
                    pass
            # Retain ownership until this worker is actually reaped. Native
            # destructor stalls are bounded by the parent terminating the child.
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                _close_job(job)
                proc.kill()
                proc.wait(timeout=2)
            if pump is not None:
                pump.join(timeout=2)
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    pipe.close()
            handle = getattr(proc, "_handle", None)
            if handle is not None and hasattr(handle, "Close"):
                handle.Close()
        _close_job(job)


def probe_metadata(magnet, destination=None, *, stop=None, deadline=None, peers=()) -> dict:
    """Get authenticated file details, optionally export a complete .torrent.

    ``deadline`` is an absolute ``time.monotonic()`` deadline (default 30 s,
    maximum 120 s). ``stop`` is an Event or zero-argument predicate. No resume
    data or download state is read/written. Failures are JSON-compatible dicts.
    """
    from .bt_policy import BT_REMOVED_MESSAGE, bt_enabled

    if not bt_enabled():
        return _failure("unsupported", BT_REMOVED_MESSAGE)
    try:
        until = _until(deadline)
        parsed = _magnet(magnet)
        explicit = _peers(peers)
        magnet_peers = _peers(parsed.peers)
        from ..engines import bt_session, bt_storage
        bt_session.check_endpoints([*parsed.trackers, *parsed.web_seeds, *parsed.peers, *peers])
        if _stopped(stop):
            return _failure("cancelled", "元数据探测已取消")
        if time.monotonic() >= until:
            return _failure("timeout", "元数据探测超时")
        cached = bt_storage.load_torrent_file(parsed.ident)
        if cached:
            # Cache corruption is a refusal, not an unverified cache hit.
            return _details(cached, parsed, "cache", destination)
        # Webseeds are payload endpoints, never part of a metadata probe.
        parsed.web_seeds = []
        value = _exchange({"magnet": TM.magnet_uri(parsed), "peers": [f"{h}:{p}" for h, p in
                           dict.fromkeys([*explicit, *magnet_peers])], "deadline": until}, stop, until)
        if not value.get("ok"):
            return value
        if _stopped(stop) or time.monotonic() >= until:
            return _failure("cancelled" if _stopped(stop) else "timeout", "元数据探测已取消或超时")
        data = base64.b64decode(value["torrent"], validate=True)
        if len(data) > TM.MAX_TORRENT:
            raise ResourceBtError("种子文件超过大小限制")
        evidence = value.get("evidence", {})
        if evidence.get("download_payload") != 0 or evidence.get("upload_payload") != 0:
            raise ResourceBtError("元数据助手报告非零内容传输，拒绝结果")
        return _details(data, parsed, "network", destination, evidence)
    except Exception as error:  # API boundary: no Qt/application exception leaks
        return _failure("error", f"{type(error).__name__}: {error}")


def _native_probe(request):
    from .bt_policy import BT_REMOVED_MESSAGE, bt_enabled

    if not bt_enabled():
        return _failure("unsupported", BT_REMOVED_MESSAGE)
    from ..engines import bt_session

    magnet = _magnet(request.get("magnet"))
    peers = _peers(request.get("peers", []))
    until = _until(request.get("deadline"))
    if time.monotonic() >= until:
        return _failure("timeout", "元数据探测超时")
    bt_session.check_endpoints([*magnet.trackers, *magnet.web_seeds, *(f"{h}:{p}" for h, p in peers)])
    loopback = bt_session.loopback_forced()
    session = handle = None
    with tempfile.TemporaryDirectory(prefix="og-resource-meta-") as work:
        try:
            session = bt_session.open_session({"dht": not loopback, "lsd": False, "upnp": False,
                                               "pex": not loopback, "connections": 40},
                                              endpoints=[*magnet.trackers, *(f"{h}:{p}" for h, p in peers)])
            lt = session.lt
            magnet.web_seeds = []
            atp = lt.parse_magnet_uri(TM.magnet_uri(magnet))
            atp.save_path = work
            atp.file_priorities = [0] * MAX_FILES
            flags = int(atp.flags) | int(lt.torrent_flags.upload_mode)
            flags &= ~int(lt.torrent_flags.auto_managed) & ~int(lt.torrent_flags.paused)
            flags &= ~int(lt.torrent_flags.seed_mode)
            for flag in ("default_dont_download", "disable_lsd"):
                flags |= int(getattr(lt.torrent_flags, flag, 0))
            if loopback:
                flags |= int(lt.torrent_flags.disable_dht) | int(lt.torrent_flags.disable_pex)
            atp.flags = flags
            handle = session.add_torrent(atp)
            for peer in peers:
                handle.connect_peer(peer)
            while time.monotonic() < until:
                for alert in session.alerts():
                    if type(alert).__name__ in ("torrent_error_alert", "metadata_failed_alert", "file_error_alert"):
                        raise ResourceBtError("元数据引擎错误：" + alert.message())
                status = handle.status()
                down, up = int(status.total_payload_download), int(status.total_payload_upload)
                if down or up:
                    raise ResourceBtError("metadata-only 内容计数非零")
                if status.has_metadata:
                    handle.pause()
                    # A synchronous status query after pause fences native state.
                    status = handle.status()
                    down, up = int(status.total_payload_download), int(status.total_payload_upload)
                    if down or up:
                        raise ResourceBtError("metadata-only 内容计数非零")
                    ti = handle.torrent_file()
                    data = b"d4:info" + bytes(ti.info_section()) + b"e"
                    info = TM.read_torrent(data)
                    if not _matches(info, magnet):
                        raise ResourceBtError("元数据哈希不匹配")
                    # No payload file, .parts or directory may have been created.
                    if any(Path(work).iterdir()):
                        raise ResourceBtError("metadata-only 临时内容目录非空")
                    return {"ok": True, "torrent": base64.b64encode(data).decode("ascii"), "evidence": {
                        "mode": "metadata-only", "download_payload": down, "upload_payload": up,
                        "payload_files": 0, "upload_mode": True, "addresses": sorted(session.addresses),
                        "violations": list(session.violations)}}
                session.wait(50)
            return _failure("timeout", "未在截止时间内获得元数据；没有开始内容下载")
        finally:
            try:
                if handle is not None:
                    try:
                        handle.pause()
                    finally:
                        session.ses.remove_torrent(handle)
            finally:
                handle = None
                if session is not None:
                    session.close()


def metadata_worker_main() -> int:
    """One stdin JSON request, one stdout JSON result; called by __main__ switch."""
    from .bt_policy import BT_REMOVED_MESSAGE, bt_enabled

    if not bt_enabled():
        sys.stdout.write(json.dumps(_failure("unsupported", BT_REMOVED_MESSAGE), ensure_ascii=False) + "\n")
        sys.stdout.flush()
        return 0
    try:
        raw = sys.stdin.buffer.read(MAX_REQUEST + 1)
        if len(raw) > MAX_REQUEST:
            raise ResourceBtError("元数据请求过大")
        request = json.loads(raw)
        if not isinstance(request, dict):
            raise ResourceBtError("元数据请求必须是对象")
        value = _native_probe(request)
    except Exception as error:
        value = _failure("error", f"{type(error).__name__}: {error}")
    sys.stdout.buffer.write(json.dumps(value, ensure_ascii=False).encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()
    return 0
