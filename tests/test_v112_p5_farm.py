"""Offline tests for the p5vod coin-farming stitch (added on top of v1.1.1).

Three layers, 100% offline (no DNS, no real hosts):

1. ``farm_coins()`` loop semantics against duck-typed clients — reference-exact
   first-failure abort, tolerated mid-run failures, stop predicate, per-attempt
   progress reporting, balance bookkeeping, redaction, pacing.
2. Wire fidelity through the real ``P5VodClient`` and an in-process encrypted
   loopback server — exact POST body, headers, envelope round-trip, auth-expiry
   relogin, state persistence of the new balance.
3. ``DbP5AccountDialog`` farm card wiring offscreen — start/stop, progress
   marshalled from the worker thread, summary rendering, shutdown cleanup.
"""
from __future__ import annotations

import ast
import json
import re
import threading
import time
from dataclasses import FrozenInstanceError, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from cozone.core import vhub_p5_farm as farm_mod
from cozone.core.vhub_p5_client import (
    P5_STATE_FILENAME,
    P5_UA,
    P5VodClient,
    p5_decrypt_payload,
    p5_encrypt_payload,
)

ROOT = Path(__file__).resolve().parents[1]
FARM_SRC_PATH = ROOT / "cozone" / "core" / "vhub_p5_farm.py"

_SEED_OAUTH = "aaaa1111bbbb2222cccc3333dddd4444"
_SEED_TOKEN = "tok_seed_abc123"


# --------------------------------------------------------------------------- source guards


def test_farm_module_source_invariants() -> None:
    raw = FARM_SRC_PATH.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "vhub_p5_farm.py must not have UTF-8 BOM"
    assert b"\r\n" not in raw, "vhub_p5_farm.py must use pure LF line endings"
    src = raw.decode("utf-8")
    assert not re.findall(r"#[0-9a-fA-F]{6}\b", src), "no hardcoded hex colors allowed"
    tree = ast.parse(src)
    top_mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            top_mods.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            top_mods.add(node.module.split(".")[0])
    assert not any(m.startswith("PySide6") or m.startswith("shiboken") for m in top_mods), top_mods
    top_mods.discard("__future__")
    assert top_mods <= {"logging", "time", "dataclasses", "typing"}, top_mods


# --------------------------------------------------------------------------- 1. loop semantics


class _SeedInfo:
    """P5AccountInfo stand-in carrying just what the farming loop reads."""

    def __init__(self, coin: int) -> None:
        self.coin = int(coin)
        self.oauth_id = _SEED_OAUTH
        self.nickname = "游客_测试"


