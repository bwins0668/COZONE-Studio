"""Bounded JSON messages over an authenticated, local Windows named pipe.

Only request identity, progress and an owned staging plan cross this channel.
Browser credentials, remote payload URLs and file contents never do. Importing
this module opens no pipe and reads no environment or application profile.
"""
from __future__ import annotations

from collections.abc import Mapping
import json
import math
import ntpath
import os
import re
import threading
import time

PIPE_ENV = "COZONE_COLLECTION_PIPE"
NONCE_ENV = "COZONE_COLLECTION_NONCE"
MAX_MESSAGE_BYTES = 65536
MAX_PAYLOAD_BYTES = 1024 ** 3
_PIPE = re.compile(r"\\\\\.\\pipe\\og-collection-[0-9a-f]{32}\Z")
_HEX32 = re.compile(r"[0-9a-f]{32}\Z")
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_ERRORS = frozenset(("expired", "refused", "network", "oversize", "unsupported", "closed", "cancelled"))


class ConnectionProtocolError(ValueError):
    """A failed or invalid private connection; text never includes its nonce."""


class ConnectionCancelled(ConnectionProtocolError):
    """The caller cancelled while waiting for its own connection."""


def _need(value, message="来源连接消息无效"):
    if not value:
        raise ConnectionProtocolError(message)


def _integer(value, *, maximum=MAX_PAYLOAD_BYTES):
    _need(type(value) is int and 0 <= value <= maximum)
    return value


def _text(value, maximum=256, *, empty=False):
    _need(type(value) is str and len(value) <= maximum and (empty or bool(value)))
    _need(not any(ord(char) < 32 or ord(char) == 127 for char in value))
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise ConnectionProtocolError("来源连接消息编码无效") from None
    return value


def _path(value):
    value = _text(value, 4096)
    drive, tail = ntpath.splitdrive(value)
    _need(bool(re.fullmatch(r"[A-Za-z]:", drive)) and tail.startswith(("\\", "/")))
    _need(not value.startswith(("\\\\", "//")) and ":" not in tail)
    parts = re.split(r"[\\/]", tail)
    _need(not any(part in (".", "..") for part in parts))
    _need(not any(part.endswith((".", " ")) for part in parts if part))
    reserved = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?\Z", re.I)
    _need(not any(reserved.fullmatch(part) for part in parts if part))
    return value


def validate_message(message) -> dict:
    """Validate a closed message schema without touching its staging paths."""
    _need(type(message) is dict and type(message.get("v")) is int and message["v"] == 1)
    kind = message.get("t")
    _need(type(kind) is str)
    keys = {"v", "t"}
    result = {"v": 1, "t": kind}
    if kind == "hello":
        keys |= {"task_id", "grant_id", "intent_digest", "stage"}
        for key, expression in (("task_id", _HEX32), ("grant_id", _HEX32), ("intent_digest", _HEX64)):
            value = message.get(key)
            _need(type(value) is str and expression.fullmatch(value) is not None)
            result[key] = value
        stage = message.get("stage")
        _need(type(stage) is dict and set(stage) == {"directory", "path", "max_bytes"})
        directory, path = _path(stage["directory"]), _path(stage["path"])
        # Canonical containment here is syntactic. The broker additionally
        # binds this exact fresh stage to its admitted spec and checks reparse
        # points before it lets a browser write any bytes.
        _need(ntpath.normcase(ntpath.dirname(path)) == ntpath.normcase(ntpath.normpath(directory)))
        _need(ntpath.basename(path) not in ("", ".", ".."))
        result["stage"] = {"directory": directory, "path": path,
                           "max_bytes": _integer(stage["max_bytes"])}
        _need(result["stage"]["max_bytes"] > 0)
    elif kind == "progress":
        keys |= {"received", "total"}
        received = _integer(message.get("received"))
        total = message.get("total")
        _need(total is None or (type(total) is int and received <= total <= MAX_PAYLOAD_BYTES))
        result.update(received=received, total=total)
    elif kind == "completed":
        keys |= {"received"}
        result["received"] = _integer(message.get("received"))
    elif kind == "error":
        keys |= {"code", "message"}
        code = message.get("code")
        _need(type(code) is str and code in _ERRORS)
        text = _text(message.get("message"), 256, empty=True)
        # Error details remain local to the browser UI. A remote address,
        # header or cookie must not travel through a diagnostic message.
        _need(not re.search(r"(?i)https?://|(?:authorization|set-cookie|cookie)\s*[:=]", text))
        result.update(code=code, message=text)
    elif kind == "release":
        keys |= {"published"}
        _need(type(message.get("published")) is bool)
        result["published"] = message["published"]
    else:
        _need(kind in {"ready", "cancel", "cancelled", "released", "claim", "claimed"})
    _need(set(message) == keys)
    return result


