"""A fake long-task engine for tests (v0.14 contract C3), until G2's BT engine exists - and for the e2e tests after it.

``core/worker.fake_long_engine`` runs it for a long task (``models.LONG_PLATFORMS``: a magnet link) instead of the real
engine when ``OG_TEST_LONG_ENGINE`` holds its JSON config and the process runs under pytest (``PYTEST_CURRENT_TEST``,
which the suite's child processes inherit): through the REAL ``python -m cozone --worker`` (its control reader on fd
0, ``done``, ``_hard_exit(0)``) or an in-process ``run_worker``.  It never touches any network and writes only below
``spec.out_dir``.  Never active in a normal run (no pytest) or in the frozen bundle (no tests folder).

Config (every key optional):

* ``every`` (0.2): seconds between two status updates (``Emitter.transfer`` calls; the emitter sends at most one
  ``transfer`` event per second, a new state at once)
* ``total`` (8 MiB) / ``step`` (total / 10): wanted bytes / bytes per update; ``files`` (3, or the number of indices in
  ``options.bt['files']``), ``name`` ("fake-torrent"), ``peers`` (5), ``seeds`` (2), ``up`` (1024 B/s), ``hint`` ('')
* ``meta`` (0): seconds in state ``metadata`` first (total 0); ``check`` (0): then seconds in ``checking``
* ``finish`` (true): once every byte is there: ``moving``, the files (a few bytes each, ``<out_dir>/<name>/fN.bin``)
  with their file events, ``finished``, and the engine returns; false: it downloads until it is stopped
* ``stop_delay`` (0.2): seconds it "saves its resume data" after a stop request, then it raises ``StopRequested``
* ``ignore_stop`` (false): it never stops on request (for the scheduler's ``BT_STOP_GRACE`` kill)
* ``crash_after`` (null): ``os._exit(3)`` that many seconds in - no ``done`` (a native crash)
* ``silent_after`` (null): that many seconds in it goes silent for good - no event, no stop handling (a hung session;
  it leaves by itself after ``silent_for``, 120 s)
* ``error`` (null): ``{"kind": "transient", "msg": "..."}`` raised as an ``EngineError`` after ``error_after`` (0) s
* ``attempts`` ([]): per attempt (1-based) a dict merged over the config; the attempt count and the bytes done so far
  (the "resume data", kept at a stop) live in ``<out_dir>/.fake_long/<task id>.json``

It logs 「FAKE-LONG attempt=N files=... root=... done=...」 at its start, so a test can see what its spec carried.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from cozone.core.errors import EngineError, ErrorKind
from cozone.core.events import StopRequested
from cozone.core.torrent_meta import magnet_ident

DEFAULTS = {"every": 0.2, "total": 8 * 1024 * 1024, "step": None, "files": None, "name": "fake-torrent", "peers": 5,
            "seeds": 2, "up": 1024, "hint": "", "meta": 0.0, "check": 0.0, "finish": True, "stop_delay": 0.2,
            "ignore_stop": False, "crash_after": None, "silent_after": None, "silent_for": 120.0, "error": None,
            "error_after": 0.0, "attempts": []}


class FakeLongEngine:
    name = "bt"

    def __init__(self, cfg: dict):
        self.base = dict(cfg or {})

    # ------------------------------------------------------------ the attempt's config and "resume data"
    def _state_file(self, spec) -> Path:
        return Path(spec.out_dir) / ".fake_long" / f"{spec.id}.json"

    def _load(self, spec) -> dict:
        try:
            return json.loads(self._state_file(spec).read_text("utf-8"))
        except (OSError, ValueError):
            return {}

    def _save(self, spec, **fields) -> None:
        f = self._state_file(spec)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({**self._load(spec), **fields}), "utf-8")

    def run(self, spec, em) -> None:
        saved = self._load(spec)
        attempt = int(saved.get("attempt") or 0) + 1
        self._save(spec, attempt=attempt)
        cfg = {**DEFAULTS, **self.base}
        extra = list(cfg.get("attempts") or [])
        if attempt <= len(extra) and isinstance(extra[attempt - 1], dict):
            cfg.update(extra[attempt - 1])
        bt = spec.options.bt if isinstance(getattr(spec.options, "bt", None), dict) else {}
        chosen = bt.get("files")
        files = int(cfg["files"] or (len(chosen) if isinstance(chosen, list) and chosen else 3))
        total = int(cfg["total"])
        step = int(cfg["step"] or max(1, total // 10))
        done = min(total, int(saved.get("done") or 0))
        ident = magnet_ident(spec.url) or spec.id
        name = str(cfg["name"])
        part = os.path.join(spec.out_dir, ".incomplete", ident[:16])
        em.log(f"FAKE-LONG attempt={attempt} files={chosen} root={spec.out_dir} done={done}")
        got = uploaded = 0
        t0 = time.monotonic()
        every = float(cfg["every"])

        def report(state: str, folder: str = part, down: int = 0) -> None:
            left = (total - done) / down if down else None
            em.transfer(name, folder, state, done, total if state != "metadata" else 0, got, down,
                        int(cfg["up"]) if state == "downloading" else 0, uploaded, int(cfg["peers"]),
                        int(cfg["seeds"]), left, files, str(cfg["hint"]))

        while True:
            el = time.monotonic() - t0
            if cfg["crash_after"] is not None and el >= float(cfg["crash_after"]):
                os._exit(3)
            if cfg["silent_after"] is not None and el >= float(cfg["silent_after"]):
                time.sleep(float(cfg["silent_for"]))
                os._exit(4)
            if cfg["error"] and el >= float(cfg["error_after"]):
                err = dict(cfg["error"])
                raise EngineError(str(err.get("msg") or "fake error"), ErrorKind(err.get("kind") or "transient"))
            if em.control.stopped and not cfg["ignore_stop"]:
                time.sleep(float(cfg["stop_delay"]))          # (saving the resume data)
                self._save(spec, done=done)
                raise StopRequested(em.control.why)
            if el < float(cfg["meta"]):
                report("metadata")
            elif el < float(cfg["meta"]) + float(cfg["check"]):
                report("checking")
            else:
                n = min(step, total - done)
                done, got = done + n, got + n
                uploaded += int(int(cfg["up"]) * every)
                report("downloading", down=int(step / every) if n else 0)
                if done >= total and cfg["finish"]:
                    break
            if cfg["ignore_stop"]:
                time.sleep(every)
            else:
                em.control.wait(every)
        final = os.path.join(spec.out_dir, name)
        report("moving", final)
        Path(final).mkdir(parents=True, exist_ok=True)
        for i in range(files):
            p = Path(final) / f"f{i}.bin"
            p.write_bytes(b"fake" * (i + 1))
            em.file("ok", str(p), "")
        self._save(spec, done=done)
        report("finished", final)
