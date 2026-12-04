"""Offline real-SQLite scale benchmark; retains its isolated files for review.

Run from the repository root with the test Python. Does not load user settings,
create TaskSpecs, start a downloader, or use the network.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cozone.core.bulk_queue import BulkQueue


def memory() -> dict:
    if sys.platform == "win32":
        from ctypes import wintypes
        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                (key, ctypes.c_size_t) for key in ("PeakWorkingSetSize", "WorkingSetSize",
                    "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage",
                    "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage", "PrivateUsage")]
        counters = Counters()
        counters.cb = ctypes.sizeof(counters)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
        if not psapi.GetProcessMemoryInfo(kernel.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            raise ctypes.WinError(ctypes.get_last_error())
        return {"rss_mib": round(counters.WorkingSetSize / 1024**2, 2),
                "peak_rss_mib": round(counters.PeakWorkingSetSize / 1024**2, 2)}
    import resource
    return {"peak_rss_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 2)}


def measured(label, operation):
    started = time.perf_counter()
    result = operation()
    seconds = round(time.perf_counter() - started, 3)
    report = {"wall_seconds": seconds, **memory()}
    if isinstance(result, dict) and "accepted" in result:
        report.update({key: result[key] for key in ("id", "status", "scanned", "accepted", "duplicates", "invalid")})
    print(json.dumps({"phase": label, **report}, ensure_ascii=False), flush=True)
    return result, report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--rows", type=int, default=1_000_000)
    parser.add_argument("--paste-rows", type=int, default=100_000)
    parser.add_argument("--directory", type=Path)
    args = parser.parse_args()
    base = Path(os.environ.get("LOCALAPPDATA", tempfile.gettempdir())) / "Temp" / "og"
    base.mkdir(parents=True, exist_ok=True)
    directory = args.directory or Path(tempfile.mkdtemp(prefix="bulk_bench_", dir=base))
    directory.mkdir(parents=True, exist_ok=True)
    report = {"directory": str(directory.resolve()), "rows": args.rows, "paste_rows": args.paste_rows,
              "baseline": memory(), "phases": {}}
    print(json.dumps(report, ensure_ascii=False), flush=True)
    txt, csv = directory / "million.txt", directory / "million.csv"
    def generate():
        with txt.open("w", encoding="utf-8", newline="") as one, csv.open("w", encoding="utf-8-sig", newline="") as two:
            for i in range(args.rows):
                url = f"https://www.instagram.com/p/Scale{i:07d}/"
                one.write(url + "\n")
                two.write(f'"{i}","{url}"\n')
    _, report["phases"]["generate"] = measured("generate", generate)
    stores = {}
    batches = {}
    for label, source in (("txt", txt), ("csv", csv)):
        stores[label] = BulkQueue(directory / (label + ".sqlite3"))
        last = [0]
        def progress(batch, last=last, label=label):
            if batch["scanned"] >= last[0] + 100_000:
                last[0] = batch["scanned"]
                print(json.dumps({"phase": label, "scanned": batch["scanned"], "accepted": batch["accepted"], **memory()}), flush=True)
        batch, stats = measured(label + "_import", lambda source=source, label=label, progress=progress: stores[label].import_file(
            source, {"_start_paused": True, "out_dir": "isolated-benchmark-only", "options": {"images": True, "videos": True}}, progress=progress))
        assert batch["accepted"] == args.rows and batch["duplicates"] == 0 and batch["status"] == "paused", batch
        assert stores[label].claim(200) == []
        batches[label] = batch["id"]
        stats["database_bytes"] = stores[label].path.stat().st_size
        report["phases"][label + "_import"] = stats
    dup, stats = measured("txt_duplicate", lambda: stores["txt"].import_file(txt))
    assert dup["accepted"] == 0 and dup["duplicates"] == args.rows, dup
    report["phases"]["txt_duplicate"] = stats
    paste = BulkQueue(directory / "paste.sqlite3")
    text = "\n".join(f"https://www.instagram.com/p/Paste{i:07d}/" for i in range(args.paste_rows))
    result, stats = measured("paste_import", lambda text=text: paste.import_text(text, {"_start_paused": True}))
    assert result["accepted"] == args.paste_rows and result["status"] == "paused", result
    report["phases"]["paste_import"] = stats
    del text
    store, batch_id = stores["txt"], batches["txt"]
    def verify():
        assert len(store.page_items(batch_id, limit=100, offset=max(0, args.rows - 100))) == min(100, args.rows)
        store.resume_batch(batch_id)
        claimed = store.claim(200)
        assert len(claimed) == min(200, args.rows)
        for item in claimed[:2]:
            store.save_state(item.id, {"status": "running", "downloaded": 17})
        store.pause_batch(batch_id)
        reopened = BulkQueue(store.path)
        assert reopened.recover_claims() == len(claimed)
        assert reopened.batch_status(batch_id) == "paused"
        assert reopened.count_active() == 0
        assert reopened.get_item_by_task_id(claimed[0].task_id).snapshot["downloaded"] == 17
        return {"first_id": claimed[0].id, "last_id": claimed[-1].id}
    ids, report["phases"]["page_claim_restart"] = measured("page_claim_restart", verify)
    report["recovery_fixture"] = {"db_path": str(store.path), "batch_id": batch_id, **ids,
                                  "status": "paused", "rows": args.rows}
    report["final_memory"] = memory()
    output = directory / "report.json"
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"report_path": str(output), **report["recovery_fixture"]}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
