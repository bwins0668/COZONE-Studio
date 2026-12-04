"""Download selected session files through the GUI-owned browser connection.

This is an ordinary Scheduler worker engine. The authenticated pipe carries no
cookies, HTTP headers, remote payload addresses or file bytes. Browser output
stays unpublished until the original request has stopped, payload validation
and a second complete identity/hash check have passed.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
import stat
import time
from types import SimpleNamespace
import uuid

from .base import Engine, is_dry_run
from ..core.collection_connection import (
    MAX_CONNECTION_BYTES, connection_from_spec, connection_intent_digest, connection_output_path,
)
from ..core.collection_connection_ipc import (
    PIPE_ENV, NONCE_ENV, ConnectionProtocolError, open_client_from_environment, receive_message, send_message,
)
from ..core.errors import DiskFullError, LocalError, PermanentError, UnsupportedError

DOWNLOAD_SECONDS = 3600.0
IDLE_SECONDS = 30.0
RELEASE_ACK_SECONDS = 2.0
_REP = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_RETAINED_STAGES = []


def _reparse(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & _REP)


def _directory_identity(path):
    info = path.lstat()
    if _reparse(info) or not stat.S_ISDIR(info.st_mode):
        raise UnsupportedError("连接下载目录包含链接或不是普通目录")
    return info.st_dev, info.st_ino


def _same_directory(path, identity):
    if _directory_identity(path) != identity:
        raise UnsupportedError("连接下载暂存目录身份发生变化，未发布文件")


def _regular_identity(path):
    info = path.lstat()
    if _reparse(info) or not stat.S_ISREG(info.st_mode):
        raise UnsupportedError("连接下载结果不是普通文件，未发布文件")
    return info.st_dev, info.st_ino, info.st_size


def _prepare_target(spec):
    planned = connection_output_path(spec)
    root = Path(spec.out_dir)
    root.mkdir(parents=True, exist_ok=True)
    root = root.resolve(strict=True)
    folder = root
    for segment in (planned.parent.parent.name, planned.parent.name):
        folder = folder / segment
        folder.mkdir(exist_ok=True)
        _directory_identity(folder)
        if not folder.resolve(strict=True).is_relative_to(root):
            raise UnsupportedError("连接下载目录超出已选择的保存位置")
    return folder / planned.name


def _bounded_option(value, label, maximum):
    if type(value) is not int or not 0 <= value <= maximum:
        raise UnsupportedError("连接下载" + label + "无效")
    return value


def _check_space(folder, reserve, expected=0):
    if reserve and shutil.disk_usage(folder).free - expected < reserve:
        raise DiskFullError("保存文件会低于所选保留空间，已停止会话下载")


def _hash_file(path, identity, check):
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as stream:
        actual = os.fstat(stream.fileno())
        if not stat.S_ISREG(actual.st_mode) or (actual.st_dev, actual.st_ino, actual.st_size) != identity:
            raise UnsupportedError("连接下载结果身份发生变化，未发布文件")
        while True:
            check()
            chunk = stream.read(65536)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
            if total > identity[2]:
                raise UnsupportedError("连接下载结果大小发生变化，未发布文件")
        after = os.fstat(stream.fileno())
        if (after.st_dev, after.st_ino, after.st_size) != identity or total != identity[2]:
            raise UnsupportedError("连接下载结果大小发生变化，未发布文件")
    if _regular_identity(path) != identity:
        raise UnsupportedError("连接下载结果被替换，未发布文件")
    return digest.hexdigest()


def _publish(stage, target):
    if os.name == "nt":
        # Windows rename is an atomic no-replace operation.
        os.rename(stage, target)
    else:
        os.link(stage, target)
        stage.unlink()


def _validate_payload(path, intent, spec, cancel):
    from ..core.audio_quality import AudioQuality
    from ..core.collection_validation import CollectionPayloadDescriptor, validate_collection_payload

    if intent["kind"] == "music":
        # The access-agnostic typed validator inspects/decodes supported audio;
        # it does not replace the response-kind gate used by MediaDirect. Use
        # only actual bounded file bytes here, never the source's MIME claim.
        from .media_direct import verified_extension

        with path.open("rb") as stream:
            prefix = stream.read(4096)
        observed = verified_extension(SimpleNamespace(kind="audio", mime=""),
                                      SimpleNamespace(prefix=prefix, content_type=""))
        aliases = {"alac": "m4a", "oga": "ogg", "aif": "aiff"}
        actual = observed.lstrip(".")
        if aliases.get(actual, actual) != aliases.get(intent["format"], intent["format"]):
            raise UnsupportedError("实际音乐格式与所选版本不符，未发布文件")
    descriptor = CollectionPayloadDescriptor(
        intent["kind"], intent["format"],
        quality=AudioQuality.from_dict(intent["quality"]) if intent["quality"] is not None else None,
        lossless_only=intent["lossless_only"],
    )
    return validate_collection_payload(path, descriptor, ffmpeg=spec.ffmpeg, cancel=cancel)


def _require_unlimited_browser_budget():
    from ..core.bandwidth_budget import read_worker_lease
    from .bandwidth_runtime import active_budget

    try:
        lease = read_worker_lease()
    except (ValueError, TypeError):
        raise UnsupportedError("本机带宽预算无效，未启动授权会话下载") from None
    active = active_budget()
    if lease is not None and lease.share_bps is not None or active is not None:
        raise PermanentError("授权会话下载暂不支持共享限速，请关闭共享限速后重试")


class CollectionConnectionEngine(Engine):
    name = "collection-connection"

    def run(self, spec, em):
        # Never leak a broker capability to a subsequent decoder or other helper.
        private_environment = {key: os.environ.pop(key, "") for key in (PIPE_ENV, NONCE_ENV)}
        try:
            intent = connection_from_spec(spec)
        except (ValueError, TypeError):
            raise UnsupportedError("会话下载意图无效，请重新选择来源文件") from None
        if intent is None:
            raise UnsupportedError("会话下载缺少已确认的文件选择")
        em.control.check()
        if intent["expires_at"] <= time.monotonic():
            raise PermanentError("来源会话选择已过期，请重新连接并读取文件后重试")
        em.add_total(1)
        if is_dry_run(spec):
            em.file("ok", str(connection_output_path(spec)), "dry-run", dry_run=True)
            return
        _require_unlimited_browser_budget()
        maximum_mb = _bounded_option(spec.options.max_file_mb, "大小上限", 2 ** 31 - 1)
        maximum = min(MAX_CONNECTION_BYTES, maximum_mb * 1024 ** 2) if maximum_mb else MAX_CONNECTION_BYTES
        reserve = _bounded_option(spec.options.min_free_mb, "保留空间", 2 ** 31 - 1) * 1024 ** 2
        if intent["size_bytes"] is not None and intent["size_bytes"] > maximum:
            raise UnsupportedError("所选来源文件超过大小上限，未开始下载")
        deadline = time.monotonic() + DOWNLOAD_SECONDS

        def check():
            em.control.check()
            if time.monotonic() >= deadline:
                raise PermanentError("授权会话下载超时，请重新连接来源后重试")

        target = directory = stage = connection = None
        directory_identity = payload_identity = None
        parent_identities = ()
        request_may_be_owned = completed = claim_may_be_sent = published = retain = False
        try:
            target = _prepare_target(spec)
            parent_identities = tuple((folder, _directory_identity(folder)) for folder in (
                target.parent.parent.parent, target.parent.parent, target.parent))

            def check_parents():
                for folder, identity in parent_identities:
                    _same_directory(folder, identity)

            if target.exists() or target.is_symlink():
                _regular_identity(target)
                em.file("skip", str(target), "同名文件已存在，未覆盖")
                return
            _check_space(target.parent, reserve, intent["size_bytes"] or 0)
            connection = open_client_from_environment(
                timeout=min(10.0, deadline - time.monotonic()), cancel=lambda: em.control.stopped,
                environ=private_environment,
            )
            check()
            check_parents()
            directory = target.parent / (".og-connection-" + uuid.uuid4().hex)
            directory.mkdir(mode=0o700)
            directory_identity = _directory_identity(directory)
            stage = directory / "payload.part"
            # Sending may complete even if acknowledgement is subsequently lost.
            # From this point only the browser owner may clean an unfinished file.
            request_may_be_owned = True
            send_message(connection, {
                "v": 1, "t": "hello", "task_id": spec.id, "grant_id": intent["grant_id"],
                "intent_digest": connection_intent_digest(intent),
                "stage": {"directory": str(directory), "path": str(stage), "max_bytes": maximum},
            })
            ready = receive_message(connection, timeout=min(IDLE_SECONDS, deadline - time.monotonic()), cancel=lambda: em.control.stopped)
            if ready["t"] == "error":
                # A validated refusal before ready means the broker never
                # claimed this directory or started a native download.
                request_may_be_owned = False
            self._raise_response(ready)
            if ready["t"] != "ready":
                raise ConnectionProtocolError("来源会话未确认当前下载任务")
            last = 0
            while True:
                check()
                message = receive_message(connection, timeout=min(IDLE_SECONDS, deadline - time.monotonic()), cancel=lambda: em.control.stopped)
                self._raise_response(message)
                if message["t"] == "completed":
                    completed = True  # Qt's original request is terminal; ownership moves here.
                    _same_directory(directory, directory_identity)
                    payload_identity = _regular_identity(stage)
                    received = message["received"]
                    if received < last or not 0 < received <= maximum:
                        raise UnsupportedError("来源会话返回的文件大小无效，未发布文件")
                    break
                if message["t"] != "progress":
                    raise ConnectionProtocolError("来源会话下载进度顺序无效")
                done, total = message["received"], message["total"]
                if done < last or done > maximum or total is not None and total > maximum:
                    raise UnsupportedError("来源会话下载超过大小上限或进度无效，已停止")
                last = done
                check_parents()
                _same_directory(directory, directory_identity)
                _check_space(target.parent, reserve)
                em.bytes(target.name, done, total)
            check()
            check_parents()
            _same_directory(directory, directory_identity)
            if payload_identity[2] != received:
                raise UnsupportedError("来源会话文件大小与已确认进度不符，未发布文件")
            if intent["size_bytes"] is not None and payload_identity[2] != intent["size_bytes"]:
                raise UnsupportedError("实际文件大小与所选版本不符，请重新读取详情")
            # Qt is terminal but the browser still owns this file until the
            # worker requests handoff. A cancelled/disconnected reader that
            # never observes completed therefore leaves an owner to clean it.
            claim_may_be_sent = True
            send_message(connection, {"v": 1, "t": "claim"})
            claimed = receive_message(connection, timeout=min(IDLE_SECONDS, deadline - time.monotonic()), cancel=lambda: em.control.stopped)
            self._raise_response(claimed)
            if claimed["t"] != "claimed":
                raise ConnectionProtocolError("来源会话文件交接未确认")
            check()
            original_hash = _hash_file(stage, payload_identity, check)
            try:
                quality = _validate_payload(stage, intent, spec, lambda: em.control.stopped)
            except BaseException as error:
                if getattr(error, "cleanup_uncertain", False):
                    retain = True
                    _RETAINED_STAGES.append((stage, directory, directory_identity, error))
                    raise
                em.control.check()
                raise
            check()
            check_parents()
            _same_directory(directory, directory_identity)
            if _hash_file(stage, payload_identity, check) != original_hash:
                raise UnsupportedError("验证期间文件内容发生变化，未发布文件")
            _check_space(target.parent, reserve)
            try:
                _publish(stage, target)
            except FileExistsError:
                _regular_identity(target)
                em.file("skip", str(target), "同名文件已存在，未覆盖")
                return
            published = True
            note = "授权会话原始文件；已完成文件校验"
            if intent["kind"] == "music":
                note = "授权会话原始音频；格式头已确认，编码参数未完整核实"
            if quality is not None and quality.verified:
                from ..core.audio_quality import quality_text
                note = quality_text(quality) + "；母带来源未知"
            em.bytes(target.name, received, received)
            em.file("ok", str(target), note)
        except ConnectionProtocolError:
            em.control.check()
            raise PermanentError("来源会话已断开或响应无效，请重新连接并选择文件后重试") from None
        except OSError:
            raise LocalError("无法保存来源文件，请检查保存目录、剩余空间和文件权限", local="root") from None
        finally:
            if connection is not None:
                release_attempted = False
                try:
                    if completed and claim_may_be_sent and not retain:
                        release_attempted = True
                        send_message(connection, {"v": 1, "t": "release", "published": published})
                        acknowledgement = receive_message(
                            connection, timeout=RELEASE_ACK_SECONDS, cancel=lambda: em.control.stopped)
                        if acknowledgement["t"] != "released":
                            raise ConnectionProtocolError("来源会话释放确认无效")
                    elif request_may_be_owned and not claim_may_be_sent:
                        send_message(connection, {"v": 1, "t": "cancel"})
                except (ConnectionProtocolError, OSError, EOFError):
                    if release_attempted:
                        # The file result may already be durable and reported.
                        # Do not invent an ACK, resend a capability, or replace
                        # that result/original exception with a second error.
                        message = ("文件已保存，但来源会话释放尚未确认；此连接不再继续使用，请重新连接后再开始新的授权任务。"
                                   if published else "来源会话释放尚未确认；此连接不再继续使用，请重新连接后重试。")
                        try:
                            em.warn(message)
                        except Exception:
                            pass  # cleanup reporting must not mask the original outcome
                finally:
                    try:
                        connection.close()
                    except (OSError, ValueError):
                        pass
            # Before completed, the GUI still owns the native download. Never
            # race its writer with unlink, even when the worker is cancelling.
            if directory is not None and not retain and (completed and claim_may_be_sent or not request_may_be_owned):
                try:
                    _same_directory(directory, directory_identity)
                    if stage.exists() and payload_identity is not None:
                        if _regular_identity(stage) != payload_identity:
                            raise UnsupportedError("暂存文件身份已变，保留供检查")
                        stage.unlink()
                    directory.rmdir()  # refuses unexpected/unknown children
                except (OSError, UnsupportedError):
                    _RETAINED_STAGES.append((stage, directory, directory_identity, None))

    @staticmethod
    def _raise_response(message):
        if message["t"] == "error":
            fixed = {
                "oversize": "来源文件超过大小上限，未保存文件",
                "unsupported": "该来源返回的内容暂不能下载，请重新选择实际文件",
                "cancelled": "来源会话下载已取消",
                "network": "来源会话网络请求失败，请重新连接来源后重试",
            }
            raise PermanentError(fixed.get(message["code"], "来源会话未连接或已过期，请重新连接后选择文件"))
        if message["t"] == "cancelled":
            raise PermanentError("来源会话下载已取消")


__all__ = ["CollectionConnectionEngine"]