class _ScriptedClient:
    """Duck-typed P5VodClient whose lottery outcomes are scripted per attempt."""

    def __init__(
        self,
        outcomes: list[dict[str, Any]] | None = None,
        coins: tuple[int, ...] = (0,),
        raise_on: set[int] | None = None,
    ) -> None:
        self.outcomes = list(outcomes or [])
        self.coins = list(coins)
        self.raise_on = set(raise_on or ())
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.refresh_count = 0
        self.redact_secret = "SEKRET-TOKEN-VALUE"

    # -- client contract used by farm_coins ---------------------------------
    def refresh_account(self) -> _SeedInfo:
        self.refresh_count += 1
        idx = min(self.refresh_count - 1, len(self.coins) - 1)
        return _SeedInfo(self.coins[idx] if self.coins else 0)

    def _call_authed_api(self, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        self.calls.append((str(path), dict(body or {})))
        draws = [c for c in self.calls if c[0] == "/lottery/add"]
        n = len(draws)
        if n in self.raise_on:
            raise RuntimeError("接口请求失败：所有线路均无响应")
        if not self.outcomes:
            return {"code": 200, "message": "ok", "data": {}}
        return dict(self.outcomes[min(n - 1, len(self.outcomes) - 1)])

    def _redact_text(self, text: str) -> str:
        return str(text).replace(self.redact_secret, "***")

    @property
    def draw_calls(self) -> list[tuple[str, dict[str, Any]]]:
        return [c for c in self.calls if c[0] == "/lottery/add"]


_OK = {"code": 200, "message": "ok", "data": {}}
_FAIL = {"code": 400, "message": "抽奖过于频繁", "data": {}}


def test_all_success_full_accounting() -> None:
    client = _ScriptedClient(outcomes=[_OK, _OK, _OK], coins=(10, 710))
    res = farm_mod.farm_coins(client, 3)
    assert res.times == 3 and res.attempts == 3 and res.ok == 3
    assert res.failed == 0 and res.error == "" and res.stopped_early is False
    assert res.estimated_gain == 600  # reference accounting: +200 per success
    assert res.coin_before == 10 and res.coin_after == 710 and res.actual_delta == 700
    assert client.refresh_count == 2  # baseline + trailing authoritative read
    assert all(path == "/lottery/add" for path, _ in client.draw_calls)
    assert all(body == {"prizeType": 0, "type": 1} for _, body in client.draw_calls)


def test_first_failure_aborts_reference_style_without_trailing_refresh() -> None:
    client = _ScriptedClient(outcomes=[{"code": 500, "message": "余额不足"}], coins=(5,))
    res = farm_mod.farm_coins(client, 5)
    assert res.attempts == 1 and res.ok == 0 and res.failed == 0
    assert res.stopped_early is False
    assert res.error.startswith("失败：") and "余额不足" in res.error
    assert len(client.draw_calls) == 1  # no further draws after the first failure
    assert client.refresh_count == 1  # reference semantics: abort skips final refresh
    assert res.coin_after == res.coin_before == 5 and res.actual_delta == 0


def test_first_failure_message_is_redacted() -> None:
    secret = "SEKRET-TOKEN-VALUE"
    client = _ScriptedClient(outcomes=[{"code": 500, "message": f"凭证失效 {secret}"}])
    res = farm_mod.farm_coins(client, 1)
    assert "***" in res.error and secret not in res.error


def test_string_code_and_msg_key_are_accepted() -> None:
    client = _ScriptedClient(outcomes=[{"code": "200", "msg": "ok"}, _FAIL, _OK])
    res = farm_mod.farm_coins(client, 3)
    assert res.ok == 2 and res.failed == 1 and res.error == ""


def test_midrun_exception_is_tolerated_and_counted() -> None:
    client = _ScriptedClient(outcomes=[_OK] * 4, raise_on={2})
    res = farm_mod.farm_coins(client, 4)
    assert res.attempts == 4 and res.ok == 3 and res.failed == 1
    assert res.error == "" and res.estimated_gain == 600


def test_progress_reports_exact_reference_sequence() -> None:
    client = _ScriptedClient(outcomes=[_OK, _FAIL, _OK, _OK])
    seen: list[tuple[int, int, int, int]] = []
    res = farm_mod.farm_coins(
        client, 4, progress=lambda i, t, ok, est: seen.append((i, t, ok, est))
    )
    assert seen == [(1, 4, 1, 200), (2, 4, 1, 200), (3, 4, 2, 400), (4, 4, 3, 600)]
    assert res.ok == 3 and res.failed == 1


def test_broken_progress_callback_never_kills_the_run() -> None:
    client = _ScriptedClient(outcomes=[_OK, _OK])

    def _boom(i: int, t: int, ok: int, est: int) -> None:
        raise ValueError("reporter down")

    res = farm_mod.farm_coins(client, 2, progress=_boom)
    assert res.ok == 2 and res.attempts == 2 and res.error == ""


def test_stop_predicate_breaks_early_and_still_reconciles() -> None:
    client = _ScriptedClient(outcomes=[_OK] * 5, coins=(0, 400))
    stop = lambda: len(client.draw_calls) >= 2  # noqa: E731 - concise predicate for the test
    res = farm_mod.farm_coins(client, 5, stop=stop)
    assert res.attempts == 2 and res.ok == 2
    assert res.stopped_early is True and res.error == ""
    assert client.refresh_count == 2  # early exit still reconciles the balance
    assert res.actual_delta == 400


def test_zero_and_negative_times_do_no_draws_but_reconcile() -> None:
    for n in (0, -5):
        client = _ScriptedClient(coins=(3, 9))
        res = farm_mod.farm_coins(client, n)
        assert res.times == max(0, n) and res.attempts == 0 and res.ok == 0
        assert res.error == "" and client.draw_calls == []
        assert client.refresh_count == 2 and res.actual_delta == 6


def test_interval_paces_in_small_stop_aware_chunks(monkeypatch: pytest.MonkeyPatch) -> None:
    chunks: list[float] = []
    monkeypatch.setattr(farm_mod.time, "sleep", lambda s: chunks.append(float(s)))
    client = _ScriptedClient(outcomes=[_OK, _OK])
    res = farm_mod.farm_coins(client, 2, interval_s=0.5)
    assert res.ok == 2
    assert len(chunks) == 3 and all(c <= 0.2 + 1e-9 for c in chunks[:2])
    assert abs(sum(chunks) - 0.5) < 1e-6  # paced between draws, never after the last one

    chunks.clear()
    farm_mod.farm_coins(_ScriptedClient(), 1, interval_s=0.0)
    assert chunks == []  # zero interval means zero sleeping


def test_result_is_an_immutable_frozen_record() -> None:
    client = _ScriptedClient()
    res = farm_mod.farm_coins(client, 1)
    with pytest.raises(FrozenInstanceError):
        res.ok = 99  # type: ignore[misc]
    again = replace(res, ok=res.ok + 1)
    assert again.ok == res.ok + 1


# --------------------------------------------------------------------------- 2. wire fidelity


class _LoopbackP5Server:
    """In-process encrypted P5 mock API on 127.0.0.1 (same pattern as v1.1.1 tests)."""

    def __init__(self, handler_fn: Any) -> None:
        self._handler_fn = handler_fn
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw_body = self.rfile.read(length) if length > 0 else b""
                decoded: Any = None
                if raw_body:
                    try:
                        decoded = json.loads(p5_decrypt_payload(raw_body.decode("utf-8")))
                    except Exception:  # noqa: BLE001
                        decoded = raw_body.decode("utf-8", errors="replace")
                rec = {
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "raw_body": raw_body,
                    "body": decoded,
                }
                with parent._lock:
                    parent.requests.append(rec)
                status, resp_headers, resp_bytes = parent._handler_fn(rec)
                self.send_response(status)
                has_cl = False
                for k, v in (resp_headers or {}).items():
                    if k.lower() == "content-length":
                        has_cl = True
                    self.send_header(k, v)
                if not has_cl:
                    self.send_header("Content-Length", str(len(resp_bytes)))
                self.end_headers()
                if resp_bytes:
                    self.wfile.write(resp_bytes)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2.0)


