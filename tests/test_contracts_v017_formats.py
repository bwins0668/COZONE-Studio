"""v0.17 contract C9, the file formats: what this round's groups write next to the files of v0.16, which ignores all
of it.  No Qt here, so any test may import the helpers.

Helpers for the groups' own tests - each returns a list of problems, ``[]`` = in format:

* ``notices_problems(doc, now=None)``: notices.json, the notice history (written by the notice bar);
* ``waits_problems(doc, now=None)``: scheduler_state.json with the two keys of v0.17 (``rest_until``,
  ``pace_session``) next to v0.16's;
* ``bulk_schema_problems(db_path)``: the four tables of ``BulkQueue.ensure_v017_schema``.

Pinned here as well: settings.json gains no key this round; ui_state.ini gains at most four named keys; the names of
the side files (``<name>.bak``, ``<name>.bad``, ``<name>.bad-<time>``) and that none of them, nor notices.json, is ever
put into a diagnostics bundle.
"""
from __future__ import annotations

import re
import sqlite3
import time
from pathlib import Path

import pytest

from cozone.core import bulk_queue as BQ
from cozone.core import diagnostics, durable
from cozone.core import notify_policy as NP
from cozone.core import scheduler as S
from cozone.core import settings as SET

ROOT = Path(__file__).resolve().parents[1]
GUI = ROOT / "cozone" / "gui"
NUM = (int, float)

# ---------------------------------------------------------------------- what v0.16.0 has (written out: never derived)
V016_WAITS_KEYS = ("saved", "paused", "cooldown_until", "throttle", "throttle_raised", "soft_block")
V016_SCHEMA_ADDED = ("bulk_items.hold", "bulk_batches.hold", "bulk_platform_holds", "bulk_daily", "bulk_batch_platform")
V016_IMPORTANT = ("local:", "verify:", "update:", "platform:", "bulk:held", "bulk:breaker:")
SETTINGS_FIELDS_V016 = (
    "out_dir", "max_tasks", "limits", "sleep", "file_workers", "proxy", "use_system_proxy", "proxy_policy",
    "proxy_custom", "cookies", "default_max_items", "images", "videos", "watch_clipboard", "theme", "incremental",
    "stop_on_existing", "auto_retry", "restore_tasks", "captions", "check_updates", "chunks_per_file", "sub_auto_hours",
    "sub_last_auto_run", "minimize_to_tray", "tray_notify", "autostart", "window_enabled", "window_start", "window_end",
    "speed_limit_kb", "health_probe", "archive_days", "archive_keep", "quality_cap", "max_file_mb", "min_free_gb",
    "bt_dir", "bt_down_kb", "bt_up_kb", "bt_port", "bt_upnp", "bt_dht", "bt_pex", "bt_lsd", "bt_encryption",
    "bt_connections", "bt_meta_minutes", "bt_stall_minutes", "bt_pick_files", "bt_keep_awake", "bt_notice_ack",
    "yt_codec", "yt_pace", "my_platforms", "health_probe_scope", "paused_platforms", "ig_pacing", "bulk_pacing",
    "bulk_breaker", "bulk_resume_on_start", "auto_update_kernel", "last_seen_version")
UI_STATE_KEYS_V016 = frozenset({
    "window/geometry", "window/splitter", "window/verbose_log", "table/header", "table/header_ver", "log/height",
    "log/open", "filter/status", "filter/platforms", "filter/source", "bulk/geometry", "bulk/platforms",
    "library/geometry", "library/view", "library/sort", "library/export_dir", "library/export_tree",
    "library/userdata_dir", "viewer/geometry", "viewer/loop", "viewer/muted"})
# the only keys this round may add to ui_state.ini (each one a P1 item of one group)
UI_STATE_KEYS_V017 = frozenset({"window/migrated_v017", "settings/tab", "settings/geometry", "library/author"})
# v0.18 named view state and the one-time platform notice (test_contracts_v018_formats.py)
UI_STATE_KEYS_V018 = frozenset({"subs/geometry", "subs/header", "platform/geometry",
                                 "library/author_contains", "platforms/notified_v018"})
