"""Child side of tests/test_v016_pins.py (v0.16 C14): runs one pin on ONE tree and writes what it observed as JSON.

    python -I -X utf8 tests/tools/v016_pin_probe.py <tree> <pin> <input.json> <output.json> <scratch>

``<tree>`` holds the application package to import (the working tree or a ``git archive`` of 6c76890); the same
driver code runs on both trees, so it only calls what both have (and says so when a name is missing).  Before the application package
is imported %APPDATA% / %LOCALAPPDATA% / %USERPROFILE% point into ``<scratch>``; socket connects and name lookups
raise; browser cookies are never read.  Paths below ``<scratch>`` and ``<tree>`` are written as ``<scratch>`` /
``<tree>``.  The pins (tests/test_v016_pins.py says what each compares): registry, routes, gdl_hints, ig_429,
gdl_x_tt, progress, worker, bulk_claim_single, tasks_write / tasks_read, settings_write / settings_read,
waits_write / waits_read, bulk_make / bulk_touch / bulk_read, priority_order, subs_write / subs_read, guard_write /
guard_read.
"""
from __future__ import annotations

import builtins
from importlib import import_module
import io
import json
import os
import random
import re
import shutil
import socket
import sys
import time
from types import SimpleNamespace

TREE, PIN, SRC, DST, SCRATCH = sys.argv[1:6]
sys.path[:0] = [TREE, os.path.dirname(__file__)]

from archive_package import package_at, scoped_import_for  # noqa: E402

__builtins__ = {**vars(builtins), '__import__': scoped_import_for(TREE)}
for _k, _sub in (("APPDATA", "appdata"), ("LOCALAPPDATA", "local"), ("USERPROFILE", "home")):
    os.environ[_k] = os.path.join(SCRATCH, _sub)
    os.makedirs(os.environ[_k], exist_ok=True)
os.environ["OG_VISITOR"] = "0"
os.environ["OG_XHS_BROWSER"] = "0"


def _blocked(*a, **k):
    raise OSError("network blocked in the v0.16 pin probe")


socket.socket.connect = socket.socket.connect_ex = socket.create_connection = _blocked
socket.getaddrinfo = socket.gethostbyname = socket.gethostbyname_ex = _blocked

application = import_module(package_at(TREE))

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(application.__file__)))
assert os.path.normcase(_HERE) == os.path.normcase(os.path.abspath(TREE)), _HERE

T0 = 1_800_000_000.0                    # a fixed wall clock for the pins that need one


def _norm_text(s: str) -> str:
    for base, tag in ((SCRATCH, "<scratch>"), (TREE, "<tree>")):
        for spelled in {base, os.path.abspath(base), base.replace("\\", "/")}:
            s = s.replace(spelled, tag)
    return s


def plain(x):
    """``x`` as JSON: dict keys sorted, enums by value, callables by name, other objects by type, scratch paths."""
    if isinstance(x, dict):
        return {str(getattr(k, "value", k)): plain(v) for k, v in sorted(x.items(), key=lambda kv: str(kv[0]))}
    if isinstance(x, (list, tuple, set, frozenset)):
        items = [plain(v) for v in x]
        return sorted(items, key=json.dumps) if isinstance(x, (set, frozenset)) else items
    if isinstance(x, str):
        return _norm_text(x)
    if x is None or isinstance(x, (bool, int, float)):
        return x
    if isinstance(getattr(x, "value", None), (str, int)):          # (an enum member)
        return x.value
    if callable(x):
        return "<callable " + getattr(x, "__qualname__", type(x).__qualname__) + ">"
    return "<" + type(x).__qualname__ + ">"


def _err(e: BaseException) -> dict:
    return {"error": type(e).__name__, "msg": _norm_text(str(e))[:300]}


def _events(buf: io.StringIO) -> list:
    from cozone.core.events import parse_line

    return [plain(e) for e in (parse_line(line) for line in buf.getvalue().splitlines()) if e]


def _no_loop():
    from cozone.core import scheduler as S

    S.Scheduler._loop = lambda self: None
    return S


