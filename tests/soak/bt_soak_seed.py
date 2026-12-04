"""Fast soak, BT batch (v0.14): the seeders and the tracker behind ``fast_soak.py --bt N``.  Everything on 127.0.0.1.

Started by fast_soak.py from the tree under test (cwd = its ``src``, so ``tests/bt_local.py`` and the production
session factory ``cozone.engines.bt_session`` are that tree's), with ``OG_BT_LOOPBACK=1``: no DHT / LSD / UPnP /
NAT-PMP, nothing but 127.0.0.1.  It runs an HTTP tracker on 127.0.0.1 and answers the GUI hook (fast_soak_site.py):
for every ``<dir>\\req_<batch>.json`` it makes ``--count`` new single-file torrents of ``--mb`` MiB pseudo-random data
(below ``<dir>\\seed\\<batch>``), seeds each from a loopback session of its own, announced to the tracker, and writes
their magnets (with the tracker) to ``<dir>\\magnets_<batch>.json``.  Seeds older than ``KEEP`` batches are closed and
their data removed (only below ``<dir>``).  It ends when ``<dir>\\stop`` exists or the process ``--parent`` is gone;
``<dir>\\seed.log`` says what it did.

    python -X utf8 tests\\soak\\bt_soak_seed.py --dir <work>\\bt --count 2 --mb 16 [--parent <pid>]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

KEEP = 3                          # batches whose seeds stay up (a slow download of an earlier batch still finishes)
POLL = 0.2


def write_json(path: Path, obj) -> None:
    """Atomic: the GUI hook never reads half a file."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def alive(pid: int) -> bool:
    if pid <= 0:
        return True
    import ctypes

    k32 = ctypes.WinDLL("kernel32")
    k32.OpenProcess.restype = ctypes.c_void_p
    h = k32.OpenProcess(0x1000, False, pid)                     # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    code = ctypes.c_ulong()
    k32.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code))
    k32.CloseHandle(ctypes.c_void_p(h))
    return code.value == 259                                    # STILL_ACTIVE


def requests(root: Path) -> list[int]:
    out = []
    for p in root.glob("req_*.json"):
        try:
            out.append(int(p.stem.split("_", 1)[1]))
        except ValueError:
            continue
    return sorted(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dir", required=True, help="work folder (requests, magnets, seed data, seed.log)")
    ap.add_argument("--count", type=int, default=2, help="torrents per batch")
    ap.add_argument("--mb", type=int, default=16, help="MiB per torrent")
    ap.add_argument("--parent", type=int, default=0, help="stop when this process is gone")
    a = ap.parse_args(argv)
    os.environ["OG_BT_LOOPBACK"] = "1"                          # (before the first session: 127.0.0.1 only)
    root = Path(a.dir)
    root.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, os.getcwd())                             # the tree under test (fast_soak starts us in it)
    from tests import bt_local as BL

    log = open(root / "seed.log", "a", encoding="utf-8")

    def note(msg: str) -> None:
        log.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
        log.flush()

    tracker = BL.MiniTracker()
    write_json(root / "tracker.json", {"url": tracker.url, "pid": os.getpid()})
    note(f"tracker {tracker.url}, {a.count} x {a.mb} MiB per batch")
    seeds: dict[int, list] = {}
    served: set[int] = set()
    try:
        while not (root / "stop").exists() and alive(a.parent):
            for batch in requests(root):
                if batch in served:
                    continue
                served.add(batch)
                folder = root / "seed" / f"{batch:04d}"
                magnets, names = [], []
                seeds[batch] = []
                for i in range(max(1, a.count)):
                    name = f"soak-bt-{batch:04d}-{i}.bin"
                    BL.payload(folder, {name: a.mb * BL.MB}, seed=batch * 1000 + i)
                    data = BL.make_torrent(folder, name, trackers=[tracker.url])
                    seeds[batch].append(BL.Seeder(data, folder))
                    magnets.append(BL.magnet_of(data, trackers=[tracker.url]))
                    names.append(name)
                write_json(root / f"magnets_{batch}.json", {"batch": batch, "magnets": magnets, "names": names,
                                                             "mb": a.mb})
                note(f"batch {batch}: {len(magnets)} torrents seeding")
                for old in [b for b in seeds if b <= batch - KEEP]:
                    for s in seeds.pop(old):
                        s.close()
                    shutil.rmtree(root / "seed" / f"{old:04d}", ignore_errors=True)
                    note(f"batch {old}: seeds closed, data removed")
            for group in seeds.values():
                for s in group:
                    s.pump()
            time.sleep(POLL)
    except Exception as e:  # noqa: BLE001 - say why in the log, the soak reports the missing magnets
        note(f"error {type(e).__name__}: {e}")
        raise
    finally:
        for group in seeds.values():
            for s in group:
                s.close()
        tracker.close()
        note("stopped")
        log.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