def encode_message(message) -> bytes:
    raw = json.dumps(validate_message(message), ensure_ascii=False, allow_nan=False,
                     separators=(",", ":")).encode("utf-8")
    _need(0 < len(raw) <= MAX_MESSAGE_BYTES, "来源连接消息超过上限")
    return raw


def _pairs(values):
    result = {}
    for key, value in values:
        _need(key not in result, "来源连接消息包含重复字段")
        result[key] = value
    return result


def decode_message(raw) -> dict:
    _need(type(raw) is bytes and 0 < len(raw) <= MAX_MESSAGE_BYTES, "来源连接消息超过上限")
    try:
        message = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs,
                             parse_constant=lambda _value: (_ for _ in ()).throw(ValueError()))
    except ConnectionProtocolError:
        raise
    except (ValueError, UnicodeError, RecursionError):
        raise ConnectionProtocolError("来源连接消息编码无效") from None
    return validate_message(message)


def send_message(connection, message) -> None:
    raw = encode_message(message)
    try:
        connection.send_bytes(raw)
    except (OSError, EOFError, ValueError):
        raise ConnectionProtocolError("来源连接已关闭，请重新连接") from None


def _deadline(timeout):
    _need(type(timeout) in (int, float) and math.isfinite(timeout) and 0 < timeout <= 3600,
          "来源连接等待时间无效")
    return time.monotonic() + float(timeout)


def _check(deadline, cancel):
    if cancel is not None and cancel():
        raise ConnectionCancelled("来源连接已取消")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ConnectionProtocolError("来源连接超时，请重新连接")
    return remaining


def _wait(connection, deadline, cancel):
    while True:
        remaining = _check(deadline, cancel)
        try:
            if connection.poll(min(0.05, remaining)):
                return
        except (OSError, EOFError, ValueError):
            raise ConnectionProtocolError("来源连接已关闭，请重新连接") from None


def receive_message(connection, *, timeout=30, cancel=None) -> dict:
    deadline = _deadline(timeout)
    _wait(connection, deadline, cancel)
    try:
        raw = connection.recv_bytes(MAX_MESSAGE_BYTES)
    except (OSError, EOFError, ValueError):
        raise ConnectionProtocolError("来源连接已关闭或消息超过上限") from None
    _check(deadline, cancel)
    return decode_message(raw)


def connection_environment(environ=None) -> tuple[str, bytes]:
    """Read only the two explicit connection keys when this function is called."""
    environment = os.environ if environ is None else environ
    _need(isinstance(environment, Mapping), "来源连接环境无效")
    pipe, nonce = environment.get(PIPE_ENV), environment.get(NONCE_ENV)
    _need(type(pipe) is str and _PIPE.fullmatch(pipe) is not None,
          "来源连接不可用，请重新连接")
    _need(type(nonce) is str and _HEX64.fullmatch(nonce) is not None,
          "来源连接不可用，请重新连接")
    return pipe, bytes.fromhex(nonce)


def _new_pipe_connection(address, deadline, cancel):
    """The standard PipeClient creation steps with bounded WaitNamedPipe calls."""
    import _winapi
    from multiprocessing.connection import PipeConnection

    while True:
        remaining = _check(deadline, cancel)
        try:
            _winapi.WaitNamedPipe(address, max(1, min(50, int(remaining * 1000))))
            handle = _winapi.CreateFile(address, _winapi.GENERIC_READ | _winapi.GENERIC_WRITE,
                                        0, _winapi.NULL, _winapi.OPEN_EXISTING,
                                        _winapi.FILE_FLAG_OVERLAPPED, _winapi.NULL)
        except OSError as error:
            if getattr(error, "winerror", None) in (2, _winapi.ERROR_SEM_TIMEOUT, _winapi.ERROR_PIPE_BUSY):
                # A pipe not created yet is a normal startup race. WaitNamedPipe
                # returns immediately for a missing name, so back off boundedly.
                if getattr(error, "winerror", None) == 2:
                    time.sleep(min(0.01, _check(deadline, cancel)))
                continue
            raise ConnectionProtocolError("来源连接不可用，请重新连接") from None
        try:
            _winapi.SetNamedPipeHandleState(handle, _winapi.PIPE_READMODE_MESSAGE, None, None)
            return PipeConnection(handle)
        except BaseException:
            _winapi.CloseHandle(handle)
            raise