# ====================================================================== ① registry
def pin_registry(data: dict) -> dict:
    from dataclasses import asdict, fields

    from cozone.core import models as M
    from cozone.core import probe_urls as PU
    from cozone.core import settings as SET
    from cozone.gui import task_model as TM           # (Qt is imported, no QApplication made)

    return {"PLATFORMS": list(SET.PLATFORMS), "LOGIN_PLATFORMS": list(SET.LOGIN_PLATFORMS),
            "PLATFORM_COLORS": list(TM.PLATFORM_COLORS), "Platform": [p.value for p in M.Platform],
            "types": [type(SET.PLATFORMS).__name__, type(SET.LOGIN_PLATFORMS).__name__,
                      type(M.LONG_PLATFORMS).__name__, type(M.LIBRARY_PLATFORMS).__name__],
            "LONG_PLATFORMS": list(M.LONG_PLATFORMS), "LIBRARY_PLATFORMS": list(M.LIBRARY_PLATFORMS),
            "PLATFORM_LABELS": [[k.value, v] for k, v in M.PLATFORM_LABELS.items()],
            "KIND_LABELS": [[k.value, v] for k, v in M.KIND_LABELS.items()],
            "probe_PLATFORMS": list(PU.PLATFORMS), "PROBE_SINGLE": [list(kv) for kv in PU.PROBE_SINGLE.items()],
            "PROBE_PROFILE": [list(kv) for kv in PU.PROBE_PROFILE.items()],
            "DEFAULT_LIMITS": [list(kv) for kv in SET.DEFAULT_LIMITS.items()],
            "DEFAULT_SLEEP": [list(kv) for kv in SET.DEFAULT_SLEEP.items()],
            "settings_keys": [f.name for f in fields(SET.Settings)],
            "settings_defaults": plain(asdict(SET.Settings()))}


# ====================================================================== ② routes
def pin_routes(data: dict) -> dict:
    from cozone.core import task_state as TS
    from cozone.core.router import classify, extract_urls

    links = {}
    for u in data["links"]:
        try:
            r = classify(u)
            links[u] = {"url": r.url, "platform": r.platform.value, "kind": r.kind.value, "ident": r.ident,
                        "tab": r.tab, "list_id": r.list_id, "section": r.section, "key": r.key(),
                        "legacy_key": r.legacy_key(), "url_key": TS._url_key(u)}
        except Exception as ex:  # noqa: BLE001 - recorded, compared like any other result
            links[u] = _err(ex)
    texts = {}
    for t in data["texts"]:
        try:
            texts[t] = extract_urls(t)
        except Exception as ex:  # noqa: BLE001
            texts[t] = _err(ex)
    return {"links": links, "texts": texts}


# ====================================================================== ③ gallery-dl log hints
def pin_gdl_hints(data: dict) -> dict:
    from cozone.core import errors as E
    from cozone.engines import gdl_runner as GDL

    patterns = {n: v for n, v in sorted(vars(GDL).items())
                if isinstance(v, re.Pattern) and (n.endswith("_HINT") or n.endswith("_HINTS"))}
    out = {}
    for line in data["lines"]:
        row = {n: bool(p.search(line)) for n, p in patterns.items()}
        try:
            row["@classify"] = E.classify_message(line).value
        except Exception as ex:  # noqa: BLE001
            row["@classify"] = _err(ex)
        row["@local"] = E.local_kind(line) if hasattr(E, "local_kind") else None
        out[line] = row
    return {"patterns": sorted(patterns), "lines": out}


# ====================================================================== ④ the Instagram 429 wall
class _WritingDownloader:
    """base.MediaDownloader for the Instagram engine: every new file is written (1 byte) at once, so the next run
    finds it on disk; nothing is fetched."""

    def __init__(self, spec, em, session=None, retries=3):
        from cozone.engines import base

        self.spec, self.em, self.base = spec, em, base

    def add(self, url, path, headers=None, size=None) -> bool:
        from pathlib import Path

        path = Path(path)
        self.em.add_total(1)
        existed = self.base.file_exists(path)
        if not existed:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")
        self.em.file("skip" if existed else "ok", str(path), "已存在" if existed else "")
        return existed

    def submit(self, fn, *a, count=True, **k):
        if count:
            self.em.add_total(1)
        fn(*a, **k)

        class _Done:
            def result(self_inner):
                return None
        return _Done()

    def fetch(self, url, path, headers=None):
        from pathlib import Path

        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(b"x")

    def wait(self):
        pass

    def close(self):
        pass


class _Resp:
    def __init__(self, status=200, text="", url="", body=None):
        self.status_code, self.ok, self.url, self.headers = status, 200 <= status < 300, url, {}
        self.text = json.dumps(body, ensure_ascii=False) if body is not None else text
        self.content = self.text.encode("utf-8")

    def json(self):
        return json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests

            raise requests.HTTPError(f"HTTP {self.status_code}")

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def iter_content(self, n):
        yield self.content


