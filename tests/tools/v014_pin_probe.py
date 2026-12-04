"""Child side of tests/test_v014_pins.py (v0.14 C0): runs one pin on ONE tree and writes what it observed as JSON.

    python -I -X utf8 tests/tools/v014_pin_probe.py <tree> <pin> <input.json> <output.json> <scratch>

``<tree>`` holds the application package to import (the working tree or a ``git archive`` of 64574b0); the same
driver code runs on both trees, so it only calls what both have.  Network: socket connects and name lookups raise,
browser cookies are never read.  Pins: ``routes`` (router / keys / subscribe_problem / tab refusals / extract_urls),
``ytdl`` (the params B站 tasks hand to yt_dlp.YoutubeDL), ``ids`` (work-id and platform-folder rules on a file-name
corpus), ``worker`` (the events of run_worker with a stub engine).  Paths below ``<scratch>`` and ``<tree>`` are
written as ``<scratch>`` / ``<tree>``.
"""
from __future__ import annotations

import builtins
from importlib import import_module
import io
import json
import os
import socket
import sys

TREE, PIN, SRC, DST, SCRATCH = sys.argv[1:6]
sys.path[:0] = [TREE, os.path.dirname(__file__)]

from archive_package import package_at, scoped_import_for  # noqa: E402

__builtins__ = {**vars(builtins), '__import__': scoped_import_for(TREE)}


def _blocked(*a, **k):
    raise OSError("network blocked in the v0.14 pin probe")


socket.socket.connect = socket.socket.connect_ex = socket.create_connection = _blocked
socket.getaddrinfo = socket.gethostbyname = socket.gethostbyname_ex = _blocked

application = import_module(package_at(TREE))

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(application.__file__)))
assert os.path.normcase(_HERE) == os.path.normcase(os.path.abspath(TREE)), _HERE


def _norm_text(s: str) -> str:
    for base, tag in ((SCRATCH, "<scratch>"), (TREE, "<tree>")):
        for spelled in {base, os.path.abspath(base), base.replace("\\", "/")}:
            s = s.replace(spelled, tag)
    return s


def plain(x):
    """``x`` as JSON: dict keys sorted, callables by their qualified name, other objects by their type, paths
    below the scratch folder / the tree with a placeholder."""
    if isinstance(x, dict):
        return {str(k): plain(v) for k, v in sorted(x.items(), key=lambda kv: str(kv[0]))}
    if isinstance(x, (list, tuple, set, frozenset)):
        items = [plain(v) for v in x]
        return sorted(items, key=json.dumps) if isinstance(x, (set, frozenset)) else items
    if isinstance(x, str):
        return _norm_text(x)
    if x is None or isinstance(x, (bool, int, float)):
        return x
    if callable(x):
        return "<callable " + getattr(x, "__qualname__", type(x).__qualname__) + ">"
    return "<" + type(x).__qualname__ + ">"


def _err(e: BaseException) -> dict:
    return {"error": type(e).__name__}


# ====================================================================== routes
def pin_routes(data: dict) -> dict:
    from cozone.core import subscriptions as S
    from cozone.core import task_state as TS
    from cozone.core.router import classify, extract_urls
    from cozone.core.worker import tab_error

    links = {}
    for u in data["links"]:
        try:
            r = classify(u)
            e = tab_error(r)
            links[u] = {"url": r.url, "platform": r.platform.value, "kind": r.kind.value, "ident": r.ident,
                        "tab": r.tab, "list_id": r.list_id, "section": r.section, "key": r.key(),
                        "legacy_key": r.legacy_key(), "sub_key": S.sub_key(u), "sub_legacy_key": S.legacy_key(u),
                        "url_key": TS._url_key(u), "subscribe_problem": S.subscribe_problem(u),
                        "refused": None if e is None else str(e)}
        except Exception as ex:  # noqa: BLE001 - recorded, compared like any other result
            links[u] = _err(ex)
    texts = {}
    for t in data["texts"]:
        try:
            texts[t] = extract_urls(t)
        except Exception as ex:  # noqa: BLE001
            texts[t] = _err(ex)
    return {"links": links, "texts": texts}


# ====================================================================== ytdl (B站 YtdlRunner params)
class _FakeYDL:
    made: list = []

    def __init__(self, params=None, auto_init=True):
        import http.cookiejar

        self.params = dict(params or {})
        self.pps: list = []
        self.cookiejar = http.cookiejar.CookieJar()
        _FakeYDL.made.append(self)

    def add_post_processor(self, pp, when="post_process"):
        self.pps.append([type(pp).__name__, when])

    def close(self):
        pass


def _spec(d: dict):
    from cozone.core.models import TaskOptions, TaskSpec

    o = TaskOptions(**d.get("options", {}))
    cookies = d.get("cookies")
    if cookies and cookies.get("file"):
        path = os.path.join(SCRATCH, cookies["file"])
        with open(path, "w", encoding="utf-8") as f:
            f.write("# Netscape HTTP Cookie File\n.bilibili.com\tTRUE\t/\tFALSE\t0\tSESSDATA\tx\n")
        cookies = {"file": path}
    return TaskSpec(url=d["url"], platform="bilibili", kind=d["kind"], out_dir=os.path.join(SCRATCH, "dl"),
                    cookies=cookies, proxy=d.get("proxy"), options=o, ffmpeg=d.get("ffmpeg"), id="pin014")


