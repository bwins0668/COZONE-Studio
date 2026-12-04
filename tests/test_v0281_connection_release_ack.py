import threading
import time

import pytest

from cozone.engines import collection_connection_engine as E
from cozone.core import collection_connection_ipc as IPC
from cozone.core.errors import UnsupportedError
from test_v0281_collection_connection_engine import BrowserConnection, emitter, install_connection, spec_for
from test_v028_ebook_validation import pdf_bytes


class DelayedReleaseConnection(BrowserConnection):
    def __init__(self, raw):
        super().__init__(raw)
        self.release_sent = threading.Event()
        self.allow_ack = threading.Event()
        self.ack_delivered = False
        self.closed_before_ack = False

    def send_bytes(self, raw):
        message = IPC.decode_message(raw)
        if message["t"] == "release":
            self.sent.append(message)
            self.release_sent.set()
            return
        super().send_bytes(raw)

    def poll(self, timeout=0):
        if self.incoming:
            return True
        if self.release_sent.is_set() and self.allow_ack.wait(timeout):
            return True
        return False

    def recv_bytes(self, maximum):
        if self.incoming:
            return super().recv_bytes(maximum)
        assert self.release_sent.is_set() and self.allow_ack.is_set()
        self.ack_delivered = True
        return IPC.encode_message({"v": 1, "t": "released"})

    def close(self):
        self.closed_before_ack = not self.ack_delivered
        super().close()


def test_success_does_not_return_until_broker_acknowledges_release(tmp_path, monkeypatch):
    connection = DelayedReleaseConnection(pdf_bytes())
    install_connection(monkeypatch, connection)
    spec, (em, events) = spec_for(tmp_path), emitter()
    returned, failures = threading.Event(), []

    def worker():
        try:
            E.CollectionConnectionEngine().run(spec, em)
            # run_worker emits done only after the engine returns.
            em.done()
        except BaseException as error:
            failures.append(error)
        finally:
            returned.set()

    thread = threading.Thread(target=worker)
    thread.start()
    try:
        assert connection.release_sent.wait(3)
        assert not returned.wait(0.1), "engine returned before the broker consumed release"
        assert not any(event["t"] == "done" for event in events)
    finally:
        connection.allow_ack.set()
        thread.join(3)
    assert not thread.is_alive() and not failures
    assert connection.ack_delivered and not connection.closed_before_ack
    assert em.ok == 1 and em.fail == 0
    assert len([event for event in events if event["t"] == "done"]) == 1


class FailedReleaseConnection(BrowserConnection):
    def __init__(self, raw, mode, em):
        super().__init__(raw)
        self.mode, self.em, self.release_seen = mode, em, False

    def send_bytes(self, raw):
        message = IPC.decode_message(raw)
        if message["t"] != "release":
            return super().send_bytes(raw)
        self.sent.append(message)
        self.release_seen = True
        if self.mode == "cancel":
            self.em.control.put({"op": "stop", "why": "cancel"})
        elif self.mode == "expired":
            self.incoming.append({"v": 1, "t": "error", "code": "expired", "message": "已过期"})
        elif self.mode == "wrong_type":
            self.incoming.append({"v": 1, "t": "ready"})

    def poll(self, timeout=0):
        if self.incoming or self.release_seen and self.mode in ("eof", "malformed"):
            return True
        if timeout:
            time.sleep(min(timeout, 0.01))
        return False

    def recv_bytes(self, maximum):
        if self.release_seen and self.mode == "eof":
            raise EOFError
        if self.release_seen and self.mode == "malformed":
            return b'{"v":1,"t":"released","unexpected":true}'
        return super().recv_bytes(maximum)


@pytest.mark.parametrize("mode", ["timeout", "eof", "malformed", "wrong_type", "expired", "cancel"])
def test_unconfirmed_release_closes_without_double_counting_published_file(tmp_path, monkeypatch, mode):
    raw = pdf_bytes()
    spec, (em, events) = spec_for(tmp_path), emitter()
    connection = FailedReleaseConnection(raw, mode, em)
    install_connection(monkeypatch, connection)
    monkeypatch.setattr(E, "RELEASE_ACK_SECONDS", 0.1)
    started = time.monotonic()
    E.CollectionConnectionEngine().run(spec, em)
    assert time.monotonic() - started < 2
    assert E.connection_output_path(spec).read_bytes() == raw
    assert connection.closed and len([m for m in connection.sent if m["t"] == "release"]) == 1
    assert len([event for event in events if event["t"] == "file"]) == 1
    assert em.ok == 1 and em.fail == 0 and not any(event["t"] == "error" for event in events)
    warnings = [event["msg"] for event in events if event["t"] == "log" and event["level"] == "warn"]
    assert len(warnings) == 1 and "文件已保存" in warnings[0] and "尚未确认" in warnings[0]


def test_release_ack_failure_does_not_replace_original_validation_error(tmp_path, monkeypatch):
    failure = UnsupportedError("original validation rejection")
    spec, (em, events) = spec_for(tmp_path), emitter()
    connection = FailedReleaseConnection(pdf_bytes(), "malformed", em)
    install_connection(monkeypatch, connection)

    def reject(*args):
        raise failure

    monkeypatch.setattr(E, "_validate_payload", reject)
    with pytest.raises(UnsupportedError) as observed:
        E.CollectionConnectionEngine().run(spec, em)
    assert observed.value is failure and connection.closed
    assert em.ok == 0 and em.fail == 0 and not any(event["t"] == "file" for event in events)
    assert connection.sent[-1] == {"v": 1, "t": "release", "published": False}