class _Session:
    def __init__(self, handler):
        import requests

        self.headers, self.proxies, self.handler = {}, {}, handler
        self.cookies = requests.cookies.RequestsCookieJar()

    def get(self, url, **kw):
        return self.handler("GET", url, kw)

    def post(self, url, **kw):
        return self.handler("POST", url, kw)

    def mount(self, *a, **k):
        pass

    def close(self):
        pass


def pin_ig_429(data: dict) -> dict:
    """An anonymous profile of ``posts`` posts whose grid answers HTTP 429 from post ``wall`` on, ``runs``
    subscription-style updates (只补新内容 on) ``gap_h`` hours apart, each a fresh task through ``run_worker``."""
    from pathlib import Path

    from cozone.core import worker
    from cozone.core.events import Emitter
    from cozone.core.models import TaskOptions, TaskSpec
    from cozone.engines import base, common, ig_api
    from cozone.engines import instagram_engine as ie

    conn = "xdt_get_owner_to_timeline_media_logged_out"
    clock = {"t": T0}
    posts: list = []
    user, n_posts, wall = data["user"], int(data["posts"]), int(data["wall"])

    def node(k):
        code = f"{user[:2].upper()}{k:04d}"
        return {"code": code, "taken_at": int(T0 - 3600 * k), "media_type": 1,
                "image_versions2": {"candidates": [{"url": f"https://ig.invalid/{code}.jpg", "width": 9,
                                                    "height": 9}]}}

    def handler(method, url, kw):
        if method == "POST" and url.startswith(ig_api.ROOT + "/api/graphql"):
            after = json.loads(kw["data"]["variables"]).get("after")
            posts.append(after)
            start = int(after[1:]) if after else 0
            if start >= wall:
                return _Resp(429, "", url)
            end = min(start + 12, n_posts)
            info = {"has_next_page": end < n_posts}
            if end < n_posts:
                info["end_cursor"] = f"c{end}"
            return _Resp(200, url=url, body={"data": {conn: {"edges": [{"node": node(k)} for k in range(start, end)],
                                                                "page_info": info}}})
        if url.startswith(ig_api.ROOT + "/") and "/api/" not in url:
            uid = str(1000 + sum(map(ord, user)))
            return _Resp(200, '<html><script>"LSD",[],{"token":"lsd"}</script>'
                              f'<script>{{"profile_id":"{uid}","is_private":false}}</script></html>', url)
        return _Resp(404, "", url)

    def fake_sleep(sec):
        clock["t"] += float(sec)

    common.clock = lambda: clock["t"]
    ig_api.time = SimpleNamespace(sleep=fake_sleep, time=lambda: clock["t"], monotonic=time.monotonic)
    ie.make_session = lambda spec, headers=None: _Session(handler)
    ie.MediaDownloader = _WritingDownloader
    worker._find_ffmpeg = lambda spec: None
    base.DRY_RUN = False
    out_dir = os.path.join(SCRATCH, "dl")
    runs = []
    for n in range(int(data["runs"])):
        clock["t"] = T0 + n * float(data["gap_h"]) * 3600
        random.seed(16 + n)
        mark = len(posts)
        buf = io.StringIO()
        spec = TaskSpec(url=f"https://www.instagram.com/{user}/", platform="instagram", kind="profile",
                        out_dir=out_dir, options=TaskOptions(stop_on_existing=10, sleep=0.0, captions=False,
                                                             file_workers=1, chunks=1), id=f"pin016_{n}")
        try:
            worker.run_worker(spec, Emitter(buf))
            raised = None
        except BaseException as ex:  # noqa: BLE001
            raised = _err(ex)
        folder = Path(out_dir) / "instagram" / user
        marker = common.IncompleteMarker(folder).read() if hasattr(common, "IncompleteMarker") else {}
        runs.append({"posts": len(posts) - mark, "afters": posts[mark:], "events": _events(buf), "raised": raised,
                     "marker": plain({k: (round((v - T0) / 3600, 1) if k in ("round_at", "recheck") and v else v)
                                      for k, v in dict(marker or {}).items()}),
                     "files": sorted(p.name for p in folder.glob("*") if p.is_file()) if folder.is_dir() else []})
    return {"runs": runs}