def pin_ytdl(data: dict) -> list:
    import yt_dlp
    import yt_dlp.cookies

    def no_browser(*a, **k):
        raise RuntimeError("the pin probe never reads browser cookies")

    yt_dlp.cookies.extract_cookies_from_browser = no_browser
    yt_dlp.YoutubeDL = _FakeYDL
    from pathlib import Path

    from cozone.core.events import Emitter
    from cozone.engines import bilibili_engine as BLE
    from cozone.engines.ytdl_runner import YtdlRunner

    out = []
    for case in data["cases"]:
        _FakeYDL.made.clear()
        spec = _spec(case["spec"])
        em = Emitter(io.StringIO())
        folder = Path(SCRATCH) / "dl" / "bilibili" / "UP"
        try:
            if case["via"] == "engine":
                eng = BLE.BilibiliEngine()
                eng.spec, eng.em, eng._dl = spec, em, None
                eng.api = BLE.BiliApi(spec, em)
                eng._runner(folder, **case.get("args", {}))
            else:
                YtdlRunner(spec, em, str(folder / BLE.OUTNAME), **case.get("args", {}))
            out.append({"case": case["name"], "made": [{"params": plain(y.params), "pps": y.pps}
                                                       for y in _FakeYDL.made]})
        except Exception as ex:  # noqa: BLE001
            out.append({"case": case["name"], **_err(ex), "msg": _norm_text(str(ex))[:300]})
    return out


# ====================================================================== ids (work ids, platform folders)
def pin_ids(data: dict) -> dict:
    from cozone.core import library, relocate, userdata
    from cozone.engines import base, common
    from cozone.gui.library_dialog import _DeletedDialog

    root = os.path.join(SCRATCH, data["root"])
    out: dict = {"stem": {}, "meta": {}, "deleted": {}, "token": {}, "platform_of": {}, "row": {}, "dirs": {}}
    for name in data["names"]:
        stem = os.path.splitext(name)[0]
        out["stem"][name] = list(library.parse_stem(stem))
        out["deleted"][name] = base.deleted_work_key(name)
    for tok in data["tokens"]:
        out["token"][tok] = common._post_token(tok)
    for rel in data["paths"]:
        out["meta"][rel] = plain(library.derive_meta(os.path.join(root, rel), root))
    for rel in data["folders"]:
        folder = os.path.join(root, rel)
        out["platform_of"][rel] = relocate.platform_of(folder)
    for rel, names in data["rows"]:
        folder = os.path.join(root, rel)
        rec = {"folder": folder, "names": names, "key": base.deleted_work_key(names[0]) or names[0].casefold(),
               "time": "t"}
        out["row"][rel + "|" + names[0]] = _DeletedDialog._row_text(rec)
    for name in data["dir_names"]:
        out["dirs"][name] = name.lower() in userdata.PLATFORM_DIRS
    # 一键恢复's earlier download folders (the snapshot's platform folders), with the folders on disk
    for rel in data["earlier_dirs"]:
        os.makedirs(os.path.join(SCRATCH, rel), exist_ok=True)
    posts = [{"f": os.path.join(SCRATCH, f) if absolute else f, "p": p} for f, p, absolute in data["earlier_posts"]]
    snap = {"root": os.path.join(SCRATCH, data["earlier_root"]), "posts": posts}
    out["earlier"] = plain(sorted(userdata.earlier_roots(snap, os.path.join(SCRATCH, data["earlier_root"]))))
    return out


# ====================================================================== worker
def pin_worker(data: dict) -> dict:
    import cozone.engines as engines
    from cozone.core import router, worker
    from cozone.core.events import Emitter, parse_line
    from cozone.core.models import TaskSpec

    seen: list = []

    class Engine:
        def run(self, spec, em):
            seen.append([spec.url, spec.platform, spec.kind])
            em.log("stub engine ran")

    engines.get_engine = lambda platform: Engine()
    worker._find_ffmpeg = lambda spec: None

    def no_short(url, proxy=None, timeout=15):
        raise OSError("no short links in the pin probe")

    worker.resolve_short = router.resolve_short = no_short
    out = {}
    for u in data["links"]:
        seen.clear()
        buf = io.StringIO()
        r = router.classify(u)
        worker.run_worker(TaskSpec(url=u, platform=r.platform.value, kind=r.kind.value,
                                   out_dir=os.path.join(SCRATCH, "dl"), id="pin014"), Emitter(buf))
        evs = [parse_line(line) for line in buf.getvalue().splitlines()]
        out[u] = {"events": plain([e for e in evs if e]), "engine": list(seen)}
    return out


PINS = {"routes": pin_routes, "ytdl": pin_ytdl, "ids": pin_ids, "worker": pin_worker}


def main() -> int:
    with open(SRC, encoding="utf-8") as f:
        data = json.load(f)
    result = PINS[PIN](data)
    with open(DST, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, sort_keys=True)
    print(f"@@PIN {PIN} done")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    code = main()
    os._exit(code)                   # (Qt was imported by the ids pin: no interpreter teardown)
