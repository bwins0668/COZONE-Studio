"""Real input, Qt, scheduler gates and real worker against loopback extractor data.

Only the old fixture builder is reused; no existing test function is invoked.
"""
from pathlib import Path
import threading
import time

import pytest
from PySide6.QtTest import QTest

from cozone.core import scheduler as S
from cozone.core.local_wait_view import project
from cozone.gui import mw_input
from cozone.gui.path_preview_controller import PathPreviewController
from tests import qt_helpers
from test_v018_e2e import world as _world, pump, describe
from test_pinterest_engine import PIN, response as pin_response

world = _world


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def test_input_accepts_unavailable_path_then_rechecks_without_clearing_other_gates(world, monkeypatch):
    server = world.server
    server.add_json("www.pinterest.com", "/resource/PinResource/get/", pin_response(PIN))
    image = b"\xff\xd8" + b"J" * 512
    server.add("cdn.example.test", "/pin.jpg", image)
    window = world.start()
    window.sched.set_paused(True)
    main_thread = threading.get_ident()
    available, probes = [False], []
    def root_available(path):
        probes.append((str(path), threading.get_ident()))
        assert threading.get_ident() != main_thread, "GUI performed a synchronous root probe"
        return available[0]
    monkeypatch.setattr(S, "root_available", root_available)
    monkeypatch.setattr(mw_input, "root_available", lambda *a: pytest.fail("web admission probed path on GUI"))
    controller = PathPreviewController(window)
    descriptions = []
    controller.result_ready.connect(descriptions.append)
    controller.request(window.s.out_dir, "平台 / 作者")
    assert pump(lambda: bool(descriptions))
    assert descriptions[-1].description.writable is None
    assert controller.statistics()["started"] == 0 and not probes and not server.hits

    receipts = []
    window._input_controller_obj().receipt_ready.connect(receipts.append)
    world.paste(window, "https://www.pinterest.com/pin/123/")
    window._add_tasks()
    assert pump(lambda: len(window.sched.tasks) == 1 and bool(receipts))
    task = next(iter(window.sched.tasks.values()))
    assert task.spec.out_dir == window.s.out_dir and receipts[-1].items[0].status == "added"
    assert task._input_intent_id == receipts[-1].intent_id
    assert task.status == S.QUEUED and not server.hits
    window._set_paused(False)
    assert pump(lambda: task.local_wait == "root")
    assert {reason.code for reason in project(window.sched.peek_wait_snapshot([task.id]))} == {"root"}
    assert not server.hits and task.proc is None

    window._set_paused(True)
    until = time.time() + 600
    window.sched.cooldown_until["pinterest"] = until
    assert S._guard.hold("instagram", "synthetic test verification")
    window.sched._holding.add("instagram")
    available[0] = True
    assert window.sched.request_local_recheck([task.id]) == (task.id,)
    QTest.qWait(600)
    assert window.sched.paused and task.status == S.QUEUED and not server.hits
    assert window.sched.cooldown_until["pinterest"] == until
    assert "instagram" in window.sched._holding and S._guard.held("instagram")
    window._set_paused(False)
    assert pump(lambda: task.local_wait == "")
    assert task.status == S.QUEUED and task.proc is None and not server.hits
    assert {r.code for r in project(window.sched.peek_wait_snapshot([task.id]))} == {"cooldown"}
    # The existing cooldown expires; local recheck itself did not expire it.
    window.sched.cooldown_until["pinterest"] = time.time() - 1
    window.sched._wake.set()
    assert pump(lambda: not task.unfinished, 30), describe([task])
    assert task.status == S.DONE, describe([task])
    output = Path(window.s.out_dir) / "pinterest/alice/20260103_123_1.jpg"
    assert output.read_bytes() == image
    assert probes and all(thread != main_thread for _, thread in probes)
    assert S._guard.held("instagram") and "instagram" in window.sched._holding
    controller.close()


def test_root_recovery_never_releases_real_instagram_verification(world, monkeypatch):
    window = world.start()
    window.sched.set_paused(True)
    cookie = world.tmp / "synthetic-cookie.txt"
    cookie.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    window.s.cookies["instagram"] = {"mode": "file", "file": str(cookie)}
    assert S._guard.hold("instagram", "synthetic challenge")
    available = [False]
    monkeypatch.setattr(S, "root_available", lambda path: available[0])
    world.paste(window, "https://www.instagram.com/example/")
    window._add_tasks()
    assert pump(lambda: len(window.sched.tasks) == 1)
    task = next(iter(window.sched.tasks.values()))
    window._set_paused(False)
    assert pump(lambda: task.local_wait == "root")
    reasons = project(window.sched.peek_wait_snapshot([task.id]))
    assert {reason.code for reason in reasons} >= {"root", "verification"}
    available[0] = True
    assert window.sched.request_local_recheck([task.id]) == (task.id,)
    assert pump(lambda: task.local_wait == "" and task.message == S.VERIFY_GATE)
    assert task.status == S.QUEUED and task.proc is None
    assert S._guard.held("instagram") and not world.server.hits