def _enc_json_resp(
    data_obj: Any,
    *,
    code: int = 200,
    message: str = "ok",
    status: int = 200,
) -> tuple[int, dict[str, str], bytes]:
    payload: dict[str, Any] = {"code": code, "message": message}
    if data_obj is not None:
        payload["data"] = p5_encrypt_payload(json.dumps(data_obj, ensure_ascii=False))
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return status, {"Content-Type": "application/json;charset=UTF-8"}, raw


def _seed_state_file(path: Path, coin: int = 0) -> None:
    path.write_text(
        json.dumps(
            {
                "schema": 1,
                "current_oauth": _SEED_OAUTH,
                "auto_unlock": False,
                "preferred_host": "",
                "accounts": {
                    _SEED_OAUTH: {
                        "oauth_id": _SEED_OAUTH,
                        "token": _SEED_TOKEN,
                        "nickname": "游客_测试",
                        "user_id": "1",
                        "coin": coin,
                        "host": "",
                    }
                },
            }
        ),
        encoding="utf-8",
    )


def test_wire_format_headers_body_and_balance_roundtrip(tmp_path: Path) -> None:
    state_path = tmp_path / P5_STATE_FILENAME
    _seed_state_file(state_path, coin=0)
    balance = {"totalCoin": 0}

    def handler(rec: dict[str, Any]):
        path = rec["path"]
        if path == "/user/userInfo":
            return _enc_json_resp({"nickname": "游客_测试", "id": "1", "totalCoin": balance["totalCoin"]})
        if path == "/lottery/add":
            balance["totalCoin"] += 200
            return _enc_json_resp({"prize": 200})
        return _enc_json_resp(None, code=404, message="not found")

    srv = _LoopbackP5Server(handler)
    client = P5VodClient(
        hosts=(srv.base_url,),
        state_path=state_path,
        allow_loopback_for_tests=True,
    )
    try:
        res = farm_mod.farm_coins(client, 2)
        assert res.ok == 2 and res.attempts == 2 and res.error == ""
        # Reference-exact request order: baseline read, draws, trailing read.
        assert [r["path"] for r in srv.requests] == [
            "/user/userInfo",
            "/lottery/add",
            "/lottery/add",
            "/user/userInfo",
        ]
        lottery_reqs = [r for r in srv.requests if r["path"] == "/lottery/add"]
        for req in lottery_reqs:
            assert req["body"] == {"prizeType": 0, "type": 1}  # decrypted server-side
            assert req["headers"]["user-agent"] == P5_UA
            assert "application/json" in req["headers"]["content-type"]
            assert req["headers"]["authorization"] == f"Bearer {_SEED_TOKEN}"
            # the wire body really is the AES envelope, not plain JSON
            assert b'"prizeType"' not in req["raw_body"]
        # Authoritative delta came from the mocked server balance.
        assert res.coin_before == 0 and res.coin_after == 400 and res.actual_delta == 400
        assert res.estimated_gain == 400
        # Persisted state reflects the refreshed balance.
        saved = json.loads(state_path.read_text(encoding="utf-8"))
        assert saved["accounts"][_SEED_OAUTH]["coin"] == 400
    finally:
        client.close()
        srv.close()