class _AuthenticationConnection:
    """Keep the standard HMAC handshake while bounding every receive."""
    def __init__(self, connection, deadline, cancel):
        self.connection, self.deadline, self.cancel = connection, deadline, cancel

    def recv_bytes(self, maximum):
        _wait(self.connection, self.deadline, self.cancel)
        value = self.connection.recv_bytes(maximum)
        _check(self.deadline, self.cancel)
        return value

    def send_bytes(self, value):
        _check(self.deadline, self.cancel)
        self.connection.send_bytes(value)


def open_client_from_environment(*, timeout=10, cancel=None, environ=None):
    """Connect with the standard AF_PIPE mutual HMAC protocol and no threads.

    This is wire-compatible with ``multiprocessing.connection.Listener``. It
    uses Client's standard PipeConnection, answer_challenge and deliver_challenge
    operations; only pipe creation and authentication receives add a deadline.
    A failed handshake closes the exact handle created by this call.
    """
    address, authkey = connection_environment(environ)
    deadline = _deadline(timeout)
    _need(os.name == "nt", "此来源连接需要 Windows 完整版")
    connection = None
    try:
        connection = _new_pipe_connection(address, deadline, cancel)
        from multiprocessing.connection import answer_challenge, deliver_challenge

        bounded = _AuthenticationConnection(connection, deadline, cancel)
        answer_challenge(bounded, authkey)
        deliver_challenge(bounded, authkey)
        _check(deadline, cancel)
        return connection
    except (ConnectionProtocolError, KeyboardInterrupt, SystemExit):
        if connection is not None:
            connection.close()
        raise
    except Exception:
        if connection is not None:
            connection.close()
        raise ConnectionProtocolError("来源连接认证失败，请重新连接") from None


def authenticate_server(connection, authkey, *, timeout=2, cancel=None) -> None:
    """Mutually authenticate a raw ``Listener(authkey=None).accept()`` result.

    The standard Listener performs this same deliver/answer sequence. Keeping
    it outside accept makes every authentication receive bounded and gives the
    broker ownership of the accepted connection before an untrusted peer can
    stall. A failed or cancelled authentication closes that exact connection.
    """
    try:
        _need(type(authkey) is bytes and len(authkey) == 32, "来源连接认证参数无效")
        deadline = _deadline(timeout)
        from multiprocessing.connection import answer_challenge, deliver_challenge

        bounded = _AuthenticationConnection(connection, deadline, cancel)
        deliver_challenge(bounded, authkey)
        answer_challenge(bounded, authkey)
        _check(deadline, cancel)
    except (ConnectionProtocolError, KeyboardInterrupt, SystemExit):
        connection.close()
        raise
    except Exception:
        connection.close()
        raise ConnectionProtocolError("来源连接认证失败，请重新连接") from None


def stop_accept_listener(listener, accept_thread, stop_event, *, address=None, timeout=2) -> None:
    """Wake, join and close this broker's raw AF_PIPE accept listener.

    Call from a cleanup worker, never from the GUI thread. The accept loop must
    check this same stop_event immediately after accept and close the wakeup
    connection instead of authenticating or dispatching it. Closing a standard
    PipeListener alone does not close the handle already popped by accept.

    This call creates no threads. Timeout keeps the listener owned by its
    caller and raises; it must not be forgotten or replaced by a new broker.
    Client handler connections/threads remain separately owned by the broker.
    """
    deadline = _deadline(timeout)
    _need(accept_thread is not threading.current_thread(), "不能从接收线程等待自身退出")
    stop_event.set()
    if not accept_thread.is_alive():
        if accept_thread.ident is not None:
            accept_thread.join(0)
        listener.close()
        return
    try:
        endpoint = listener.address if address is None else address
    except (AttributeError, OSError):
        raise ConnectionProtocolError("来源监听器地址不可用") from None
    _need(type(endpoint) is str and _PIPE.fullmatch(endpoint) is not None, "来源监听器地址无效")
    while accept_thread.is_alive():
        _check(deadline, None)
        wakeup = None
        try:
            wakeup = _new_pipe_connection(endpoint, deadline, None)
        except ConnectionProtocolError:
            if not accept_thread.is_alive():
                break
            raise
        finally:
            if wakeup is not None:
                wakeup.close()
        accept_thread.join(min(0.05, max(0.0, deadline - time.monotonic())))
    accept_thread.join(0)
    listener.close()


__all__ = ["PIPE_ENV", "NONCE_ENV", "MAX_MESSAGE_BYTES", "MAX_PAYLOAD_BYTES",
           "ConnectionProtocolError", "ConnectionCancelled", "validate_message", "encode_message",
           "decode_message", "send_message", "receive_message", "connection_environment",
           "open_client_from_environment", "authenticate_server", "stop_accept_listener"]
