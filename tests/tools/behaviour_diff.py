"""Behaviour-diff gate (v0.13): what the user can observe of the same random cases, an older tree vs the working tree.

v0.18 round: the release reference is v0.17.0, ``--ref a1f8978`` (``RELEASE_REF``). The older v0.16 pins keep their
fixed v0.15.0 reference ``6c76890`` (``V015_REF``); v0.14 pins keep ``64574b0`` = v0.13.0 (``V013_REF``). The v0.13
round compared with 69745f2 = v0.12.0. A group's allowed categories live in its own file
tests/tools/diff_categories/<group>.py, loaded on import (``load_group_categories``), so no two groups edit this file.

Why: in v0.12 four fix rounds regressed each other - each round fixed one thing and broke another.  The models'
invariants caught 5 of 10 planted single-operator mutants of the scheduler's disk gates; a case-by-case comparison
of two trees caught all 10.  So a change is checked against the last release: every difference it did not declare
fails.

Trees.  ``--ref REF`` (or env ``OG_DIFF_REF``): ``git archive`` of that commit's product package, extracted once into
``%LOCALAPPDATA%\\Temp\\og\\diff_trees\\<sha>`` (never a checkout); ``--old-tree`` / ``--new-tree``: any folder that
holds the product package.  The new tree defaults to the working tree; without a ref the working tree is compared
with itself (the determinism check).  Every driver runs in child interpreters whose ``sys.path`` starts with one tree;
the driver and the model code always come from the WORKING tree's tests/, so both trees are driven identically.

Drivers and what they compare (``PYTHONHASHSEED=0``, fixed seeds, fake clocks: a tree run twice gives 0 differences):

* ``disk``   tests/test_disk_model.py, the scheduler's disk / drive / network gates; profiles mix / many / fill /
             mix2 (``OG_MODEL_PROFILE``).  After every action and after the drain: every on_local / on_local_text /
             on_local_over call in order (``calls``), the notice bar (``gui``), and each task's id / status / gate /
             message / error kind / retries / interrupted (the next attempt ignores 「只补新内容」) (``tasks``); at the
             end the model's violation, if any.  Internal containers (``_disk_holds`` ...) are never read.
* ``marker`` tests/test_marker_model.py, the listing completeness markers (ig / dy / tt).  Per run: every log line
             (level + text: the full-scan note says whether and why it scanned everything) and every file event
             (status + path) (``events``), the posts it looked at (``looked``), ok / skip / fail, forced / killed /
             the engine error; after every step the marker as the next run sees it (``marker``: kind, reason, depth,
             listed, stuck, the next full scan ``recheck`` ..., and whether it forces a run with / without login) and
             the files in the author folder; at the end the model's violation.
* ``finish`` a deterministic outcome probe of ``Scheduler._run`` / ``_finish`` (no worker process, no network, a
             fake clock, only what exists at 69745f2): every combination of error kind (none and every ErrorKind) x
             text (connection class: Connection aborted / Read timed out / WinError 10054; other: HTTP 500 / 解析失败) x
             browser crash x retries used (0, max - 1, max) x auto_updated x ended on its own / by the watchdog x a
             rate_limited event during the attempt (none / plain / ``"cut": true``) x files saved (none / one / one with
             an incomplete listing) x two earlier identical final failures of the platform (or none) - 17 496
             combinations; then, without an error event, the attempt killed by the user's 取消 / 暂停 / exit
             (``FIN_KILLS``) - 324 more, 17 820.  Per combination: the task's status / message / retries / not_before /
             error kind / incomplete / interrupted / auto_updated / ok, skip, fail (``counts``), the message after each
             event (``trail``), its log lines, the spec its worker got (request interval, 只补新内容), the platform's
             cooldown / throttle / clean tasks toward the throttle's step down (``throttle_ok``) / recorded failures
             (``_failures``), whether the automatic extractor update started (``auto_update``; the update is a stub
             that installs nothing), the notices, the marker a cut-short run left, the earlier tasks' outcomes.

A difference is shrunk (actions dropped while it still differs; a finish combination's inputs set to their simplest
values) and grouped by the first diverging action kind + field (finish: error kind + differing fields).

Allowed changes: a change that is meant to differ declares a category - a named predicate over the old and the new
record of one case (``@category(name, driver, doc)`` below; each gets ``{"case": ..., "rec": ...}`` of both trees) -
and enables it for its run: ``--allow a,b`` or env ``OG_DIFF_ALLOW=a,b``.  A difference that no enabled category of
its driver accepts fails.  Only one documented example category ships here; the groups add theirs in
tests/tools/diff_categories/<group>.py (a ``register(bd)`` that calls ``bd.category(...)``).  What a predicate sees:

* disk / marker: ``case`` = ``{"cfg", "actions"[, "profile"]}`` (encoded: ``{"$t": [...]}`` tuples, ``{"$dc": name,
  "f": {...}}`` dataclasses); ``rec`` = ``{"steps": [...], "violation": "NAME: detail" or ""}``.  A disk step is
  ``{"a", "calls": [["told" | "retold" | "over", what, text]], "gui": [[what, text or None]], "tasks": [[id, status,
  local_wait, message, error_kind, retries, interrupted]]}``; a marker step ``{"a", "runs": [{"run", "forced",
  "killed", "error", "ok", "skip", "fail", "looked", "events": [["log", level, text] | ["file", status, path, msg] |
  [type, json]]}],
  "marker": {kind, reason, rounds, failed, cap, scope, limited, anon_limited, depth, listed, stuck, round_at, recheck,
  forces: [logged in, anonymous]} or {}, "files": [names]}`` (paths start with ``<root>``).  Helpers:
  ``first_divergence``, ``where``.
* finish: ``case`` = ``{"combo": id, "inputs": {kind, text, crash, retries, auto_updated, end, rl, saved, history}}``
  (``finish_text(case)`` -> ("conn" | "other" | None, the error text)); ``rec`` = ``{status, message, retries,
  not_before, error_kind, incomplete, interrupted, auto_updated, local_wait, trail, logs, fed, counts,
  cooldown_until, throttle, throttle_ok, failures, auto_update, notices, folder, marker, history, sched_log}`` (times
  in seconds relative to the end of the attempt; ``inputs.end`` is own / watchdog / cancel / pause / quit).  Helper:
  ``changed_fields``.

Running (from the repo root, with ``PYTHONHASHSEED=0``; children inherit nothing of PYTHONPATH):

    python -X utf8 tests/tools/behaviour_diff.py --ref 6c76890                 # every driver, 300 cases each
    python -X utf8 tests/tools/behaviour_diff.py --ref 6c76890 --driver disk --profiles mix,mix2 --cases 2000
    python -X utf8 tests/tools/behaviour_diff.py --ref 6c76890 --driver marker --cases 2000
    python -X utf8 tests/tools/behaviour_diff.py --ref 6c76890 --driver finish # all 17 820 combinations
    python -X utf8 tests/tools/behaviour_diff.py                               # the working tree against itself
    python -X utf8 tests/tools/behaviour_diff.py --list-categories

Full gate run before an integration (each disk profile >= 20 000 cases).  Measured on this 24-CPU machine (v0.13 C0):
4 x 20 000 disk cases 203 s with ``--jobs 11``; 2 000 cases per disk profile + 2 000 marker cases + all finish
combinations 72 s with ``--jobs 10`` (a disk case 10-30 ms per tree, a marker case 0.1-0.2 s, a finish combination
about 1 ms; the default 300 cases of every driver about 16 s).  v0.14 C0 against 64574b0: 176 s and 62 s:

    python -X utf8 tests/tools/behaviour_diff.py --ref 6c76890 --driver disk --cases 20000 --jobs 11
    python -X utf8 tests/tools/behaviour_diff.py --ref 6c76890 --driver marker,finish --cases 2000 --jobs 10

Options: ``--cases N`` (env ``OG_DIFF_CASES``, default 300) per disk profile and for the marker model; the finish
probe runs all its combinations unless ``--finish-cases N`` (a fixed spread of N); ``--seed S`` (first seed, default 1);
``--jobs J`` children per tree (env ``OG_DIFF_JOBS``); ``--shrink-secs T`` per shrunk example; ``--examples K`` shrunk
examples per group;
``--json FILE`` the summary as JSON; ``--keep`` keeps the scratch folder.  Exit status 0 = no undeclared difference.

Python API (tests/test_behaviour_diff.py): ``run_gate(old=..., new=..., drivers=..., cases=..., allow=...)`` returns a
:class:`Report` (``.ok``, ``.undeclared``, ``.text()``, ``.summary()``); ``tree_for_ref(ref)``; ``category`` /
``CATEGORIES``; ``make_mutant(dest, rel, func, op, nth, match=...)`` / ``make_text_mutant(dest, rel, old, new)`` (a
scratch copy of the package with one flipped comparison / one replaced text, to try the gate or a category).

Blind spots (these need their own unit tests): count caps that only a long rare sequence reaches (the disk notice's
balloon cap ``told[2] < 2`` -> ``< 3`` went unnoticed in 3 300 cases); GUI-only behaviour (the notice bar widgets,
dialogs, tray, the GUI's own timers); the engines' own network / parsing code (the marker model drives only the
listing / marker logic of Instagram / 抖音 / TikTok with fake clients); worker processes, real watchdog timing, the
probe cache TTL and PROBE_WAIT, proxies, parallel files inside one task; everything the models do not model (their
docstrings list it).  The finish probe is one attempt (plus two earlier failures) with the network up: what needs a
longer sequence (the throttle stepping down after 3 clean tasks - its count ``throttle_ok`` is compared -, 「平台多次
失败」 said again after a success, the throttle cap) and the network-down / released-from-the-network-gate paths (the
disk model has those) stay unseen, as do exact boundaries of its timings (the watchdog deadline, its grace, the
rate-limit debounce, the failure window), and the v0.13 signals themselves (side files, ``settled``: 69745f2 does not
know them; tests/test_contracts_v013.py pins them).
"""
from __future__ import annotations