# ====================================================================== ⑤ X / TikTok through run_gallery_dl
def _fake_extractor(messages: list, root: str, prefix: str):
    from gallery_dl import extractor
    from gallery_dl.extractor import common as gcommon
    from gallery_dl.extractor.common import Message

    class FakeExtractor(gcommon.Extractor):
        category = "fake"
        subcategory = "posts"
        directory_fmt = ("{category}",)
        filename_fmt = "{filename}.{extension}"
        archive_fmt = "{filename}"
        pattern = re.escape(prefix) + ".*"

        def items(self):
            for m in messages:
                if m[0] == "dir":
                    yield Message.Directory, "", dict(m[1])
                elif m[0] == "url":
                    yield Message.Url, m[1], dict(m[2])
                elif m[0] == "raise":
                    from gallery_dl import exception

                    raise exception.HttpError(m[1])

    FakeExtractor.root = root
    real = getattr(extractor, "_og_real_find", None) or extractor.find
    extractor._og_real_find = real
    extractor.find = lambda url: FakeExtractor(re.match(FakeExtractor.pattern, url)) if url.startswith(prefix) \
        else real(url)


def _restore_dt(obj):
    from datetime import datetime

    if isinstance(obj, dict):
        if set(obj) == {"__datetime__"}:
            return datetime.fromisoformat(obj["__datetime__"])
        return {k: _restore_dt(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_restore_dt(v) for v in obj]
    return obj


def _gdl_once(case: dict, dl) -> tuple[dict, list]:
    from cozone.core.events import Emitter
    from cozone.core.models import TaskOptions, TaskSpec
    from cozone.engines import gdl_runner as GDL
    from cozone.engines import tiktok_engine as TTE
    from cozone.engines import x_engine as XE

    o = dict(sleep=0, timeout=5, captions=bool(case.get("captions")), file_workers=1, chunks=1, dry_run=True)
    o.update(case.get("options", {}))
    spec = TaskSpec(url=case["url"], platform=case["platform"], kind=case["kind"], out_dir=str(dl),
                    options=TaskOptions(**o), id="pin016")
    buf = io.StringIO()
    em = Emitter(buf)
    x = case["platform"] == "x"
    kwargs = dict(directory=[case["platform"], "{author[name]}" if x else "{user|author[uniqueId]|id}"],
                  filename=XE.GDL_FILENAME if x else TTE.FILENAME, caption=XE.GDL_CAPTION if x else TTE.CAPTION)
    if case["kind"] != "single":
        kwargs.update(post_key_fields=("tweet_id", "id"), incremental_folder=str(dl / case["platform"] / "NASA"))
    try:
        status = GDL.run_gallery_dl(spec, em, case["url"], **kwargs)
        raised = None
    except BaseException as ex:  # noqa: BLE001
        status, raised = None, _err(ex)
    from cozone.core.events import parse_line

    raw = [e for e in (parse_line(line) for line in buf.getvalue().splitlines()) if e]
    return {"status": status, "raised": raised, "events": [plain(e) for e in raw],
            "counts": [em.ok, em.skip, em.fail]}, raw


def pin_gdl_x_tt(data: dict) -> dict:
    """Each case runs twice in dry-run: the first run plans its files; then every planned file but the first
    ``prewrite`` ones is created (they exist now), and the second run sees them (skips, the streak)."""
    from pathlib import Path

    from cozone.engines import base

    base.DRY_RUN = False
    out = {}
    for case in data["cases"]:
        _fake_extractor([tuple(_restore_dt(m)) for m in case["messages"]], case["root"], case["prefix"])
        dl = Path(SCRATCH) / "gx" / case["name"]
        first, raw = _gdl_once(case, dl)
        res = {"first": first}
        if "prewrite" in case:
            planned = [e["path"] for e in raw if e.get("t") == "file" and e.get("dry_run") and e.get("path")]
            for p in planned[int(case["prewrite"]):]:
                Path(p).parent.mkdir(parents=True, exist_ok=True)
                Path(p).write_bytes(b"x")
            res["second"] = _gdl_once(case, dl)[0]
        out[case["name"]] = res
    return out


# ====================================================================== ⑥ progress
def pin_progress(data: dict) -> dict:
    S = _no_loop()
    from cozone.core.models import TaskSpec
    from cozone.core.task_state import TaskState

    s = S.Scheduler(lambda: (0, {}), lambda st: None)
    out = {}
    for case in data["cases"]:
        st = TaskState(TaskSpec(url=case["url"], platform=case["platform"], kind=case["kind"], out_dir="."),
                       status=S.RUNNING)
        rows = []
        for ev in case["events"]:
            t = ev.get("t")
            if t == "total":
                st.total = max(st.total, int(ev.get("n", 0)))
            elif t == "file":
                path = ev.get("path") or ""
                status = ev.get("status")
                if status == "ok":
                    st.ok += 1
                elif status == "skip":
                    st.skip += 1
                else:
                    st.fail += 1
                st._file_bytes.pop(os.path.basename(path), None)
                st.end_streams(os.path.basename(path))
                st.total = max(st.total, st.finished)
            elif t == "bytes":
                st.cur_name, st.cur_done, st.cur_total = ev.get("name", ""), ev.get("done", 0), ev.get("total")
                s._track_bytes(st, ev)
            elif t == "transfer":
                s._track_transfer(st, ev)
            elif t == "status":
                st.status = ev["status"]
            rows.append([round(st.progress(), 6), round(st.display_progress(), 6)])
        out[case["name"]] = rows
    s.shutdown()
    return out


# ====================================================================== ⑦ worker
def pin_worker(data: dict) -> dict:
    import cozone.engines as engines
    from cozone.core import router, worker
    from cozone.core.events import Emitter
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
                                   out_dir=os.path.join(SCRATCH, "dl"), id="pin016"), Emitter(buf))
        out[u] = {"events": _events(buf), "engine": list(seen)}
    return out


