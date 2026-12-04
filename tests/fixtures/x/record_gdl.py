r"""Record gallery-dl *extractor messages* (NETWORK; run by hand, never by pytest).

    $env:PYTHONPATH = (Get-Location)
    python -X utf8 tests\fixtures\x\record_gdl.py            # x + tiktok
    python -X utf8 tests\fixtures\x\record_gdl.py tiktok     # one platform

For the public X tweet and TikTok post that ``record_fixtures.py`` uses, gallery-dl's extractor
is iterated with a ``DataJob`` (no download) and the resulting ``(Message, url, kwdict)`` list is
written to ``tests/fixtures/<platform>/gdl_messages.json`` - the input that ``test_gdl_media.py``
replays through ``gdl_runner.run_gallery_dl`` with a fake extractor, so the
"gallery-dl resolves, MediaDownloader downloads" path is tested offline.

Scrubbing reuses ``record_fixtures.scrub`` (counters, cursors, CDN signatures, author bios ...);
``datetime`` values are stored as ``{"__datetime__": "<ISO>"}`` and restored by the test.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
FIX = HERE.parent
ROOT = FIX.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(FIX))

from record_fixtures import scrub  # noqa: E402

URLS = {
    "x": "https://x.com/i/status/2116256206922616862",
    "tiktok": "https://www.tiktok.com/@nasa/video/7702504724049743117",
}
OPTS = {
    "x": {"twitter": {"videos": True, "retweets": False, "size": ["orig", "4096x4096", "large", "medium", "small"]}},
    "tiktok": {"tiktok": {"videos": True, "photos": True, "audio": True, "covers": False}},
}


def _jsonable(obj):
    if isinstance(obj, datetime):
        return {"__datetime__": obj.isoformat()}
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    return str(obj)


def record(platform: str, proxy: str | None = None) -> None:
    from gallery_dl import config, job

    config.clear()
    if proxy:
        config.set(("extractor",), "proxy", proxy)
    for cat, opts in OPTS[platform].items():
        for k, v in opts.items():
            config.set(("extractor", cat), k, v)
    j = job.DataJob(URLS[platform], file=None)
    j.run()
    msgs = []
    for msg in j.data:
        if msg[0] == -1:
            raise RuntimeError(f"extractor failed: {msg[1]}")
        kind = {1: "Version", 2: "Directory", 3: "Url", 6: "Queue"}.get(msg[0], str(msg[0]))
        if kind == "Directory":
            msgs.append({"type": kind, "kwdict": _jsonable(msg[1])})
        else:
            msgs.append({"type": kind, "url": msg[1], "kwdict": _jsonable(msg[2])})
    scrubbed = scrub(msgs)
    out = FIX / platform / "gdl_messages.json"
    out.write_text(json.dumps({"_meta": {"source": URLS[platform], "recorded": datetime.now().strftime("%Y-%m-%d"),
                                         "note": "gallery-dl DataJob messages, scrubbed (record_gdl.py)"},
                               "data": scrubbed}, ensure_ascii=False, indent=1), "utf-8")
    urls = [m for m in msgs if m["type"] == "Url"]
    print(f"  wrote {out.relative_to(ROOT)}  ({len(urls)} media urls)")


if __name__ == "__main__":
    want = [a for a in sys.argv[1:] if not a.startswith("--proxy=")] or list(URLS)
    proxy = next((a.split("=", 1)[1] for a in sys.argv[1:] if a.startswith("--proxy=")), None)
    failed = []
    for p in want:
        print(f"== {p}")
        try:
            record(p, proxy)
        except Exception as e:  # noqa: BLE001
            print(f"  FAILED: {type(e).__name__}: {e}")
            failed.append(p)
    print("failed:", failed or "none")
    sys.exit(1 if failed else 0)