def test_auth_expiry_triggers_relogin_then_success(tmp_path: Path) -> None:
    state_path = tmp_path / P5_STATE_FILENAME
    _seed_state_file(state_path, coin=0)
    new_token = "tok_refreshed_999"
    draw_attempts = {"n": 0}

    def handler(rec: dict[str, Any]):
        path = rec["path"]
        if path == "/user/userInfo":
            auth = rec["headers"].get("authorization", "")
            data = {"nickname": "游客_测试", "id": "1", "totalCoin": 0}
            return _enc_json_resp(data) if auth == f"Bearer {new_token}" else _enc_json_resp(None, code=401, message="请登录")
        if path == "/user/login/v2":
            return _enc_json_resp({"token": new_token})
        if path == "/user/guest/register":
            return _enc_json_resp({"ok": True})
        if path == "/lottery/add":
            draw_attempts["n"] += 1
            if draw_attempts["n"] == 1:
                return _enc_json_resp(None, code=401, message="登录已过期")
            return _enc_json_resp({"prize": 200})
        return _enc_json_resp(None, code=404, message="not found")

    srv = _LoopbackP5Server(handler)
    client = P5VodClient(
        hosts=(srv.base_url,),
        state_path=state_path,
        allow_loopback_for_tests=True,
    )
    try:
        res = farm_mod.farm_coins(client, 1)
        # The first draw hits 401; the client relogins via /user/login/v2 and retries.
        assert res.ok == 1 and res.attempts == 1 and res.error == ""
        paths = [r["path"] for r in srv.requests]
        assert paths.count("/lottery/add") == 2
        assert "/user/login/v2" in paths
        last_draw = max(i for i, p in enumerate(paths) if p == "/lottery/add")
        assert paths.index("/user/login/v2") < last_draw
        login_reqs = [r for r in srv.requests if r["path"] == "/user/login/v2"]
        assert login_reqs[0]["body"] == {"oauthId": _SEED_OAUTH, "password": ""}
    finally:
        client.close()
        srv.close()


def test_transport_exhaustion_surfaces_as_first_draw_failure(tmp_path: Path) -> None:
    state_path = tmp_path / P5_STATE_FILENAME
    _seed_state_file(state_path, coin=7)

    def handler(rec: dict[str, Any]):
        return _enc_json_resp(None, code=500, message="boom")

    srv = _LoopbackP5Server(handler)
    client = P5VodClient(
        hosts=(srv.base_url,),
        state_path=state_path,
        timeout=(0.3, 0.6),
        allow_loopback_for_tests=True,
    )
    try:
        res = farm_mod.farm_coins(client, 3)
        assert res.attempts == 1 and res.ok == 0
        assert res.error.startswith("失败：")
        assert len([r for r in srv.requests if r["path"] == "/lottery/add"]) == 1
    finally:
        client.close()
        srv.close()