# ====================================================================== ⑧ bulk claim order (one platform)
def pin_bulk_claim_single(data: dict) -> dict:
    from cozone.core.bulk_queue import BulkQueue

    q = BulkQueue(os.path.join(SCRATCH, "bulk.sqlite3"))
    batches = [q.import_text(text, {"platforms": {}}, name=f"b{i}") for i, text in enumerate(data["texts"])]
    steps = []
    claimed_all = []
    for step in data["steps"]:
        items = q.claim(step["n"], exclude_keys=step.get("exclude", ()))
        claimed_all += items
        steps.append([[i.url, i.platform, i.kind, i.key, batches.index(next(b for b in batches
                                                                              if b["id"] == i.batch_id))]
                      for i in items])
        for k in step.get("settle", ()):
            if k < len(claimed_all):
                q.settle(claimed_all[k].id, "done")
        for k in step.get("release", ()):
            if k < len(claimed_all):
                q.release(claimed_all[k].id)
    return {"batches": [{k: b[k] for k in ("status", "accepted", "duplicates", "invalid", "pending")}
                        for b in batches], "steps": steps, "counts": q.counts()}


# ====================================================================== ⑨ tasks.json both ways
def _task_cases(data: dict) -> list:
    from cozone.core.models import TaskOptions, TaskSpec
    from cozone.core.task_state import TaskState

    out = []
    for c in data["cases"]:
        opts = TaskOptions(**c.get("options", {}))
        st = TaskState(TaskSpec(url=c["url"], platform=c["platform"], kind=c["kind"], out_dir="D:\\dl",
                                options=opts, id=c["id"]))
        for k, v in c.get("fields", {}).items():
            setattr(st, k, v)
        if "error_reason" in c and hasattr(st, "error_reason"):
            st.error_reason = c["error_reason"]
        out.append(st)
    return out


def pin_tasks_write(data: dict) -> dict:
    return {"file": json.dumps([st.to_dict() for st in _task_cases(data)], ensure_ascii=False)}


def pin_tasks_read(data: dict) -> dict:
    from cozone.core.task_state import TaskState

    out = {}
    for name, text in data["files"].items():
        rows = []
        for d in json.loads(text):
            st = TaskState.from_dict(d)
            dd = st.to_dict()
            dd["@not_before_set"] = bool(dd.pop("not_before", 0))
            rows.append(dd)
        out[name] = rows
    return out


# ====================================================================== ⑩ settings.json both ways
def pin_settings_write(data: dict) -> dict:
    from cozone.core import settings as SET

    s = SET.Settings()
    for k, v in [*data["old"].items(), *data.get("new", {}).items()]:
        if not hasattr(s, k):
            continue                                    # (a key this tree does not have)
        if isinstance(v, dict) and isinstance(getattr(s, k), dict):
            getattr(s, k).update(v)                     # (a table keeps its other entries)
        else:
            setattr(s, k, v)
    s.save()
    return {"file": (SET.app_dir() / "settings.json").read_text("utf-8")}