# the four tables of ensure_v017_schema: name -> [(column, declared type, NOT NULL, part of the primary key)]
V017_SCHEMA = {
    "bulk_runtime": [("platform", "TEXT", True, True), ("last_start", "REAL", True, False),
                     ("gap", "REAL", True, False)],
    "bulk_streak": [("batch_id", "TEXT", True, True), ("platform", "TEXT", True, True),
                    ("refusal", "TEXT", True, False), ("n", "INTEGER", True, False)],
    "bulk_told": [("batch_id", "TEXT", True, True), ("at", "REAL", True, False)],
    "bulk_ops": [("batch_id", "TEXT", True, True), ("op", "TEXT", True, False), ("cursor", "INTEGER", True, False),
                 ("started", "REAL", True, False)],
}
V017_CASCADE = ("bulk_streak", "bulk_told", "bulk_ops")     # their rows go with their batch


def _history_cap() -> int:
    """``HISTORY`` of gui/notice_bar.py, read from its source (this module imports no Qt)."""
    m = re.search(r"^HISTORY = (\d+)\s*$", (GUI / "notice_bar.py").read_text("utf-8"), re.M)
    assert m, "gui/notice_bar.py no longer says HISTORY = <n>"
    return int(m.group(1))


# ====================================================================== the helpers
def notices_problems(doc, now: float | None = None) -> list[str]:
    """What is wrong with ``doc`` as the content of notices.json: ``{"v": 1, "seen": time, "entries": [{"t", "title",
    "text", "level", "key", "count"}, ...]}`` - at most ``notice_bar.HISTORY`` entries, each with exactly these keys;
    with ``now`` also: no entry older than ``NOTICES_KEEP_DAYS`` days, none from the future."""
    if not isinstance(doc, dict):
        return [f"not an object: {type(doc).__name__}"]
    out: list[str] = []
    if doc.get("v") != NP.NOTICES_VERSION or isinstance(doc.get("v"), bool):
        out.append(f"v is {doc.get('v')!r}, not {NP.NOTICES_VERSION}")
    if not isinstance(doc.get("seen"), NUM) or isinstance(doc.get("seen"), bool) or doc["seen"] < 0:
        out.append(f"seen is {doc.get('seen')!r}, not a time")
    if set(doc) - {"v", "seen", "entries"}:
        out.append(f"unknown keys {sorted(set(doc) - {'v', 'seen', 'entries'})}")
    entries = doc.get("entries")
    if not isinstance(entries, list):
        return out + [f"entries is {type(entries).__name__}, not a list"]
    if len(entries) > _history_cap():
        out.append(f"{len(entries)} entries, more than HISTORY = {_history_cap()}")
    for i, e in enumerate(entries):
        if not isinstance(e, dict):
            out.append(f"entries[{i}] is {type(e).__name__}, not an object")
            continue
        if tuple(sorted(e)) != tuple(sorted(NP.NOTICE_ENTRY_KEYS)):
            out.append(f"entries[{i}] has the keys {sorted(e)}, not {sorted(NP.NOTICE_ENTRY_KEYS)}")
            continue
        if not isinstance(e["t"], NUM) or isinstance(e["t"], bool):
            out.append(f"entries[{i}].t is {e['t']!r}, not a time")
        elif now is not None and not -5.0 <= now - e["t"] <= NP.NOTICES_KEEP_DAYS * 86400.0:
            out.append(f"entries[{i}].t is {now - e['t']:.0f} s before now: older than {NP.NOTICES_KEEP_DAYS} days, "
                       "or in the future")
        for k in ("title", "text", "level", "key"):
            if not isinstance(e[k], str):
                out.append(f"entries[{i}].{k} is {type(e[k]).__name__}, not text")
        if isinstance(e["text"], str) and not e["text"].strip():
            out.append(f"entries[{i}].text is empty")
        if not isinstance(e["count"], int) or isinstance(e["count"], bool) or e["count"] < 1:
            out.append(f"entries[{i}].count is {e['count']!r}, not a count from 1")
    return out


