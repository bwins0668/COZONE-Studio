"""Coin-farming loop over the p5vod lottery endpoint.

Protocol facts recovered from a reference desktop downloader artefact and kept
byte-faithful here:

* one draw is ``POST /lottery/add`` with body ``{"prizeType": 0, "type": 1}``
  through the shared AES-CBC transport of :mod:`cozone.core.vhub_p5_client`;
* every successful draw conventionally credits +200 coins (client-side
  estimate used by the reference UI);
* the FIRST failed attempt aborts the whole run and surfaces the server's
  message; later transient failures are tolerated and counted;
* a stop predicate may end the run early between attempts;
* per-attempt progress is reported as ``(index, total, ok_count, est_gain)``;
* the authoritative balance is re-read via ``/user/userInfo`` when the run
  finishes normally.

The client module keeps its zero-lottery-token contract intact (see
``tests/test_v111_p5_client.py``); every farming verb lives in this leaf so
the existing AST guards stay untouched. Zero PySide6 and zero new third-party
dependencies: stdlib plus the existing client only, so Full and Lite builds
stay clean and the module is headless-testable.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Callable

from .vhub_p5_client import P5VodClient, _is_stopped, _safe_int

logger = logging.getLogger(__name__)

__all__ = [
    "ESTIMATED_COIN_PER_HIT",
    "LOTTERY_ADD_PATH",
    "P5FarmResult",
    "farm_coins",
]

LOTTERY_ADD_PATH = "/lottery/add"
#: exact request body the reference client sends for every draw
_LOTTERY_BODY: dict[str, Any] = {"prizeType": 0, "type": 1}
ESTIMATED_COIN_PER_HIT = 200
_STOP_SLEEP_CHUNK_S = 0.2


@dataclass(frozen=True)
class P5FarmResult:
    """Immutable outcome of one coin-farming run (safe to marshal to the GUI)."""

    times: int           # requested number of draws
    attempts: int        # attempts actually made before stopping or aborting
    ok: int              # draws the server answered with code 200
    failed: int          # tolerated mid-run failures (attempt > 1, code != 200)
    estimated_gain: int  # ok * ESTIMATED_COIN_PER_HIT (reference accounting)
    coin_before: int     # balance read before the run started
    coin_after: int      # balance read after the run ended (== before on abort)
    actual_delta: int    # coin_after - coin_before (authoritative change)
    stopped_early: bool  # the stop predicate cut the run short
    error: str           # "" unless the first attempt failed (redacted message)


def _refresh_quietly(client: Any) -> Any:
    try:
        return client.refresh_account()
    except Exception as exc:  # noqa: BLE001 - balance bookkeeping must never kill a run
        logger.warning("p5 farm: balance refresh skipped (%s)", type(exc).__name__)
        return None


def _sleep_stop_aware(seconds: float, stop: Any) -> None:
    remaining = float(seconds or 0.0)
    while remaining > 1e-6:
        if _is_stopped(stop):
            return
        chunk = min(remaining, _STOP_SLEEP_CHUNK_S)
        time.sleep(chunk)
        remaining -= chunk


def _server_message(resp: Any) -> str:
    if isinstance(resp, dict):
        for key in ("message", "msg"):
            val = resp.get(key)
            if val is not None and str(val).strip():
                return str(val).strip()
    return ""


def _redact(client: Any, text: str) -> str:
    fn = getattr(client, "_redact_text", None)
    if callable(fn):
        try:
            return str(fn(text))
        except Exception:  # noqa: BLE001 - fall through to the raw text
            pass
    return str(text or "")


def farm_coins(
    client: P5VodClient,
    times: int,
    *,
    progress: Callable[[int, int, int, int], None] | None = None,
    stop: Any = None,
    interval_s: float = 0.0,
) -> P5FarmResult:
    """Run up to ``times`` lottery draws against the signed-in p5vod account.

    Mirrors the reference downloader's farming loop exactly: strict
    ``code == 200`` success check, first-failure abort with the server message
    (redacted when the client can), tolerated transient mid-run failures,
    stop-predicate early exit, per-attempt ``(index, total, ok, est_gain)``
    progress callbacks, and a final authoritative balance re-read. Always
    returns a :class:`P5FarmResult`; nothing is raised for ordinary failures.
    """
    n = max(0, int(times or 0))

    before_info = _refresh_quietly(client)
    coin_before = _safe_int(getattr(before_info, "coin", 0), 0) if before_info is not None else 0

    ok = 0
    failed = 0
    attempts = 0
    stopped_early = False
    error = ""

    for i in range(1, n + 1):
        if _is_stopped(stop):
            stopped_early = True
            break
        attempts = i
        resp: Any
        try:
            resp = client._call_authed_api(LOTTERY_ADD_PATH, dict(_LOTTERY_BODY))
        except Exception as exc:  # noqa: BLE001 - transport exhaustion; mirror the reference's lenient call()
            resp = {"code": None, "message": str(exc)}
        code = resp.get("code") if isinstance(resp, dict) else None
        if str("" if code is None else code).strip() == "200":
            ok += 1
        else:
            msg = _server_message(resp)
            if i == 1:
                detail = msg or ("" if code is None else str(code)) or "接口无响应"
                error = _redact(client, f"失败：{detail}")
                logger.warning("p5 farm aborted on first draw: %s", error)
                break
            failed += 1
            logger.info("p5 farm: draw %d/%d failed (%s), continuing", i, n, msg or code)
        if progress is not None:
            try:
                progress(i, n, ok, ok * ESTIMATED_COIN_PER_HIT)
            except Exception:  # noqa: BLE001 - a broken reporter must not kill the run
                pass
        if interval_s > 0.0 and i < n:
            _sleep_stop_aware(interval_s, stop)

    if error:
        # Reference semantics: a first-attempt failure returns immediately,
        # without the trailing balance refresh.
        coin_after = coin_before
    else:
        after_info = _refresh_quietly(client)
        coin_after = (
            _safe_int(getattr(after_info, "coin", coin_before), coin_before)
            if after_info is not None
            else coin_before
        )

    result = P5FarmResult(
        times=n,
        attempts=attempts,
        ok=ok,
        failed=failed,
        estimated_gain=ok * ESTIMATED_COIN_PER_HIT,
        coin_before=coin_before,
        coin_after=coin_after,
        actual_delta=coin_after - coin_before,
        stopped_early=stopped_early,
        error=error,
    )
    logger.info(
        "p5 farm finished: ok=%d/%d failed=%d est=+%d delta=%+d stopped=%s err=%s",
        ok, n, failed, result.estimated_gain, result.actual_delta,
        stopped_early, bool(error),
    )
    return result