import argparse
import ast
import builtins
import contextlib
import hashlib
import importlib
import io
import json
import os
import queue
import random
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import traceback
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Callable, Optional

if __name__ == "__main__" and not __package__:
    from archive_package import ARCHIVE_PACKAGE, CURRENT_PACKAGE, package_at, scoped_import_for
else:
    from tests.tools.archive_package import ARCHIVE_PACKAGE, CURRENT_PACKAGE, package_at, scoped_import_for

THIS = Path(__file__).resolve()
TESTS = THIS.parents[1]
ROOT = TESTS.parent                     # the working tree
RELEASE_REF = "a1f8978"                 # v0.17.0: the reference of the v0.18 round (pass it with --ref)
V015_REF = "6c76890"                    # permanent v0.15 reference for the v0.16 compatibility pins
V013_REF = "64574b0"                    # v0.13.0: what the v0.14 pins and contract tests compare with
DRIVERS = ("disk", "marker", "finish")
DISK_PROFILES = ("mix", "many", "fill", "mix2")
DEFAULT_CASES = 300


class GateError(RuntimeError):
    """The gate itself could not run (a child died, a tree is missing ...)."""


# ====================================================================== allowed change categories
@dataclass
class Category:
    name: str
    driver: str
    doc: str
    test: Callable[[dict, dict], bool]


CATEGORIES: dict[str, Category] = {}


def category(name: str, driver: str, doc: str):
    """Register an allowed change category: ``test(old, new)`` gets the two records of one case (``{"case": the
    inputs, "rec": what was observed}``; ``case`` is the same for both) and returns True when the change explains
    the difference.  Enabled per run only (``--allow`` / ``OG_DIFF_ALLOW``)."""
    if driver not in (*DRIVERS, 'pin'):
        raise ValueError(driver)

    def deco(fn):
        CATEGORIES[name] = Category(name, driver, doc, fn)
        return fn
    return deco


def changed_fields(old: dict, new: dict) -> list[str]:
    """The top-level keys whose values differ (a finish record: ``changed_fields(old["rec"], new["rec"])``)."""
    return sorted(k for k in set(old) | set(new) if old.get(k) != new.get(k))


def first_divergence(old: dict, new: dict) -> tuple:
    """(step index, old step, new step, field) of the first difference of two disk / marker records (``rec``);
    a step is None past the end of a trace; field ``violation`` when only the end differs."""
    so, sn = old.get("steps") or [], new.get("steps") or []
    for i in range(max(len(so), len(sn))):
        a = so[i] if i < len(so) else None
        b = sn[i] if i < len(sn) else None
        if a != b:
            return i, a, b, _step_field(a, b)
    return len(so), None, None, "violation"


@category("example-log-wording", "finish",
          "Example (copy it, do not enable it for real work): only the probed task's log lines differ - same status, "
          "message, retries, waits and platform state - i.e. a reworded log line.  A real category narrows this to "
          "the inputs its change is about, e.g. old['case']['inputs']['rl'] == 'cut'.")
def _example_log_wording(old: dict, new: dict) -> bool:
    return changed_fields(old["rec"], new["rec"]) == ["logs"]


# ---------------------------------------------------------------------- G4 (v0.13)
# (error_kind: the automatic update re-queues its victims, which clears it - status and error_kind go together)
_CONN_FIELDS = {"status", "message", "retries", "not_before", "auto_updated", "error_kind", "failures",
                "auto_update", "notices", "logs", "history"}


@category("conn-not-platform", "finish",
          "G4: a final TRANSIENT failure whose connection itself failed (a connection-class text, no browser crash, "
          "ended on its own or by the watchdog) never counts toward 「平台多次失败」: no recorded failure, no "
          "automatic extractor update, no 「可能是平台改版」.  Status (with its error kind) / message / retries / "
          "waits / auto_updated / notices / logs and the earlier tasks may differ; the platform's cooldown, throttle "
          "and throttle_ok may not (with a cut rate_limited event the trail too: rate-cut-wording).")
def _conn_not_platform(old: dict, new: dict) -> bool:
    i = old["case"]["inputs"]
    if i["kind"] != "transient" or finish_text(old["case"])[0] != "conn" or i["crash"] \
            or i["end"] not in ("own", "watchdog"):
        return False
    allowed = _CONN_FIELDS | ({"trail"} if i["rl"] == "cut" else set())
    return set(changed_fields(old["rec"], new["rec"])) <= allowed


@category("rate-cut-wording", "finish",
          "G4: a rate_limited event with \"cut\": true (a listing the rate limit cut short) is told on the task line "
          "and in the log as 「平台限流：列表被截断，…内不再启动 … 的新任务」, not 「限流等待至…」 / "
          "「下载进程等待…」: only the trail and the logs differ (the same cooldown, throttle, status and final "
          "message; kills included).")
def _rate_cut_wording(old: dict, new: dict) -> bool:
    return old["case"]["inputs"]["rl"] == "cut" and set(changed_fields(old["rec"], new["rec"])) <= {"trail", "logs"}


# ---------------------------------------------------------------------- G2 (v0.13)
@category("g2-ig-wall", "marker",
          "G2: an Instagram profile with a wall (a 429 on the grid page that starts there; the model draws them only "
          "with OG_MODEL_WALLS=1): the cut reports its depth (two rounds without progress, then a forced full scan "
          "every 7 days only) and cools Instagram down (a rate_limited event with cut), so logs, events, forced "
          "scans, looked-at posts and markers differ - v0.12.0 breaks TAIL there.  The new tree breaks nothing.")
def _g2_ig_wall(old: dict, new: dict) -> bool:
    cfg = (old["case"].get("cfg") or {}).get("f") or {}
    return cfg.get("style") == "ig" and cfg.get("wall") is not None and not new["rec"].get("violation")


# ---------------------------------------------------------------------- the groups' own files (v0.16)
CATEGORY_DIR = THIS.parent / "diff_categories"