def waits_problems(doc, now: float | None = None) -> list[str]:
    """What is wrong with ``doc`` as scheduler_state.json (``Scheduler.export_waits``): v0.16's six keys, and - only
    when present - ``rest_until`` ``{platform: time}`` and ``pace_session`` ``{platform: {"since", "last_end"}}`` in
    exactly that shape.  With ``now`` (the scheduler's clock) also what may be saved at all: only rests that are not
    over, only sessions that ended within ``SOFT_BLOCK_KEEP``."""
    if not isinstance(doc, dict):
        return [f"not an object: {type(doc).__name__}"]
    out = [f"v0.16's key {k!r} is missing" for k in V016_WAITS_KEYS if k not in doc]
    extra = set(doc) - set(V016_WAITS_KEYS) - set(S.WAITS_V017_KEYS)
    if extra:
        out.append(f"unknown keys {sorted(extra)}")
    rests = doc.get("rest_until", {})
    if not isinstance(rests, dict):
        out.append(f"rest_until is {type(rests).__name__}, not an object")
        rests = {}
    for p, t in rests.items():
        if not isinstance(p, str) or not isinstance(t, NUM) or isinstance(t, bool):
            out.append(f"rest_until[{p!r}] = {t!r}: not platform -> time")
        elif now is not None and t <= now:
            out.append(f"rest_until[{p!r}] is over already: only rests that still run are saved")
    sessions = doc.get("pace_session", {})
    if not isinstance(sessions, dict):
        out.append(f"pace_session is {type(sessions).__name__}, not an object")
        sessions = {}
    for p, v in sessions.items():
        ok = (isinstance(p, str) and isinstance(v, dict) and set(v) == {"since", "last_end"}
              and all(isinstance(x, NUM) and not isinstance(x, bool) for x in v.values()))
        if not ok:
            out.append(f"pace_session[{p!r}] = {v!r}: not platform -> {{'since', 'last_end'}}")
        elif v["since"] > v["last_end"]:
            out.append(f"pace_session[{p!r}]: since is after last_end")
        elif now is not None and not 0.0 <= now - v["last_end"] < S.SOFT_BLOCK_KEEP:
            out.append(f"pace_session[{p!r}] ended {now - v['last_end']:.0f} s ago: outside SOFT_BLOCK_KEEP")
    return out


def bulk_schema_problems(db_path) -> list[str]:
    """What is wrong with the v0.17 tables of the bulk queue database ``db_path`` (``V017_SCHEMA``): a missing table,
    other columns / types / primary key, a ``bulk_ops.op`` that takes anything, rows that would outlive their batch."""
    out: list[str] = []
    conn = sqlite3.connect(str(db_path))
    try:
        sql = {r[0]: r[1] or "" for r in conn.execute("SELECT name, sql FROM sqlite_master WHERE type='table'")}
        for table, want in V017_SCHEMA.items():
            if table not in sql:
                out.append(f"table {table} is missing")
                continue
            got = [(r[1], str(r[2]).upper(), bool(r[3]), bool(r[5]))
                   for r in conn.execute(f"PRAGMA table_info({table})")]
            if got != want:
                out.append(f"{table}: columns {got}, not {want}")
            fks = [(r[2], r[3], r[4], str(r[6]).upper()) for r in conn.execute(f"PRAGMA foreign_key_list({table})")]
            want_fk = [("bulk_batches", "batch_id", "id", "CASCADE")] if table in V017_CASCADE else []
            if fks != want_fk:
                out.append(f"{table}: foreign keys {fks}, not {want_fk}")
        ops = re.search(r"CHECK\s*\(\s*op\s+IN\s*\(([^)]*)\)", sql.get("bulk_ops", ""), re.I)
        named = tuple(x.strip().strip("'") for x in ops.group(1).split(",")) if ops else ()
        if "bulk_ops" in sql and named != BQ.BULK_OPS:
            out.append(f"bulk_ops.op takes {named or 'anything'}, not exactly {BQ.BULK_OPS}")
    finally:
        conn.close()
    return out