def pin_settings_read(data: dict) -> dict:
    from cozone.core import settings as SET

    out = {}
    for name, text in data["files"].items():
        (SET.app_dir() / "settings.json").write_text(text, "utf-8")
        s = SET.Settings.load()
        errors = list(s.load_errors)
        s.save()
        out[name] = {"saved": json.loads((SET.app_dir() / "settings.json").read_text("utf-8")), "errors": errors}
    return out


# ====================================================================== ⑪ scheduler_state.json both ways
def pin_waits_write(data: dict) -> dict:
    S = _no_loop()
    s = S.Scheduler(lambda: (0, {}), lambda st: None)
    s.clock = lambda: T0
    for p, dt in data["cooldowns"].items():
        s.cooldown_until[p] = T0 + dt
    for p, (level, dt) in data["throttle"].items():
        s.throttle[p] = level
        s._throttle_raised[p] = T0 + dt
    s.paused = bool(data.get("paused"))
    text = json.dumps(s.export_waits(), ensure_ascii=False)
    s.shutdown()
    return {"file": text}


def pin_waits_read(data: dict) -> dict:
    S = _no_loop()
    out = {}
    for name, text in data["files"].items():
        s = S.Scheduler(lambda: (0, {}), lambda st: None)
        s.clock = lambda: T0 + float(data["later"])
        s.import_waits(json.loads(text))
        out[name] = {"cooldown_until": {p: round(t - T0, 3) for p, t in sorted(s.cooldown_until.items())},
                     "throttle": dict(sorted(s.throttle.items())),
                     "throttle_raised": {p: round(t - T0, 3) for p, t in sorted(s._throttle_raised.items())}}
        s.shutdown()
    return out


# ====================================================================== ⑫ bulk_queue.sqlite3 both ways
def _bulk_view(q) -> dict:
    batches = q.list_batches(100)
    keep = ("name", "status", "accepted", "duplicates", "invalid", "pending", "claimed", "done", "failed", "canceled",
            "platforms", "error")
    return {"counts": q.counts(), "batches": sorted([{k: plain(b[k]) for k in keep} for b in batches],
                                                    key=lambda b: b["name"])}


def pin_bulk_make(data: dict) -> dict:
    from cozone.core.bulk_queue import BulkQueue

    path = os.path.join(SCRATCH, "made.sqlite3")
    q = BulkQueue(path)
    ids = {}
    for b in data["batches"]:
        r = q.import_text(b["text"], dict(b.get("template", {"platforms": {}})), name=b["name"])
        ids[b["name"]] = r["id"]
        if b.get("claim"):
            items = q.claim(b["claim"])
            for k, item in enumerate(items):
                if k < b.get("settle_done", 0):
                    q.settle(item.id, "done")
                elif k < b.get("settle_done", 0) + b.get("settle_failed", 0):
                    q.settle(item.id, "failed", "失败")
        if b.get("then") == "pause":
            q.pause_batch(r["id"])
        elif b.get("then") == "cancel":
            q.cancel_batch(r["id"])
    return {"path": path, "view": _bulk_view(q)}


def pin_bulk_touch(data: dict) -> dict:
    from cozone.core.bulk_queue import BulkQueue

    path = os.path.join(SCRATCH, "touched.sqlite3")
    shutil.copyfile(data["path"], path)
    q = BulkQueue(path)
    made = q.ensure_v016_schema() if hasattr(q, "ensure_v016_schema") else None
    return {"path": path, "made": plain(made), "view": _bulk_view(q)}


def pin_bulk_read(data: dict) -> dict:
    from cozone.core.bulk_queue import BulkQueue

    out = {}
    for name, src in data["paths"].items():
        path = os.path.join(SCRATCH, f"read_{name}.sqlite3")
        shutil.copyfile(src, path)
        q = BulkQueue(path)
        view = _bulk_view(q)
        first = [[i.url, i.status] for i in q.claim(5)]
        paused = [b["id"] for b in q.list_batches(100) if b["status"] == "paused"]
        resumed = [len(q.resume_batch(b)) for b in paused]
        after = [[i.url, i.status] for i in q.claim(50)]
        out[name] = {"view": view, "first": first, "resumed": resumed, "after": after, "end": q.counts()}
    return out


