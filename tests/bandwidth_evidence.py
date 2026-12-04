"""Owned .25 evidence, independent of production and raw pytest receipts."""

import hashlib
import json
import os
from pathlib import Path


def emit(name, value):
    configured = os.environ.get("OG_V025_EVIDENCE_DIR") or os.environ.get("OG_V020_E2E_EVIDENCE_DIR")
    if not configured:
        return
    root = Path(configured) / "bandwidth" / str(os.getpid())
    root.mkdir(parents=True, exist_ok=True)
    (root / (name + ".json")).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def process_started(proc, name):
    handle = getattr(proc, "_handle", None)
    emit(
        name + "-start",
        dict(
            pid=proc.pid,
            original_handle=int(handle) if handle is not None else None,
            handle_closed=bool(getattr(handle, "closed", False)),
            args=proc.args,
        ),
    )


def process_finished(proc, name):
    handle = getattr(proc, "_handle", None)
    original = int(handle) if handle is not None else None
    killed = proc.poll() is None
    if killed:
        proc.kill()
    code = proc.wait(timeout=5)
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        if pipe is not None:
            pipe.close()
    if handle is not None:
        handle.Close()
    closed = handle is None or handle.closed
    emit(
        name + "-finish",
        dict(
            pid=proc.pid,
            original_handle=original,
            exit_code=code,
            cleanup_killed=killed,
            reaped=True,
            original_handle_closed=closed,
        ),
    )
    assert closed


def payloads(name, paths, **extra):
    emit(
        name,
        dict(
            files=[
                dict(path=str(path), bytes=path.stat().st_size, sha256=hashlib.sha256(path.read_bytes()).hexdigest())
                for path in paths
            ],
            **extra,
        ),
    )