# ====================================================================== notices.json
def _entry(t: float, text: str = "已添加 3 个任务", **more) -> dict:
    return {"t": t, "title": "", "text": text, "level": "info", "key": "", "count": 1, **more}


def test_the_notice_history_file_is_named_and_shaped_by_the_contract(fresh_appdata):
    assert (NP.NOTICES_FILE, NP.NOTICES_VERSION, NP.NOTICES_KEEP_DAYS, NP.NOTICES_WRITE_GAP_S) == (
        "notices.json", 1, 14, 2.0)
    assert NP.NOTICE_ENTRY_KEYS == ("t", "title", "text", "level", "key", "count")
    assert NP.notices_file() == SET.app_dir() / "notices.json"
    assert _history_cap() == 20, "HISTORY stays 20: the history's tests and the soak's object bound count on it"
    assert diagnostics.never_bundled(NP.notices_file()), "its texts name authors: never in a bundle"
    # the important prefixes of v0.16 stay as they are; this round may append 'run:' (the run summary)
    assert NP.IMPORTANT_KEY_PREFIXES[:len(V016_IMPORTANT)] == V016_IMPORTANT
    assert set(NP.IMPORTANT_KEY_PREFIXES[len(V016_IMPORTANT):]) <= {"run:"}


def test_notices_problems_takes_the_format_and_names_what_is_off():
    now = time.time()
    good = {"v": 1, "seen": now - 60, "entries": [
        _entry(now - 3600, "Instagram 冷却至 04:32", key="cool:instagram", level="warn", count=2),
        _entry(now - 30, "本次下载完成：28 个任务", key="run:summary")]}
    assert notices_problems(good, now) == [] and notices_problems(good) == []
    assert notices_problems({"v": 1, "seen": 0, "entries": []}, now) == []
    assert notices_problems([], now) and notices_problems(None)

    def bad(change) -> list:
        doc = {"v": 1, "seen": now, "entries": [_entry(now - 5)]}
        change(doc)
        return notices_problems(doc, now)

    assert bad(lambda d: d.update(v=2)) and bad(lambda d: d.update(v=True)) and bad(lambda d: d.pop("seen"))
    assert bad(lambda d: d.update(entries={})) and bad(lambda d: d.update(more=1))
    assert bad(lambda d: d["entries"][0].pop("key")), "every entry has all six keys"
    assert bad(lambda d: d["entries"][0].update(counted=True)), "and no other"
    assert bad(lambda d: d["entries"][0].update(count=0)) and bad(lambda d: d["entries"][0].update(t="04:10"))
    assert bad(lambda d: d["entries"][0].update(text=" ")) and bad(lambda d: d["entries"][0].update(level=None))
    assert bad(lambda d: d["entries"].extend(_entry(now - i) for i in range(20))), "21 entries: over HISTORY"
    assert bad(lambda d: d["entries"][0].update(t=now - 15 * 86400)), "older than 14 days is not kept"
    assert bad(lambda d: d["entries"][0].update(t=now + 3600)), "nothing from the future"
    old = {"v": 1, "seen": 0, "entries": [_entry(now - 15 * 86400)]}
    assert notices_problems(old) == [], "without a clock only the shape is judged"