# --------------------------------------------------------------------------- 3. GUI wiring (offscreen)


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _flush_qt(qapp: Any) -> None:
    from PySide6.QtCore import QCoreApplication, QEvent

    qapp.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


def _wait_until(qapp: Any, predicate: Any, *, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    qapp.processEvents()
    return bool(predicate())


class _GuiFarmClient(_ScriptedClient):
    """Scripted client extended with the account-surface the dialog touches."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._acct = _SeedInfo(0)
        self._acct.oauth_id = _SEED_OAUTH
        self.saved_accounts = {_SEED_OAUTH: self._acct}

    @property
    def current_account(self) -> _SeedInfo:
        return self._acct

    @property
    def current_oauth(self) -> str:
        return self._acct.oauth_id

    def list_saved_accounts(self) -> list[_SeedInfo]:
        return [self._acct]

    def switch_account(self, oauth_id: str) -> _SeedInfo:  # pragma: no cover - unused here
        return self._acct

    def create_random_guest(self) -> _SeedInfo:  # pragma: no cover - unused here
        return self._acct

    def remove_saved_account(self, oauth_id: str) -> bool:  # pragma: no cover - unused here
        return False

    def ensure_authenticated(self) -> _SeedInfo:
        return self._acct


@pytest.fixture
def farm_dialog(qapp: Any, monkeypatch: pytest.MonkeyPatch):
    from cozone.gui.studio.db_p5_section import DbP5AccountDialog
    from cozone.gui.studio.theme import studio_theme

    studio_theme.apply("obsidian", app=qapp)
    client = _GuiFarmClient(outcomes=[_OK, _OK, _OK], coins=(0, 600))
    dlg = DbP5AccountDialog(client)
    dlg.show()
    _flush_qt(qapp)
    try:
        yield dlg, client
    finally:
        dlg.shutdown()
        dlg.close()
        dlg.deleteLater()
        _flush_qt(qapp)


def test_farm_card_widgets_and_copy(qapp: Any, farm_dialog) -> None:
    dlg, _client = farm_dialog
    assert dlg.farm_start_btn.text() == "开始刷币"
    assert dlg.farm_start_btn.isEnabled()
    assert not dlg.farm_stop_btn.isEnabled()
    assert dlg.farm_spin.minimum() == 1
    assert dlg.farm_spin.maximum() == 100000
    assert dlg.farm_spin.value() == 100
    assert dlg.farm_spin.accessibleName() == "刷币次数"
    assert not dlg.farm_status_lbl.isVisible()
    # tooltips stay inside the 20-char guard
    for w in (dlg.farm_start_btn, dlg.farm_stop_btn, dlg.farm_spin):
        assert len(re.sub(r"\s+", "", w.toolTip())) <= 20


def test_farm_success_flow_updates_summary_and_emits(qapp: Any, farm_dialog) -> None:
    dlg, client = farm_dialog
    events: list[Any] = []
    dlg.accounts_changed.connect(lambda: events.append("changed"))

    dlg.farm_spin.setValue(3)
    dlg.farm_start_btn.click()
    _flush_qt(qapp)
    # The scripted fake answers instantly, so the run may already be over here;
    # mid-flight button states are asserted deterministically in the gated
    # stop test below.
    assert _wait_until(qapp, lambda: dlg._farm_worker is None and client.refresh_count >= 2)
    _flush_qt(qapp)

    text = dlg.farm_status_lbl.text()
    assert dlg.farm_status_lbl.isVisible()
    assert "成功 3/3" in text and "预计 +600" in text and "+600" in text
    assert dlg.farm_status_lbl.property("role") == "ok"
    assert dlg.farm_start_btn.isEnabled() and not dlg.farm_stop_btn.isEnabled()
    assert events == ["changed"]
    assert len(client.draw_calls) == 3


def test_farm_first_failure_shows_redacted_error(qapp: Any, farm_dialog) -> None:
    dlg, client = farm_dialog
    client.outcomes = [{"code": 500, "message": "余额不足 SEKRET-TOKEN-VALUE"}]
    client.coins = (0,)

    dlg.farm_spin.setValue(2)
    dlg.farm_start_btn.click()
    assert _wait_until(qapp, lambda: dlg._farm_worker is None)
    _flush_qt(qapp)

    text = dlg.farm_status_lbl.text()
    assert dlg.farm_status_lbl.property("role") == "err"
    assert "失败：余额不足" in text and "***" in text and "SEKRET-TOKEN-VALUE" not in text
    assert len(client.draw_calls) == 1


def test_farm_progress_is_marshalled_to_the_gui_thread(qapp: Any, farm_dialog) -> None:
    dlg, client = farm_dialog
    client.outcomes = [_OK, _FAIL, _OK, _OK]
    received: list[tuple[int, int, int, int]] = []
    threads: list[str] = []
    main_thread = threading.current_thread().name

    def _record(i: int, t: int, ok: int, est: int) -> None:
        received.append((i, t, ok, est))
        threads.append(threading.current_thread().name)

    dlg.farm_progress.connect(_record)
    dlg.farm_spin.setValue(4)
    dlg.farm_start_btn.click()
    assert _wait_until(qapp, lambda: dlg._farm_worker is None)
    _flush_qt(qapp)

    assert received == [(1, 4, 1, 200), (2, 4, 1, 200), (3, 4, 2, 400), (4, 4, 3, 600)]
    assert threads and all(name == main_thread for name in threads), "progress must land on the GUI thread"


def test_farm_stop_button_yields_partial_summary(qapp: Any, farm_dialog) -> None:
    from cozone.gui.studio.db_p5_section import DbP5AccountDialog  # noqa: F401 - clarity only

    dlg, client = farm_dialog
    gate = threading.Event()
    started = threading.Event()

    def _slow_draw(path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        client.calls.append((str(path), dict(body or {})))
        started.set()
        gate.wait(5.0)
        return dict(_OK)

    client._call_authed_api = _slow_draw  # type: ignore[method-assign]
    client.outcomes = [_OK] * 10

    dlg.farm_spin.setValue(5)
    dlg.farm_start_btn.click()
    assert _wait_until(qapp, lambda: started.is_set())
    # mid-flight state is deterministic here: the draw blocks on the gate
    assert not dlg.farm_start_btn.isEnabled()
    assert dlg.farm_stop_btn.isEnabled()
    dlg.farm_stop_btn.click()
    gate.set()  # let the in-flight draw finish; the loop must break at the next check
    assert _wait_until(qapp, lambda: dlg._farm_worker is None)
    _flush_qt(qapp)

    text = dlg.farm_status_lbl.text()
    assert "已提前停止" in text and "成功 1/5" in text
    assert len(client.draw_calls) == 1
    assert dlg.farm_start_btn.isEnabled()


def test_shutdown_cancels_running_farm_without_rogue_popups(qapp: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from PySide6.QtWidgets import QApplication

    from cozone.gui.studio.db_p5_section import DbP5AccountDialog
    from cozone.gui.studio.theme import studio_theme

    studio_theme.apply("obsidian", app=qapp)
    client = _GuiFarmClient(outcomes=[_OK], coins=(0,))
    gate = threading.Event()
    started = threading.Event()

    def _blocking_draw(path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        client.calls.append((str(path), dict(body or {})))
        started.set()
        gate.wait(5.0)
        return dict(_OK)

    client._call_authed_api = _blocking_draw  # type: ignore[method-assign]
    dlg = DbP5AccountDialog(client)
    try:
        dlg.farm_spin.setValue(3)
        dlg.farm_start_btn.click()
        assert _wait_until(qapp, lambda: started.is_set())
        dlg.shutdown()
        dlg.shutdown()  # idempotent
        gate.set()
        _flush_qt(qapp)
        assert dlg._farm_worker is None
        assert dlg._shut is True
        rogue = [w for w in QApplication.topLevelWidgets() if w.isVisible()]
        assert all(w is not dlg for w in rogue)
    finally:
        gate.set()
        dlg.close()
        dlg.deleteLater()
        _flush_qt(qapp)