# ====================================================================== ⑬ priority order
def pin_priority_order(data: dict) -> dict:
    S = _no_loop()
    from cozone.core.models import TaskSpec

    s = S.Scheduler(lambda: (0, {}), lambda st: None)
    out = []
    for op in data["ops"]:
        if op[0] == "add":
            s.add(TaskSpec(url=op[1], platform="x", kind="single", out_dir=".", id=op[2]), priority=op[3])
        elif op[0] == "front":
            s.move_to_front(op[1])
        elif op[0] == "back":
            s.move_to_back(op[1])
        elif op[0] == "pause":
            s.pause(op[1])
        elif op[0] == "resume":
            s.resume(op[1])
        out.append([t.id for t in s.queue_order()])
    s.shutdown()
    return {"orders": out}


# ====================================================================== ⑭ subscriptions.json both ways
def pin_subs_write(data: dict) -> dict:
    from cozone.core.subscriptions import SubscriptionStore

    store = SubscriptionStore.load()
    for step in data["steps"]:
        if step[0] == "add":
            store.add(step[1], step[2] if len(step) > 2 else "")
        elif step[0] == "run":
            _url, new, ok, kind, err, partial = step[1:]
            store.record_run(_url, new, when=T0, ok=ok, error_kind=kind, error=err, partial=partial)
        elif step[0] == "pause":
            store.set_paused([store.find(step[1]).key], True)
        elif step[0] == "interval":
            store.set_interval([store.find(step[1]).key], step[2])
        elif step[0] == "remove_undo":                  # v0.16: .bak first, then 撤销 (6c76890 has neither)
            if hasattr(store, "undo_remove"):
                store.remove([store.find(step[1]).key])
                assert store.backup_path.exists() and store.find(step[1]) is None
                assert store.undo_remove() == 1
        elif step[0] == "remove":
            store.remove([store.find(step[1]).key])
    store.save()
    return {"file": store.path.read_text("utf-8")}


def pin_subs_read(data: dict) -> dict:
    from dataclasses import asdict

    from cozone.core.subscriptions import SubscriptionStore, subscriptions_file

    out = {}
    for name, text in data["files"].items():
        subscriptions_file().write_text(text, "utf-8")
        store = SubscriptionStore.load()
        rows = []
        for s in store.items:
            d = asdict(s)
            d["added"] = bool(d.get("added"))            # (when the writer added it: not the same on both sides)
            rows.append(d)
        store.save()
        saved = json.loads(store.path.read_text("utf-8"))
        for d in saved:
            d["added"] = bool(d.get("added"))
        out[name] = {"subs": plain(rows), "saved": saved}
    return out


# ====================================================================== ⑮ login_guard.json both ways
def pin_guard_write(data: dict) -> dict:
    from cozone.core import login_guard as G

    for p, reason, url in data["holds"]:
        G.hold(p, reason, url, now=T0)
    return {"file": G.guard_file().read_text("utf-8")}


def pin_guard_read(data: dict) -> dict:
    from cozone.core import login_guard as G

    out = {}
    for name, text in data["files"].items():
        G.guard_file().write_text(text, "utf-8")
        before = {p: G.held(p) for p in data["platforms"]}
        released = {p: G.release(p) for p in data["release"]}
        after = {p: G.held(p) for p in data["platforms"]}
        out[name] = {"before": plain(before), "released": released, "after": plain(after), "all": plain(G.all_held())}
    return out


PINS = {"registry": pin_registry, "routes": pin_routes, "gdl_hints": pin_gdl_hints, "ig_429": pin_ig_429,
        "gdl_x_tt": pin_gdl_x_tt, "progress": pin_progress, "worker": pin_worker,
        "bulk_claim_single": pin_bulk_claim_single, "tasks_write": pin_tasks_write, "tasks_read": pin_tasks_read,
        "settings_write": pin_settings_write, "settings_read": pin_settings_read, "waits_write": pin_waits_write,
        "waits_read": pin_waits_read, "bulk_make": pin_bulk_make, "bulk_touch": pin_bulk_touch,
        "bulk_read": pin_bulk_read, "priority_order": pin_priority_order, "subs_write": pin_subs_write,
        "subs_read": pin_subs_read, "guard_write": pin_guard_write, "guard_read": pin_guard_read}


def main() -> int:
    import logging

    logging.disable(logging.CRITICAL)            # (the scheduler / settings loggers would only add noise)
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
    os._exit(code)                   # (no interpreter teardown: threads of the scheduler / gallery-dl may linger)