# ====================================================================== scheduler_state.json
def test_waits_problems_takes_v016s_state_and_the_two_new_keys():
    assert S.WAITS_V017_KEYS == ("rest_until", "pace_session")
    sched = S.Scheduler(lambda: (0, {}), lambda st: None)
    try:
        out = sched.export_waits()
        now = sched.clock()
        assert waits_problems(out, now) == [] and set(V016_WAITS_KEYS) <= set(out)
        ok = dict(out, rest_until={"instagram": now + 90.0},
                  pace_session={"instagram": {"since": now - 3600.0, "last_end": now - 20.0}})
        assert waits_problems(ok, now) == [] and waits_problems(ok) == []
        sched.import_waits(ok)                      # (and a scheduler that does not read them yet takes the file)
    finally:
        sched.shutdown()
    assert waits_problems({"saved": now}) and waits_problems([]) and waits_problems(dict(ok, more=1))
    assert waits_problems(dict(ok, rest_until=[])) and waits_problems(dict(ok, rest_until={"instagram": "soon"}))
    assert waits_problems(dict(ok, rest_until={"instagram": now - 1.0}), now), "a rest that is over is not saved"
    assert waits_problems(dict(ok, pace_session={"instagram": {"since": now, "last": now}})), "the key is last_end"
    assert waits_problems(dict(ok, pace_session={"instagram": {"since": now, "last_end": now - 5}}))
    stale = {"instagram": {"since": now - S.SOFT_BLOCK_KEEP - 7200, "last_end": now - S.SOFT_BLOCK_KEEP - 60}}
    assert waits_problems(dict(ok, pace_session=stale), now) and waits_problems(dict(ok, pace_session=stale)) == []


# ====================================================================== bulk_queue.db
def _queue(og_tmp) -> tuple:
    q = BQ.BulkQueue(og_tmp / "q.sqlite3")
    batch = q.import_text("https://x.com/a/status/1\nhttps://x.com/a/status/2\nhttps://x.com/a/status/3\n",
                          {"platforms": {}})
    assert batch["status"] == "ready"
    return q, batch["id"]


def test_ensure_v017_schema_adds_four_tables_and_leaves_v016s_report_alone(og_tmp):
    q, batch = _queue(og_tmp)
    assert BQ.V017_TABLES == ("bulk_runtime", "bulk_streak", "bulk_told", "bulk_ops") == tuple(V017_SCHEMA)
    assert BQ.BULK_OPS == ("cancel", "delete", "retry") and BQ.OP_CHUNK_ROWS == 5000
    assert q.schema_v017() == dict.fromkeys(BQ.V017_TABLES, False)
    assert len(bulk_schema_problems(q.path)) == 4, "a v0.16 database has none of them"
    assert q.ensure_v016_schema() == V016_SCHEMA_ADDED, "what v0.16's step reports is pinned by its own pin"
    assert q.ensure_v017_schema() == BQ.V017_TABLES
    assert q.ensure_v017_schema() == () and q.ensure_v016_schema() == ()
    assert q.schema_v017() == dict.fromkeys(BQ.V017_TABLES, True) and all(q.schema_v016().values())
    assert bulk_schema_problems(q.path) == []
    # the operations of v0.16 go on as before, on the same rows
    items = q.claim(10)
    assert len(items) == 3 and q.settle(items[0].id, "done") and q.release(items[1].id) and q.release(items[2].id)
    assert (q.counts()["done"], q.counts()["pending"]) == (1, 2)
    # in the other order (a database v0.15 made, opened by v0.17 first) the result is the same
    q2 = BQ.BulkQueue(og_tmp / "q2.sqlite3")
    assert q2.ensure_v017_schema() == BQ.V017_TABLES and q2.ensure_v016_schema() == V016_SCHEMA_ADDED
    assert bulk_schema_problems(q2.path) == []