def pin_predicate(name):
    """Load an independent-pin predicate without putting candidate product code on sys.path."""
    import importlib.util
    spec = importlib.util.spec_from_file_location('v018_pin_rules', THIS.parent / 'v018_pin_rules.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return lambda old, new: module.accept(name, old, new)


def load_group_categories(folder: Path = CATEGORY_DIR) -> list[str]:
    """Load every ``<group>.py`` of ``folder`` (files named ``_*`` are skipped), in name order.  Each defines
    ``register(bd)``, ``bd`` being this module, and declares its categories with ``@bd.category(...)``.  A name
    that is declared twice is an error.  Returns the names of the files it loaded."""
    import importlib.util
    import types

    me = sys.modules.get(__name__)
    if me is None or getattr(me, "category", None) is not category:
        me = types.SimpleNamespace(**globals())
    loaded = []
    for p in sorted(folder.glob("*.py")) if folder.is_dir() else ():
        if p.name.startswith("_"):
            continue
        spec = importlib.util.spec_from_file_location(f"og_diff_categories_{p.stem}", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        register = getattr(mod, "register", None)
        if not callable(register):
            raise GateError(f"{p} has no register(bd)")
        before = dict(CATEGORIES)
        register(me)
        clash = sorted(n for n in before if CATEGORIES[n] is not before[n])
        if clash:
            raise GateError(f"{p.name} declares {clash} again")
        loaded.append(p.name)
    return loaded


GROUP_CATEGORY_FILES = load_group_categories()


# ====================================================================== case encoding (dataclasses / tuples <-> JSON)
def enc(x):
    if is_dataclass(x) and not isinstance(x, type):
        return {"$dc": type(x).__name__, "f": {f.name: enc(getattr(x, f.name)) for f in fields(x)}}
    if isinstance(x, tuple):
        return {"$t": [enc(y) for y in x]}
    if isinstance(x, list):
        return [enc(y) for y in x]
    if isinstance(x, dict):
        return {str(k): enc(v) for k, v in x.items()}
    return x


def dec(x, ns):
    if isinstance(x, dict):
        if "$dc" in x:
            return getattr(ns, x["$dc"])(**{k: dec(v, ns) for k, v in x["f"].items()})
        if "$t" in x:
            return tuple(dec(y, ns) for y in x["$t"])
        return {k: dec(v, ns) for k, v in x.items()}
    if isinstance(x, list):
        return [dec(y, ns) for y in x]
    return x


def _plain(x):
    """``x`` as JSON would give it back (tuples -> lists), so records compare the same before and after a pipe."""
    return json.loads(json.dumps(x, ensure_ascii=False, default=str))


def _digest(obj) -> str:
    return hashlib.sha1(json.dumps(obj, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def _kind_of(a) -> str:
    """The kind of an encoded action (``("work", 0, 1)`` -> work)."""
    if isinstance(a, dict) and "$t" in a and a["$t"]:
        return str(a["$t"][0])
    if isinstance(a, list) and a:
        return str(a[0])
    return "?"


def _step_field(a: Optional[dict], b: Optional[dict]) -> str:
    if a is None or b is None:
        return "length"
    for k in a:
        if a.get(k) != b.get(k):
            if k == "runs":
                return "runs." + _run_field(a.get(k) or [], b.get(k) or [])
            return k
    return next((k for k in b if k not in a), "?")


def _run_field(ra: list, rb: list) -> str:
    for x, y in zip(ra, rb, strict=False):
        if x != y:
            return next((k for k in x if x.get(k) != y.get(k)), "?")
    return "count"


# ====================================================================== the child side (one tree)
FAKE_T0 = 1_800_000_000.0               # the finish probe's clock (wall); every time it records is relative to its end
FAKE_M0 = 50_000.0                      # ... and its monotonic clock
FIN_KINDS = (None, "permanent", "transient", "rate_limited", "need_login", "need_verify", "unsupported", "incomplete",
             "local")
FIN_TEXTS = (("conn", "('Connection aborted.', RemoteDisconnected('Remote end closed connection without response'))"),
             ("conn", "HTTPSConnectionPool(host='api.bilibili.com', port=443): Read timed out. (read timeout=30)"),
             ("conn", "[WinError 10054] 远程主机强迫关闭了一个现有的连接。"),
             ("other", "HTTP 500"),
             ("other", "解析失败：接口返回了意外的数据"))
# errors.BROWSER_CRASHED at 69745f2 (an input: both trees must get the same text)
FIN_CRASH_TEXT = "内置浏览器意外退出（可能内存不足），已下载的保留，下次运行补齐"
FIN_MAX_RETRY = 2
FIN_RETRIES = (0, FIN_MAX_RETRY - 1, FIN_MAX_RETRY)
FIN_ENDS = ("own", "watchdog")
# the user's kills of the attempt (取消 / 暂停 / exit): only without an error event (its kind changes nothing there);
# appended after the other combinations, so their ids stay
FIN_KILLS = ("cancel", "pause", "quit")
FIN_RL = ("none", "plain", "cut")
FIN_SAVED = ("none", "one", "one-incomplete")
FIN_HISTORY = (0, 2)
# simplest value of each input (a finish difference is shrunk toward these)
FIN_SIMPLE = {"history": 0, "rl": "none", "saved": "none", "end": "own", "crash": False, "auto_updated": False,
              "retries": 0, "text": 3}


_COMBOS: list = []


def finish_combos() -> list[dict]:
    """Every input combination of the finish probe, in a fixed order (the case id is the index)."""
    if _COMBOS:
        return _COMBOS
    out = _COMBOS

    def add(kind, text, crash, ends):
        for retries in FIN_RETRIES:
            for au in (False, True):
                for end in ends:
                    for rl in FIN_RL:
                        for saved in FIN_SAVED:
                            for history in FIN_HISTORY:
                                out.append({"kind": kind, "text": text, "crash": crash, "retries": retries,
                                            "auto_updated": au, "end": end, "rl": rl, "saved": saved,
                                            "history": history})
    for kind in FIN_KINDS:
        texts = (None,) if kind is None else tuple(range(len(FIN_TEXTS)))
        crashes = (False,) if kind is None else (False, True)
        for text in texts:
            for crash in crashes:
                add(kind, text, crash, FIN_ENDS)
    add(None, None, False, FIN_KILLS)
    return out


def finish_selection(n: int) -> list[int]:
    """All combination ids (``n`` <= 0 or >= all), else a fixed spread of ``n`` of them."""
    total = len(finish_combos())
    if n <= 0 or n >= total:
        return list(range(total))
    return sorted({int(i * total / n) for i in range(n)})


def _combo_index(c: dict) -> int:
    return next((i for i, x in enumerate(finish_combos()) if x == c), -1)


def finish_text(case: dict) -> tuple:
    """(``"conn"`` / ``"other"`` / None, the error text before the crash wrapper) of a finish case (for categories)."""
    t = case["inputs"]["text"]
    return (None, "") if t is None else FIN_TEXTS[t]


class _Stdout:
    """The protocol channel: a duplicate of fd 1, while fd 1 itself goes to stderr (code under test may print)."""

    def __init__(self):
        fd = os.dup(1)
        os.dup2(2, 1)
        self.out = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
        sys.stdout = sys.stderr

    def send(self, obj) -> None:
        self.out.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.out.flush()


_NET_BLOCKED: list = []


def _block_network() -> None:
    """No network in a child: lookups of real names and connections off this machine raise (and are counted)."""
    import ipaddress
    import socket

    def loopback(host) -> bool:
        if host is None:
            return True
        h = str(host).strip("[]").lower().rstrip(".")
        if h in ("", "localhost") or h.endswith(".localhost"):
            return True
        try:
            ip = ipaddress.ip_address(h.split("%", 1)[0])
        except ValueError:
            return False
        return ip.is_loopback or ip.is_unspecified

    real_gai, real_connect = socket.getaddrinfo, socket.socket.connect

    def getaddrinfo(host, *a, **k):
        if not loopback(host):
            _NET_BLOCKED.append(f"DNS {host!r}")
            raise socket.gaierror(socket.EAI_NONAME, f"behaviour_diff: no network ({host!r})")
        return real_gai(host, *a, **k)

    def connect(self, address):
        host = address[0] if isinstance(address, tuple) and address else None
        if host is not None and not loopback(host):
            _NET_BLOCKED.append(f"connect {address!r}")
            raise ConnectionRefusedError(10061, f"behaviour_diff: no network ({address!r})")
        return real_connect(self, address)

    socket.getaddrinfo = getaddrinfo
    socket.socket.connect = connect


def _load_model(name: str, path: Path, tree: Path):
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    mod.__builtins__ = {**vars(builtins), "__import__": scoped_import_for(tree)}
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _normalizer(*roots):
    """A function that replaces the given folders (both slash styles) in every string of a record by ``<root>``."""
    pairs = []
    for r in roots:
        s = str(r)
        for v in {s, s.replace("\\", "/")}:
            pairs.append(v)
    pairs.sort(key=len, reverse=True)

    def norm(x):
        if isinstance(x, str):
            for p in pairs:
                if p in x:
                    x = x.replace(p, "<root>")
            return x
        if isinstance(x, (list, tuple)):
            return [norm(y) for y in x]
        if isinstance(x, dict):
            return {k: norm(v) for k, v in x.items()}
        return x
    return norm


_LINE_RE = re.compile(r", line \d+")


def _violation(v, norm) -> str:
    if v is None:
        return ""
    return _LINE_RE.sub(", line #", norm(f"{v.name}: {v.detail}"))


class DiskDriver:
    """tests/test_disk_model.py through its ``ON_STEP`` hook."""

    def __init__(self, tree: Path):
        self.M = _load_model("og_bd_disk_model", TESTS / "test_disk_model.py", tree)
        self.M.ON_STEP = self._step
        self.norm = _normalizer(tree)
        self.steps: Optional[list] = None
        self.seen = 0

    def _step(self, w, a) -> None:
        if self.steps is None:
            return
        calls = [list(e) for e in w.events[self.seen:]]
        self.seen = len(w.events)
        tasks = [[t.id, t.status, t.local_wait, t.message, t.error_kind, t.retries, t.interrupted] for t in w.tasks()]
        self.steps.append({"a": enc(a), "calls": calls, "gui": [[k, w.gui[k]] for k in sorted(w.gui)],
                           "tasks": tasks})

    def _record(self, cfg, actions, v) -> tuple[dict, dict]:
        case = {"cfg": enc(cfg), "actions": enc(list(actions))}
        rec = _plain({"steps": self.steps, "violation": _violation(v, self.norm)})
        self.steps = None
        return case, rec

    def gen(self, seed: int, profile: str) -> tuple[dict, dict]:
        self.M.PROFILE = profile
        self.steps, self.seen = [], 0
        cfg, v, actions, _ = self.M.random_case(seed)
        case, rec = self._record(cfg, actions, v)
        case["profile"] = profile
        return case, rec

    def replay(self, case: dict) -> dict:
        cfg, actions = dec(case["cfg"], self.M), dec(case["actions"], self.M)
        self.steps, self.seen = [], 0
        v, _, _ = self.M.execute(cfg, actions)
        return self._record(cfg, actions, v)[1]

    def show(self, case: dict) -> str:
        return self.M.show_case(dec(case["cfg"], self.M), dec(case["actions"], self.M))


class MarkerDriver:
    """tests/test_marker_model.py through its ``ON_RUN`` / ``ON_STEP`` hooks."""

    def __init__(self, tree: Path, scratch: Path):
        _load_model("test_incremental_tiktok", TESTS / "test_incremental_tiktok.py", tree)
        self.M = _load_model("og_bd_marker_model", TESTS / "test_marker_model.py", tree)
        package = package_at(tree)
        self.base = importlib.import_module(f"{package}.engines.base")
        self.common = importlib.import_module(f"{package}.engines.common")
        self.parse_line = importlib.import_module(f"{package}.core.events").parse_line
        self.base.DRY_RUN = False                    # (what the model's own fixture / main do)
        self.M.ON_RUN = self._run
        self.M.ON_STEP = self._step
        self.root = scratch / "w"
        self.norm = _normalizer(self.root, tree)
        self.steps: Optional[list] = None
        self.runs: list = []

    def _run(self, world, run, ctx) -> None:
        if self.steps is None:
            return
        events = []
        for line in (ctx.text or "").splitlines():
            ev = self.parse_line(line)
            t = ev.get("t")
            if t == "log":
                events.append(["log", ev.get("level", ""), ev.get("msg", "")])
            elif t == "file":
                events.append(["file", ev.get("status", ""), ev.get("path", ""), ev.get("msg", "")])
            elif t not in ("total", "bytes"):
                events.append([str(t), json.dumps(ev, ensure_ascii=False, sort_keys=True)])
        err = f"{type(ctx.error).__name__}: {ctx.error}" if ctx.error is not None else ""
        self.runs.append({"run": enc(run), "forced": bool(ctx.forced), "killed": bool(ctx.killed), "error": err,
                          "ok": ctx.em.ok, "skip": ctx.em.skip, "fail": ctx.em.fail, "looked": list(ctx.looked),
                          "events": events})

    def _step(self, world, a) -> None:
        if self.steps is None:
            return
        m = self.common.IncompleteMarker(world.folder)
        st = m.read()
        marker = dict(st, forces=[m.forces_full_scan(True), m.forces_full_scan(False)]) if st else {}
        try:
            files = sorted(p.name for p in world.folder.iterdir() if p.name != self.common.INCOMPLETE_FILE)
        except OSError:
            files = []
        self.steps.append({"a": enc(a), "runs": self.runs, "marker": marker, "files": files})
        self.runs = []

    def _record(self, cfg, actions, v) -> tuple[dict, dict]:
        case = {"cfg": enc(cfg), "actions": enc(list(actions))}
        rec = _plain(self.norm({"steps": self.steps, "violation": _violation(v, self.norm)}))
        self.steps, self.runs = None, []
        return case, rec

    def gen(self, seed: int) -> tuple[dict, dict]:
        self.steps, self.runs = [], []
        cfg, v, actions = self.M.random_case(seed, self.root)
        return self._record(cfg, actions, v)

    def replay(self, case: dict) -> dict:
        cfg, actions = dec(case["cfg"], self.M), dec(case["actions"], self.M)
        self.steps, self.runs = [], []
        v, _ = self.M.execute(cfg, actions, self.root)
        return self._record(cfg, actions, v)[1]

    def show(self, case: dict) -> str:
        return self.M.show_case(dec(case["cfg"], self.M), dec(case["actions"], self.M))


class _FakeTime:
    """``time`` inside the scheduler module during the finish probe: the probe's wall / monotonic clocks."""

    def __init__(self):
        self._real = time
        self.wall, self.mono = FAKE_T0, FAKE_M0

    def set(self, wall: float) -> None:
        self.mono = FAKE_M0 + (wall - FAKE_T0)
        self.wall = wall

    def advance(self, secs: float) -> None:
        self.wall += secs
        self.mono += secs

    def time(self) -> float:
        return self.wall

    def monotonic(self) -> float:
        return self.mono

    def localtime(self, t=None):
        return self._real.localtime(self.wall if t is None else t)

    def strftime(self, fmt, t=None):
        return self._real.strftime(fmt, self.localtime() if t is None else t)

    def sleep(self, secs) -> None:
        pass

    def __getattr__(self, name):
        return getattr(self._real, name)


class _SyncProbes:
    """A probe cache that answers at once (no thread, no TTL): the network / drive probes are stubs anyway."""

    def __init__(self):
        self._vals: dict = {}

    def get(self, key, fn, wait=None):
        try:
            v = fn()
        except Exception:  # noqa: BLE001
            v = None
        self._vals[key] = v
        return v

    def put(self, key, value):
        self._vals[key] = value

    def peek(self, key, default=None):
        return self._vals.get(key, default)

    def forget(self, key):
        self._vals.pop(key, None)


class _Proc:
    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0


class FinishDriver:
    """The finish probe (see the module docstring): the real ``Scheduler._run`` / ``_watchdog`` / ``_finish`` /
    ``_platform_failure`` / ``_auto_update_and_requeue`` with the worker seams, the clock, the probes, the login guard
    and the per-task log file replaced.  One fresh Scheduler per combination."""

    END = FAKE_T0 + 4 * 3600.0           # the probed attempt ends here; earlier failures 100 / 50 s before

    def __init__(self, tree: Path, scratch: Path):
        package = package_at(tree)
        self.S = importlib.import_module(f"{package}.core.scheduler")
        self.LG = importlib.import_module(f"{package}.core.login_guard")
        self.common = importlib.import_module(f"{package}.engines.common")
        models = importlib.import_module(f"{package}.core.models")
        self.TaskOptions, self.TaskSpec = models.TaskOptions, models.TaskSpec
        self.root = scratch / "fin"
        self.norm = _normalizer(self.root, tree)
        self.combos = finish_combos()
        self.clock = _FakeTime()
        self.box: dict = {}
        self.started: list = []
        self.sched_logs: list = []

    # ------------------------------------------------------------ the scheduler's surroundings
    @contextlib.contextmanager
    def patched(self):
        S, LG, common = self.S, self.LG, self.common
        probe = self
        real_threading = S.threading

        class Thread:
            def __init__(self, target=None, args=(), kwargs=None, daemon=None, name=None):
                self.target, self.args, self.kwargs = target, args, kwargs or {}

            def start(self):
                name = getattr(self.target, "__name__", "")
                probe.started.append(name)
                if name == "_auto_update_and_requeue":        # (the update itself is the apply_updates stub)
                    self.target(*self.args, **self.kwargs)

        shim = type("threading", (), {})()
        shim.Thread, shim.RLock, shim.Lock = Thread, real_threading.RLock, real_threading.Lock
        shim.Event, shim.current_thread = real_threading.Event, real_threading.current_thread

        class Job:
            def assign(self, proc):
                return False

        undo = []

        def put(obj, name, value):
            undo.append((obj, name, getattr(obj, name)))
            setattr(obj, name, value)

        put(S, "threading", shim)
        put(S, "time", self.clock)
        put(S, "_JobObject", Job)
        put(S, "_write_log", lambda st: None)
        put(S, "_scheduler_log", lambda where, text: probe.sched_logs.append(
            [where, (str(text).strip().splitlines() or [""])[-1][:300]]))
        put(S, "spawn_worker", lambda job=None: _Proc())
        put(S, "feed_spec", lambda proc, spec: probe.box["fed"].append(
            [float(spec.options.sleep or 0), int(spec.options.stop_on_existing or 0)]))
        put(S, "iter_events", self._events)
        put(S, "root_available", lambda path: True)
        put(S, "free_space", lambda path: (500 * 1024 ** 3, 1000 * 1024 ** 3))
        put(S, "net_reachable", lambda target: True)
        put(LG, "hold", lambda platform, reason, url="", now=None: True)
        put(LG, "all_held", lambda: {})
        put(common, "clock", self.clock.time)
        put(S._log, "disabled", True)
        try:
            yield
        finally:
            for obj, name, old in reversed(undo):
                setattr(obj, name, old)

    def _events(self, proc):
        """The worker's event stream of one attempt (``S.iter_events``): the scripted events, then ``done`` - or,
        with ``watchdog``, 30 minutes of silence and a watchdog pass (no ``done`` when it killed the worker); a kill
        (``FIN_KILLS``): the user's 取消 / 暂停 / exit right then, and the stream ends (the worker is gone)."""
        b = self.box
        st, s, end = b["st"], b["sched"], b["end"]
        for ev in b["events"]:
            yield ev
            b["trail"].append(st.message)
        if end == "watchdog":
            self.clock.advance(self.S.WATCHDOG_SECS + 5)
            killed = s._watchdog()
            b["trail"].append(st.message)
            if killed:
                return
        elif end in FIN_KILLS:
            if end == "cancel":
                s.cancel(st.id)
            elif end == "pause":
                s.pause(st.id)
            else:
                s.shutdown()
            b["trail"].append(st.message)
            return
        yield {"t": "done", "ok": b["ok"], "skip": 0, "fail": 0, "incomplete": b["incomplete"]}

    # ------------------------------------------------------------ one combination
    def _error(self, c: dict) -> Optional[dict]:
        kind = c["kind"]
        if kind is None:
            return None
        text = FIN_TEXTS[c["text"]][1]
        if c["crash"]:
            text = f"{FIN_CRASH_TEXT}（{text}）"
        return {"t": "error", "msg": text, "kind": kind, "need_login": kind == "need_login",
                "need_verify": kind == "need_verify"}

    def _attempt(self, s, st, c: dict, end_at: float, rl: str, saved: str, end: str = "") -> dict:
        S = self.S
        end = end or c["end"]
        self.clock.set(end_at - (S.WATCHDOG_SECS + 5 if end == "watchdog" else 0))
        folder = self.root / "bilibili" / st.id
        events = []
        if saved != "none":
            if not folder.is_dir():                   # (a worker saved a file there: a marker needs the folder)
                folder.mkdir(parents=True)
            events.append({"t": "file", "status": "ok", "path": str(folder / "20260101_BV1probe_1.mp4"), "msg": ""})
        if rl != "none":
            ev = {"t": "rate_limited", "wait": 90, "msg": "HTTP 429：请求过于频繁"}
            if rl == "cut":
                ev["cut"] = True
            events.append(ev)
        err = self._error(c)
        if err is not None:
            events.append(err)
        self.box = {"sched": s, "st": st, "events": events, "end": end, "trail": [], "fed": [],
                    "ok": int(saved != "none"), "incomplete": saved == "one-incomplete"}
        st.status = S.RUNNING
        st.last_event_at, st.stalled = self.clock.monotonic(), False
        s._run(st)
        return {"trail": list(self.box["trail"]), "fed": list(self.box["fed"]), "folder": folder}

    def run(self, cid: int) -> tuple[dict, dict]:
        c = self.combos[cid]
        S = self.S
        self.started, self.sched_logs = [], []
        notices: list = []
        self.clock.set(self.END)
        s = S.Scheduler(lambda: (8, {}), lambda st: None, auto_retry=lambda: FIN_MAX_RETRY)
        s.clock = self.clock.time
        s.check_updates = lambda: True
        s.last_update_time = lambda: 0.0
        s.apply_updates = lambda: {}
        s.on_notice = lambda title, text: notices.append([title, text])
        s._probes = _SyncProbes()

        def task(tid: str, retries: int, au: bool):
            uid = {"h0": 1001, "h1": 1002}.get(tid, 1000)
            spec = self.TaskSpec(url=f"https://space.bilibili.com/{uid}", platform="bilibili",
                                 kind="profile", out_dir=str(self.root), id=tid,
                                 options=self.TaskOptions(stop_on_existing=3, sleep=1.0))
            st = s.add(spec)
            st.retries, st.auto_updated = retries, au
            return st

        hist = []
        for k in range(c["history"]):
            h = task(f"h{k}", FIN_MAX_RETRY, False)
            self._attempt(s, h, c, self.END - 100 + 50 * k, "none", "none",
                          end="own" if c["end"] in FIN_KILLS else c["end"])
            hist.append(h)
        st = task("probe", c["retries"], c["auto_updated"])
        att = self._attempt(s, st, c, self.END, c["rl"], c["saved"])
        left, marker = self._folder_state(att["folder"])

        def rel(t) -> float:
            return round(float(t) - self.END, 3) if t else 0.0

        rec = {"status": st.status, "message": st.message, "retries": st.retries, "not_before": rel(st.not_before),
               "error_kind": st.error_kind, "incomplete": st.incomplete, "interrupted": st.interrupted,
               "auto_updated": st.auto_updated, "local_wait": st.local_wait, "trail": att["trail"],
               "logs": [[lvl, msg] for _, lvl, msg in st.logs], "fed": att["fed"],
               "counts": [st.ok, st.skip, st.fail],
               "cooldown_until": {p: rel(t) for p, t in sorted(s.cooldown_until.items())},
               "throttle": {p: n for p, n in sorted(s.throttle.items())},
               "throttle_ok": {p: n for p, n in sorted(s._throttle_ok.items())},
               "failures": {p: [[rel(t), cls, tid] for t, cls, tid in h] for p, h in sorted(s._failures.items())},
               "auto_update": self.started.count("_auto_update_and_requeue"), "notices": notices,
               "folder": left, "marker": {k: marker.get(k) for k in ("kind", "reason", "scope")} if marker else {},
               "history": [[h.status, h.message, h.retries, rel(h.not_before), h.auto_updated] for h in hist],
               "sched_log": list(self.sched_logs)}
        return {"combo": cid, "inputs": c}, _plain(self.norm(rec))

    def _folder_state(self, folder: Path) -> tuple[list, dict]:
        """What the attempt left in its author folder (bookkeeping such as the marker; the media file itself is
        never written) and the parsed marker - then the folder is emptied for the next combination."""
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            return [], {}
        marker = self.common.IncompleteMarker(folder).read() if self.common.INCOMPLETE_FILE in names else {}
        for n in names:
            p = folder / n
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink()
        return names, marker

    def show(self, case: dict) -> str:
        return json.dumps(self.combos[int(case["combo"])], ensure_ascii=False)


class ChildServer:
    """The child interpreter: ``--serve --tree T --scratch D`` answers JSON requests (one per line on stdin)."""

    def __init__(self, tree: Path, scratch: Path):
        self.tree, self.scratch = tree, scratch
        self._drivers: dict = {}

    def driver(self, name: str):
        d = self._drivers.get(name)
        if d is None:
            if name == "disk":
                d = DiskDriver(self.tree)
            elif name == "marker":
                d = MarkerDriver(self.tree, self.scratch)
            elif name == "finish":
                d = FinishDriver(self.tree, self.scratch)
            else:
                raise ValueError(name)
            self._drivers[name] = d
        return d

    @staticmethod
    def _one(fn, *args):
        random.seed(20261104)                        # whatever uses the global RNG starts the same way in every case
        return fn(*args)

    def handle(self, req: dict, send) -> None:
        op, name = req.get("op"), req.get("driver", "")
        if op == "info":
            product = importlib.import_module(package_at(self.tree))
            send({"tree": str(self.tree), "package": str(Path(product.__file__).resolve()),
                  "python": sys.version.split()[0]})
            return
        d = self.driver(name)
        if op in ("gen", "replay") and name == "finish":
            with d.patched():
                self._handle(d, name, op, req, send)
        else:
            self._handle(d, name, op, req, send)

    def _handle(self, d, name: str, op: str, req: dict, send) -> None:
        full = bool(req.get("full"))
        if op == "gen":
            for cid in req["ids"]:
                t0 = time.perf_counter()
                if name == "disk":
                    case, rec = self._one(d.gen, cid, req["profile"])
                elif name == "marker":
                    case, rec = self._one(d.gen, cid)
                else:
                    case, rec = self._one(d.run, cid)
                msg = {"id": cid, "h": _digest(rec), "secs": round(time.perf_counter() - t0, 4)}
                if full:
                    msg["case"], msg["rec"] = case, rec
                send(msg)
        elif op == "replay":
            for item in req["cases"]:
                if name == "finish":
                    rec = self._one(d.run, int(item["case"]["combo"]))[1]
                else:
                    rec = self._one(d.replay, item["case"])
                send({"id": item["id"], "h": _digest(rec), "rec": rec})
        elif op == "show":
            send({"text": d.show(req["case"])})
        elif op == "simpler":
            # the model's own simplifications of a case's config (its shrink uses them too)
            for cfg in d.M._simpler_cfg(dec(req["case"]["cfg"], d.M)):
                send({"cfg": enc(cfg)})
        else:
            raise ValueError(op)


def child_main(tree: Path, scratch: Path) -> int:
    chan = _Stdout()
    tree = tree.resolve()
    sys.path[:0] = [str(tree), str(TESTS)]
    _block_network()
    package = package_at(tree)
    product = importlib.import_module(package)
    where = Path(product.__file__).resolve()
    if tree not in where.parents:
        chan.send({"done": True, "error": f"{package} imported from {where}, not from {tree}"})
        return 2
    server = ChildServer(tree, scratch)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req = json.loads(line)
        if req.get("op") == "quit":
            break
        try:
            server.handle(req, chan.send)
            chan.send({"done": True, "net": list(_NET_BLOCKED)})
        except Exception:  # noqa: BLE001 - reported to the parent, which stops the gate
            chan.send({"done": True, "error": traceback.format_exc()})
    return 0


# ====================================================================== the parent side
def og_tmp_root() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    root = Path(base) / "Temp" / "og" if base else Path(tempfile.gettempdir()) / "og"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, timeout=120)


def tree_for_ref(ref: str) -> Path:
    """The package of commit ``ref`` (``git archive``, extracted once to ``<og temp>\\diff_trees\\<sha>``)."""
    p = _git("rev-parse", "--verify", f"{ref}^{{commit}}")
    if p.returncode != 0:
        raise GateError(f"unknown ref {ref!r}: {p.stderr.decode('utf-8', 'replace').strip()}")
    sha = p.stdout.decode("ascii").strip()
    dest = og_tmp_root() / "diff_trees" / sha
    candidate = _git("cat-file", "-e", f"{sha}:{CURRENT_PACKAGE}/__init__.py")
    package = CURRENT_PACKAGE if candidate.returncode == 0 else ARCHIVE_PACKAGE
    if (dest / package / "__init__.py").is_file():
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    data = _git("archive", "--format=tar", sha, package)
    if data.returncode != 0:
        raise GateError(f"git archive {sha} failed: {data.stderr.decode('utf-8', 'replace').strip()}")
    tmp = Path(tempfile.mkdtemp(prefix=f"x{sha[:8]}_", dir=dest.parent))
    with tarfile.open(fileobj=io.BytesIO(data.stdout)) as tar:
        tar.extractall(tmp, filter="data")
    try:
        os.rename(tmp, dest)
    except OSError:                                  # another run extracted it meanwhile
        shutil.rmtree(tmp, ignore_errors=True)
        if not (dest / package / "__init__.py").is_file():
            raise
    return dest


def resolve_tree(x) -> Path:
    """A tree: a folder holding the product package (Path or str), else a git ref."""
    if isinstance(x, Path) or (isinstance(x, str) and (os.sep in x or "/" in x) and Path(x).exists()):
        p = Path(x).resolve()
        try:
            package_at(p)
        except ValueError as exc:
            raise GateError(str(exc)) from exc
        return p
    return tree_for_ref(str(x))


_FLIP = {ast.Lt: ("<", "<="), ast.LtE: ("<=", "<"), ast.Gt: (">", ">="), ast.GtE: (">=", ">"),
         ast.Eq: ("==", "!="), ast.NotEq: ("!=", "==")}


def comparison_sites(text: str, func: str, op: str) -> list:
    """The one-operator comparisons ``op`` inside function(s) ``func`` of a module's source, in source order."""
    sites = []
    for fn in ast.walk(ast.parse(text)):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name == func:
            for node in ast.walk(fn):
                if (isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in _FLIP
                        and _FLIP[type(node.ops[0])][0] == op):
                    sites.append(node)
    return sorted(sites, key=lambda n: (n.lineno, n.col_offset))


def make_mutant(dest: Path, rel: str, func: str, op: str, nth: int = 0, src: Optional[Path] = None,
                match: str = "") -> str:
    """Copy ``src``'s (default: the working tree's) product package to ``dest`` and flip the ``nth`` comparison ``op``
    (``<`` ``<=`` ``>`` ``>=`` ``==`` ``!=``; one-operator comparisons only, source order; ``match``: only those
    whose source text contains it) inside function ``func`` of ``rel`` (e.g. ``cozone/core/scheduler.py``).
    Returns a description of the flipped line."""
    src = Path(src or ROOT)
    package = package_at(src)
    shutil.copytree(src / package, dest / package, ignore=shutil.ignore_patterns("__pycache__"))
    path = dest / rel
    text = path.read_text("utf-8")
    sites = [n for n in comparison_sites(text, func, op) if match in (ast.get_source_segment(text, n) or "")]
    if nth >= len(sites):
        raise GateError(f"{rel}: {func} has {len(sites)} '{op}' comparison(s){f' with {match!r}' if match else ''}, "
                        f"no #{nth}")
    node = sites[nth]
    if node.left.end_lineno != node.comparators[0].lineno:
        raise GateError(f"{rel}:{node.lineno}: the comparison spans lines")
    lines = text.splitlines(keepends=True)
    line = lines[node.lineno - 1]
    raw = line.encode("utf-8")                        # (ast column offsets count UTF-8 bytes)
    a, b = node.left.end_col_offset, node.comparators[0].col_offset
    seg = raw[a:b].decode("utf-8")                    # the operator, maybe with the parentheses of an operand
    hits = list(re.finditer(r"(?<![<>=!])" + re.escape(op) + r"(?![<>=])", seg))
    if len(hits) != 1:
        raise GateError(f"{rel}:{node.lineno}: no single '{op}' between the operands ({seg!r})")
    m = hits[0]
    seg = seg[:m.start()] + _FLIP[type(node.ops[0])][1] + seg[m.end():]
    lines[node.lineno - 1] = (raw[:a] + seg.encode("utf-8") + raw[b:]).decode("utf-8")
    new = "".join(lines)
    compile(new, str(path), "exec")
    path.write_text(new, "utf-8")
    return f"{rel}:{node.lineno} {func}: {line.strip()}  ->  {lines[node.lineno - 1].strip()}"


def make_text_mutant(dest: Path, rel: str, old: str, new: str, src: Optional[Path] = None) -> str:
    """Copy ``src``'s (default: the working tree's) product package to ``dest`` with ``old`` replaced by ``new`` (once)
    in ``rel`` - e.g. a reworded message, to try an allowed category.  Returns the changed line."""
    src = Path(src or ROOT)
    package = package_at(src)
    shutil.copytree(src / package, dest / package, ignore=shutil.ignore_patterns("__pycache__"))
    path = dest / rel
    text = path.read_text("utf-8")
    if text.count(old) != 1:
        raise GateError(f"{rel}: {old!r} occurs {text.count(old)} times, not once")
    text = text.replace(old, new)
    path.write_text(text, "utf-8")
    return next(line.strip() for line in text.splitlines() if new in line)


def _child_env(scratch: Path) -> dict:
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTEST_CURRENT_TEST")}
    home = scratch / "home"
    for sub in (home / "AppData" / "Roaming", home / "AppData" / "Local", scratch / "appdata"):
        sub.mkdir(parents=True, exist_ok=True)
    env.update({"PYTHONHASHSEED": "0", "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1",
                "APPDATA": str(scratch / "appdata"), "USERPROFILE": str(home),
                "LOCALAPPDATA": str(home / "AppData" / "Local"), "QT_QPA_PLATFORM": "offscreen",
                "OG_VISITOR": "0", "OG_XHS_BROWSER": "0"})
    return env


class Server:
    """A child interpreter on one tree, driven through JSON lines."""

    def __init__(self, tree: Path, scratch: Path, tag: str):
        self.tree, self.tag = tree, tag
        scratch.mkdir(parents=True, exist_ok=True)
        self.errpath = scratch / "stderr.txt"
        self._err = open(self.errpath, "w", encoding="utf-8", errors="replace")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen([sys.executable, "-X", "utf8", str(THIS), "--serve", "--tree", str(tree),
                                      "--scratch", str(scratch)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=self._err, cwd=str(scratch), env=_child_env(scratch), text=True,
                                     encoding="utf-8", errors="replace", creationflags=flags)
        self.secs = 0.0

    def _tail(self) -> str:
        try:
            self._err.flush()
            return self.errpath.read_text("utf-8", errors="replace")[-3000:]
        except OSError:
            return ""

    def request(self, req: dict) -> list[dict]:
        try:
            self.proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()
        except OSError as e:
            raise GateError(f"{self.tag}: the child is gone ({e}); stderr:\n{self._tail()}") from None
        out = []
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise GateError(f"{self.tag}: the child ended (exit {self.proc.poll()}); stderr:\n{self._tail()}")
            msg = json.loads(line)
            if msg.get("done"):
                if msg.get("error"):
                    raise GateError(f"{self.tag} ({self.tree}): {msg['error']}")
                if msg.get("net"):
                    raise GateError(f"{self.tag}: the code under test tried the network: {msg['net'][:3]}")
                return out
            self.secs += float(msg.get("secs") or 0.0)
            out.append(msg)

    def close(self) -> None:
        try:
            if self.proc.poll() is None:
                self.proc.stdin.write('{"op": "quit"}\n')
                self.proc.stdin.flush()
                self.proc.wait(15)
        except (OSError, subprocess.TimeoutExpired, ValueError):
            pass
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(15)
        for f in (self.proc.stdin, self.proc.stdout):
            try:
                f.close()
            except OSError:
                pass
        self._err.close()


@dataclass
class Group:
    key: str
    ids: list = field(default_factory=list)
    example: str = ""


@dataclass
class Part:
    """One driver (one disk profile) of a gate run."""
    name: str
    driver: str
    cases: int = 0
    same: int = 0
    allowed: dict = field(default_factory=dict)        # category -> cases
    groups: dict = field(default_factory=dict)         # key -> Group (undeclared differences)
    unstable: list = field(default_factory=list)       # ids whose generated runs differ but whose replays do not
    secs_old: float = 0.0
    secs_new: float = 0.0
    wall: float = 0.0

    @property
    def undeclared(self) -> int:
        return sum(len(g.ids) for g in self.groups.values()) + len(self.unstable)


@dataclass
class Report:
    old: str
    new: str
    allow: tuple
    parts: list = field(default_factory=list)
    wall: float = 0.0
    sources: dict = field(default_factory=dict)

    @property
    def undeclared(self) -> int:
        return sum(p.undeclared for p in self.parts)

    @property
    def compared(self) -> int:
        return sum(p.cases for p in self.parts)

    @property
    def ok(self) -> bool:
        return self.undeclared == 0

    def text(self) -> str:
        out = [f"behaviour diff: old {self.old}", f"                new {self.new}",
               f"allowed categories: {', '.join(self.allow) or '(none)'}"]
        for p in self.parts:
            diff = p.cases - p.same
            allowed = ", ".join(f"{k} {n}" for k, n in sorted(p.allowed.items())) or "0"
            out.append(f"{p.name}: {p.cases} cases, {p.same} identical, {diff} differ (allowed: {allowed}; "
                       f"undeclared: {p.undeclared})  [wall {p.wall:.1f} s; child time old {p.secs_old:.1f} s, "
                       f"new {p.secs_new:.1f} s]")
            for g in sorted(p.groups.values(), key=lambda g: (-len(g.ids), g.key)):
                ids = ", ".join(str(i) for i in g.ids[:8]) + (" ..." if len(g.ids) > 8 else "")
                out.append(f"  [{g.key}] {len(g.ids)} case(s): {ids}")
                if g.example:
                    out.extend("    " + ln for ln in g.example.splitlines())
            if p.unstable:
                out.append(f"  [unstable] {len(p.unstable)} case(s) whose runs differed but whose replays did not "
                           f"(nondeterminism?): {p.unstable[:8]}")
        out.append(f"total: {self.compared} cases, {self.undeclared} undeclared difference(s) "
                   f"({'OK' if self.ok else 'FAIL'}) in {self.wall:.1f} s")
        return "\n".join(out)

    def summary(self) -> dict:
        return {"old": self.old, "new": self.new, "allow": list(self.allow), "ok": self.ok,
                "undeclared": self.undeclared, "compared": self.compared, "wall": round(self.wall, 1),
                "sources": self.sources,
                "parts": [{"name": p.name, "cases": p.cases, "same": p.same, "allowed": p.allowed,
                           "undeclared": p.undeclared, "unstable": p.unstable, "wall": round(p.wall, 1),
                           "secs_old": round(p.secs_old, 1), "secs_new": round(p.secs_new, 1),
                           "groups": {g.key: g.ids for g in p.groups.values()}} for p in self.parts]}


def parse_allow(value) -> tuple:
    if value is None:
        value = os.environ.get("OG_DIFF_ALLOW", "")
    names = [x.strip() for x in (value.split(",") if isinstance(value, str) else value) if str(x).strip()]
    unknown = [n for n in names if n not in CATEGORIES]
    if unknown:
        raise GateError(f"unknown allowed categories {unknown}; known: {sorted(CATEGORIES)}")
    return tuple(names)


def default_jobs() -> int:
    """Children per tree: env ``OG_DIFF_JOBS``, else a third of the CPUs (at most 8)."""
    try:
        n = int(os.environ.get("OG_DIFF_JOBS") or 0)
    except ValueError:
        n = 0
    return n if n > 0 else max(1, min(8, (os.cpu_count() or 2) // 3))


class _Pool:
    """``jobs`` servers per tree; work items go to whichever server of that tree is free."""

    def __init__(self, old: Path, new: Path, jobs: int, scratch: Path):
        self.trees = {"old": old, "new": new}
        self.servers = {side: [Server(tree, scratch / f"{side[0]}{k}", f"{side} #{k}") for k in range(jobs)]
                        for side, tree in self.trees.items()}

    def map(self, side: str, reqs: list) -> list:
        """Run requests on ``side``'s servers in parallel; returns their answers in request order."""
        res: list = [None] * len(reqs)
        q: queue.Queue = queue.Queue()
        for i, r in enumerate(reqs):
            q.put((i, r))
        errors: list = []

        def work(server: Server) -> None:
            while not errors:
                try:
                    i, r = q.get_nowait()
                except queue.Empty:
                    return
                try:
                    res[i] = server.request(r)
                except Exception as e:  # noqa: BLE001
                    errors.append(e)
        threads = [threading.Thread(target=work, args=(s,), daemon=True) for s in self.servers[side]]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if errors:
            raise errors[0]
        return res

    def both(self, reqs_old: list, reqs_new: list) -> tuple[list, list]:
        box: dict = {}

        def run(side, reqs):
            try:
                box[side] = self.map(side, reqs)
            except Exception as e:  # noqa: BLE001
                box[side + "_err"] = e
        threads = [threading.Thread(target=run, args=("old", reqs_old), daemon=True),
                   threading.Thread(target=run, args=("new", reqs_new), daemon=True)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        for side in ("old", "new"):
            if side + "_err" in box:
                raise box[side + "_err"]
        return box["old"], box["new"]

    def secs(self, side: str) -> float:
        return sum(s.secs for s in self.servers[side])

    def close(self) -> None:
        for servers in self.servers.values():
            for s in servers:
                s.close()


CLASSIFY_CHUNK = 2000          # differing cases replayed at a time (each replay holds the full records)


def _chunks(ids: list, n: int) -> list[list]:
    n = max(1, min(len(ids), n))
    size = -(-len(ids) // n)
    return [ids[i:i + size] for i in range(0, len(ids), size)] if ids else []


class Gate:
    def __init__(self, pool: _Pool, allow: tuple, shrink_secs: float, examples: int, log, max_groups: int = 6):
        self.pool, self.allow, self.shrink_secs, self.examples, self.log = pool, allow, shrink_secs, examples, log
        self.max_groups = max_groups                 # groups that get shrunk examples (the biggest first)

    def _say(self, text: str) -> None:
        if self.log is not None:
            self.log(text)

    # ------------------------------------------------------------ comparing
    def _replay(self, driver: str, items: list) -> tuple[dict, dict]:
        """Full records of ``items`` (``{"id", "case"}``) in both trees: (old by id, new by id)."""
        jobs = len(self.pool.servers["old"])
        reqs = [{"op": "replay", "driver": driver, "cases": chunk} for chunk in _chunks(items, jobs)]
        ro, rn = self.pool.both(reqs, reqs)
        return ({m["id"]: m for ans in ro for m in ans}, {m["id"]: m for ans in rn for m in ans})

    def _allowed(self, driver: str, case: dict, rec_old: dict, rec_new: dict) -> str:
        for name in self.allow:
            c = CATEGORIES[name]
            if c.driver == driver and c.test({"case": case, "rec": rec_old}, {"case": case, "rec": rec_new}):
                return name
        return ""

    def _key(self, driver: str, case: dict, ro: dict, rn: dict) -> str:
        if driver == "finish":
            kind = case["inputs"]["kind"] or "none"
            return f"{kind}/{','.join(changed_fields(ro, rn))}"
        i, a, b, fld = first_divergence(ro, rn)
        kind = _kind_of((a or b or {}).get("a")) if (a or b) else "end"
        return f"{kind}/{fld}"

    def run_part(self, name: str, driver: str, ids: list, profile: str = "") -> Part:
        part = Part(name, driver, cases=len(ids))
        t0 = time.monotonic()
        s_old, s_new = self.pool.secs("old"), self.pool.secs("new")
        jobs = len(self.pool.servers["old"])
        reqs = [{"op": "gen", "driver": driver, "profile": profile, "ids": chunk} for chunk in _chunks(ids, jobs * 4)]
        ro, rn = self.pool.both(reqs, reqs)
        h_old = {m["id"]: m["h"] for ans in ro for m in ans}
        h_new = {m["id"]: m["h"] for ans in rn for m in ans}
        differ = [i for i in ids if h_old[i] != h_new[i]]
        part.same = len(ids) - len(differ)
        if differ:
            self._classify(part, driver, differ, profile)
        part.wall = time.monotonic() - t0
        part.secs_old, part.secs_new = self.pool.secs("old") - s_old, self.pool.secs("new") - s_new
        self._say(f"{name}: {part.cases} cases, {len(differ)} differ, {part.undeclared} undeclared "
                  f"({part.wall:.1f} s)")
        return part

    def _classify(self, part: Part, driver: str, differ: list, profile: str) -> None:
        """The differing cases, CLASSIFY_CHUNK at a time: the old tree generates each again in full, both trees
        replay it.  Every case is classified while all of them are declared (v0.13: G4's categories differ in
        thousands of finish cases); once a chunk leaves an undeclared one the gate fails anyway, so the rest stays
        'unclassified'."""
        jobs = len(self.pool.servers["old"])
        cases: dict = {}
        done = 0
        while done < len(differ) and not part.groups:
            chunk = differ[done:done + CLASSIFY_CHUNK]
            reqs = [{"op": "gen", "driver": driver, "profile": profile, "ids": ids, "full": True}
                    for ids in _chunks(chunk, jobs)]
            got = {m["id"]: m["case"] for ans in self.pool.map("old", reqs) for m in ans}
            cases.update(got)
            items = [{"id": i, "case": got[i]} for i in chunk]
            full_old, full_new = self._replay(driver, items)
            for it in items:
                i = it["id"]
                ro, rn = full_old[i]["rec"], full_new[i]["rec"]
                if ro == rn:
                    part.unstable.append(i)
                    continue
                name = self._allowed(driver, it["case"], ro, rn)
                if name:
                    part.allowed[name] = part.allowed.get(name, 0) + 1
                    continue
                key = self._key(driver, it["case"], ro, rn)
                g = part.groups.setdefault(key, Group(key))
                g.ids.append(i)
            done += len(chunk)
        rest = differ[done:]
        if rest:
            g = part.groups.setdefault("unclassified", Group("unclassified"))
            g.ids.extend(rest)
        shown = [g for g in sorted(part.groups.values(), key=lambda g: (-len(g.ids), g.key)) if g.key != "unclassified"]
        for g in shown[:self.max_groups]:
            for i in g.ids[:max(0, self.examples)]:
                g.example += self._example(driver, cases[i], g.key) + "\n"

    # ------------------------------------------------------------ shrinking and showing a difference
    def _still(self, driver: str, case: dict) -> Optional[tuple]:
        fo, fn = self._replay(driver, [{"id": 0, "case": case}])
        ro, rn = fo[0]["rec"], fn[0]["rec"]
        if ro == rn or self._allowed(driver, case, ro, rn):
            return None
        return ro, rn

    def _shrink(self, driver: str, case: dict) -> tuple[dict, tuple]:
        deadline = time.monotonic() + self.shrink_secs
        found = self._still(driver, case)
        if found is None:
            return case, None
        if driver == "finish":
            c = dict(case["inputs"])
            for k, simple in FIN_SIMPLE.items():
                if time.monotonic() > deadline or c.get(k) == simple or (k == "text" and c["kind"] is None):
                    continue
                cand = dict(c, **{k: simple})
                cid = _combo_index(cand)
                if cid < 0:
                    continue
                got = self._still(driver, {"combo": cid, "inputs": cand})
                if got is not None:
                    c, found = cand, got
            return {"combo": _combo_index(c), "inputs": c}, found
        changed = True
        while changed and time.monotonic() < deadline:
            changed = False
            actions = list(case["actions"])
            size = max(1, len(actions) // 2)
            while size >= 1 and time.monotonic() < deadline:
                i = 0
                while i < len(actions) and time.monotonic() < deadline:
                    cand = actions[:i] + actions[i + size:]
                    got = self._still(driver, dict(case, actions=cand)) if cand else None
                    if got is not None:
                        actions, found, changed = cand, got, True
                    else:
                        i += size
                size //= 2
            case = dict(case, actions=actions)
            simpler = self.pool.servers["old"][0].request({"op": "simpler", "driver": driver, "case": case})
            for m in simpler:
                if time.monotonic() > deadline:
                    break
                cand = dict(case, cfg=m["cfg"])
                got = self._still(driver, cand)
                if got is not None:
                    case, found, changed = cand, got, True
                    break
        return case, found

    def _example(self, driver: str, case: dict, key: str) -> str:
        n0 = len(case.get("actions") or ())
        small, found = self._shrink(driver, case)
        if found is None:
            return "(the difference did not show again in a replay)"
        ro, rn = found
        shown = self.pool.servers["old"][0].request({"op": "show", "driver": driver, "case": small})[0]["text"]
        if driver == "finish":
            lines = [f"shrunk inputs: {shown}"]
            for k in changed_fields(ro, rn):
                path, x, y = where(ro.get(k), rn.get(k), k)
                lines += [f"  {path}:", f"    old: {_cut(x)}", f"    new: {_cut(y)}"]
            return "\n".join(lines)
        i, a, b, fld = first_divergence(ro, rn)
        lines = [f"shrunk to {len(small.get('actions') or ())} of {n0} actions"
                 + (f" (profile {case['profile']})" if case.get("profile") else "") + ":", *shown.splitlines()]
        act = (a or b or {}).get("a")
        lines.append(f"first divergence at step #{i} ({_kind_of(act) if act is not None else 'the end'}): {fld}")
        if a is None or b is None:
            lines += [f"  old violation: {ro.get('violation') or '-'}",
                      f"  new violation: {rn.get('violation') or '-'}"]
        else:
            path, x, y = where({k: v for k, v in a.items() if k != "a"}, {k: v for k, v in b.items() if k != "a"})
            lines += [f"  {path}:", f"    old: {_cut(x)}", f"    new: {_cut(y)}"]
        if ro.get("violation") != rn.get("violation"):
            lines += [f"  old end: {ro.get('violation') or 'no violation'}",
                      f"  new end: {rn.get('violation') or 'no violation'}"]
        return "\n".join(lines)


def _cut(x, n: int = 700) -> str:
    s = json.dumps(x, ensure_ascii=False)
    return s if len(s) <= n else s[:n] + " ..."


def where(a, b, path: str = "") -> tuple:
    """(path, old part, new part) of the first place where two JSON values differ, descending into lists / dicts
    while the parts are long (``runs[1].events[7]``)."""
    while a != b and len(json.dumps([a, b], ensure_ascii=False)) > 300:
        if isinstance(a, list) and isinstance(b, list):
            i = next((i for i, (x, y) in enumerate(zip(a, b, strict=False)) if x != y), None)
            if i is None:
                n = min(len(a), len(b))
                return f"{path}[{n}:]", a[n:], b[n:]
            a, b, path = a[i], b[i], f"{path}[{i}]"
        elif isinstance(a, dict) and isinstance(b, dict):
            k = next(k for k in [*a, *(k for k in b if k not in a)] if a.get(k) != b.get(k))
            a, b, path = a.get(k), b.get(k), f"{path}.{k}" if path else k
        else:
            break
    return path, a, b


def run_gate(old=None, new=None, drivers=DRIVERS, profiles=DISK_PROFILES, cases: Optional[int] = None, seed: int = 1,
             jobs: Optional[int] = None, allow=None, finish_cases: int = 0, shrink_secs: float = 60.0,
             examples: int = 1, max_groups: int = 6, log=print, scratch: Optional[Path] = None,
             keep: bool = False) -> Report:
    """Compare ``old`` and ``new`` (a package tree or a git ref; ``old`` default: env
    ``OG_DIFF_REF``, else the working tree; ``new`` default: the working tree) on ``drivers``; ``cases`` (default env
    ``OG_DIFF_CASES``, else 300) per disk profile and for the marker model from seed ``seed``; the finish probe runs
    every combination unless ``finish_cases``.  ``allow``: enabled categories (default env ``OG_DIFF_ALLOW``).
    ``examples`` shrunk examples (``shrink_secs`` each) for each of the ``max_groups`` biggest groups of a part."""
    t0 = time.monotonic()
    old = old if old is not None else (os.environ.get("OG_DIFF_REF") or ROOT)
    old_tree, new_tree = resolve_tree(old), resolve_tree(new if new is not None else ROOT)
    if cases is None:
        cases = int(os.environ.get("OG_DIFF_CASES") or DEFAULT_CASES)
    allow = parse_allow(allow)
    drivers = tuple(drivers)
    bad = [d for d in drivers if d not in DRIVERS] + [p for p in profiles if p not in DISK_PROFILES]
    if bad:
        raise GateError(f"unknown driver / profile {bad}")
    jobs = max(1, int(jobs or default_jobs()))
    own = scratch is None
    scratch = Path(scratch) if scratch is not None else Path(tempfile.mkdtemp(prefix="diff_", dir=og_tmp_root()))
    scratch.mkdir(parents=True, exist_ok=True)
    def manifest(tree):
        return {p.relative_to(tree).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted((tree / package_at(tree)).rglob('*.py'))}

    report = Report(old=str(old_tree), new=str(new_tree), allow=allow)
    report.sources = {'old_before': manifest(old_tree), 'new_before': manifest(new_tree),
                      'drivers': list(drivers), 'profiles': list(profiles), 'seed': seed,
                      'driver_sha256': hashlib.sha256(THIS.read_bytes()).hexdigest()}
    pool = _Pool(old_tree, new_tree, jobs, scratch)
    try:
        info_old = pool.servers["old"][0].request({"op": "info"})[0]
        info_new = pool.servers["new"][0].request({"op": "info"})[0]
        if log is not None:
            log(f"old: {info_old['package']}\nnew: {info_new['package']}\njobs: {jobs} per tree; allowed: "
                f"{', '.join(allow) or '(none)'}")
        gate = Gate(pool, allow, shrink_secs, examples, log, max_groups)
        ids = list(range(seed, seed + int(cases)))
        for d in drivers:
            if d == "disk":
                for p in profiles:
                    report.parts.append(gate.run_part(f"disk/{p}", "disk", ids, p))
            elif d == "marker":
                report.parts.append(gate.run_part("marker", "marker", ids))
            else:
                report.parts.append(gate.run_part("finish", "finish", finish_selection(finish_cases)))
    finally:
        pool.close()
        report.sources['old_after'] = manifest(old_tree)
        report.sources['new_after'] = manifest(new_tree)
        report.sources['changed'] = {
            side: changed_fields(report.sources[side + '_before'], report.sources[side + '_after'])
            for side in ('old', 'new')}
        if own and not keep:
            shutil.rmtree(scratch, ignore_errors=True)
    report.wall = time.monotonic() - t0
    return report


def main(argv: list) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--ref", default=None, help=f"old tree: a commit, this round {RELEASE_REF} (default env "
                                                "OG_DIFF_REF; none: the working tree)")
    ap.add_argument("--old-tree", default=None, help="old tree: a folder holding the product package")
    ap.add_argument("--new-tree", default=None, help="new tree: a package tree (default: the working tree)")
    ap.add_argument("--driver", default="all", help="disk, marker, finish or all (comma-separated)")
    ap.add_argument("--profiles", default=",".join(DISK_PROFILES), help="disk model profiles")
    ap.add_argument("--cases", type=int, default=None, help="cases per disk profile / for the marker model "
                                                            f"(default env OG_DIFF_CASES, else {DEFAULT_CASES})")
    ap.add_argument("--seed", type=int, default=1, help="first seed")
    ap.add_argument("--finish-cases", type=int, default=0, help="a fixed spread of N finish combinations (0 = all)")
    ap.add_argument("--jobs", type=int, default=None, help=f"children per tree (default {default_jobs()})")
    ap.add_argument("--allow", default=None, help="allowed categories (comma-separated; default env OG_DIFF_ALLOW)")
    ap.add_argument("--shrink-secs", type=float, default=60.0, help="seconds per shrunk example")
    ap.add_argument("--examples", type=int, default=1, help="shrunk examples per group")
    ap.add_argument("--json", default="", help="write the summary as JSON to this file")
    ap.add_argument("--keep", action="store_true", help="keep the scratch folder")
    ap.add_argument("--list-categories", action="store_true")
    ap.add_argument("--serve", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--tree", default="", help=argparse.SUPPRESS)
    ap.add_argument("--scratch", default="", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.serve:
        return child_main(Path(args.tree), Path(args.scratch))
    if args.list_categories:
        for c in sorted(CATEGORIES.values(), key=lambda c: c.name):
            print(f"{c.name} ({c.driver}): {c.doc}")
        return 0
    drivers = DRIVERS if args.driver == "all" else tuple(x.strip() for x in args.driver.split(",") if x.strip())
    old = args.old_tree or args.ref
    try:
        report = run_gate(old=Path(args.old_tree) if args.old_tree else old,
                          new=Path(args.new_tree) if args.new_tree else None, drivers=drivers,
                          profiles=tuple(x.strip() for x in args.profiles.split(",") if x.strip()), cases=args.cases,
                          seed=args.seed, jobs=args.jobs, allow=args.allow, finish_cases=args.finish_cases,
                          shrink_secs=args.shrink_secs, examples=args.examples, keep=args.keep)
    except GateError as e:
        print(f"behaviour_diff: {e}", file=sys.stderr)
        return 2
    print(report.text())
    if args.json:
        Path(args.json).write_text(json.dumps(report.summary(), ensure_ascii=False, indent=1), "utf-8")
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