def test_the_new_tables_take_what_the_contract_says_and_go_with_their_batch(og_tmp):
    q, batch = _queue(og_tmp)
    q.ensure_v016_schema()
    q.ensure_v017_schema()
    now = time.time()
    with q._connection() as conn:
        conn.execute("INSERT INTO bulk_runtime(platform, last_start, gap) VALUES ('instagram', ?, 31.5)", (now,))
        conn.execute("INSERT INTO bulk_streak(batch_id, platform, refusal, n) VALUES (?, 'instagram', 'need_login', 4)",
                     (batch,))
        conn.execute("INSERT INTO bulk_told(batch_id, at) VALUES (?, ?)", (batch, now))
        conn.execute("INSERT INTO bulk_ops(batch_id, op, cursor, started) VALUES (?, 'cancel', 2, ?)", (batch, now))
    for op in BQ.BULK_OPS:
        with q._connection() as conn:
            conn.execute("UPDATE bulk_ops SET op=? WHERE batch_id=?", (op, batch))
    with pytest.raises(sqlite3.IntegrityError):
        with q._connection() as conn:
            conn.execute("UPDATE bulk_ops SET op='purge' WHERE batch_id=?", (batch,))
    with pytest.raises(sqlite3.IntegrityError):         # (one unfinished operation per batch)
        with q._connection() as conn:
            conn.execute("INSERT INTO bulk_ops(batch_id, op, cursor, started) VALUES (?, 'retry', 0, ?)", (batch, now))
    with pytest.raises(sqlite3.IntegrityError):         # (no row for a batch that does not exist)
        with q._connection() as conn:
            conn.execute("INSERT INTO bulk_told(batch_id, at) VALUES ('no-such-batch', ?)", (now,))
    # a batch that goes - by this version or by v0.16's own delete_batch - takes its rows along; the platform's
    # pacing stays (it belongs to no batch)
    assert q.cancel_batch(batch) == [] and q.delete_batch(batch) is True
    with q._connection() as conn:
        left = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in BQ.V017_TABLES}
    assert left == {"bulk_runtime": 1, "bulk_streak": 0, "bulk_told": 0, "bulk_ops": 0}


# ====================================================================== settings.json, ui_state.ini, the side files
def test_settings_json_gains_no_key_this_round():
    """New state lives in side files, new tables of the bulk database or ui_state.ini: a roll-back to v0.16 then has
    nothing in settings.json it does not know (the per-platform tables only gain the new platforms' entries)."""
    from tests.tools.v019_settings_rules import legacy_document, legacy_fields
    assert legacy_fields(SET.Settings.__dataclass_fields__) == SETTINGS_FIELDS_V016
    s = SET.Settings()
    saved = set(legacy_document(SET.asdict(s)))
    assert saved == set(SETTINGS_FIELDS_V016) and not {"load_recovered", "read_only", "load_errors"} & saved


def test_ui_state_ini_gains_only_the_four_named_keys():
    """Every key a window reads or writes in ui_state.ini (a string literal handed to QSettings) is one v0.16 had or
    one of the four this round allows."""
    pattern = re.compile(r"\.(?:value|setValue|remove|contains)\(\s*f?\"([a-z_]+/[A-Za-z0-9_.{}]+)\"")
    used: dict[str, set] = {}
    for f in sorted(GUI.glob("*.py")):
        for key in pattern.findall(f.read_text("utf-8")):
            used.setdefault(key, set()).add(f.name)
    assert UI_STATE_KEYS_V016 <= set(used), sorted(UI_STATE_KEYS_V016 - set(used))
    new = {k: sorted(v) for k, v in used.items()
           if k not in UI_STATE_KEYS_V016 | UI_STATE_KEYS_V017 | UI_STATE_KEYS_V018}
    assert new == {}, f"ui_state.ini keys the contract does not name: {new}"


def test_the_side_files_have_the_contracts_names_and_never_enter_a_bundle(og_tmp):
    for name in ("settings.json", "tasks.json", "login_guard.json"):
        f = og_tmp / name
        assert durable.bak_path(f) == og_tmp / (name + ".bak")
        f.write_text("{broken", "utf-8")
        first = durable.set_aside(f)
        f.write_text("{broken again", "utf-8")
        second = durable.set_aside(f)
        assert first == og_tmp / (name + ".bad"), "the first one keeps v0.16's name"
        assert re.fullmatch(re.escape(name) + r"\.bad-\d{8}-\d{6}(-\d)?", second.name), second.name
        for side in (durable.bak_path(f), first, second, durable.tmp_path(f)):
            assert side.name.startswith(name + ".")
        assert all(diagnostics.never_bundled(p) for p in (durable.bak_path(f), first, second))
