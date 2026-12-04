"""v0.18 contract C8, the file formats: what this round writes next to the files of v0.17, which ignores all of it.  No
Qt here, so any test may import the helpers.

Helpers for the groups' own tests - each returns a list of problems, ``[]`` = in format:

* ``waits_problems_v018(doc, now=None)``: scheduler_state.json - v0.17's format (``waits_problems``) plus the top-level
  key ``site_cooldown`` (``scheduler.SITE_COOLDOWN_KEY``): ``{registrable domain: wall-clock end}``, written only when
  a site cools down, and with ``now`` only cooldowns that still run; ``cooldown_until`` never has a ``'sites:'`` key
  (v0.16 / v0.17 take every key of it over);
* ``bulk_schema_v018_problems(db_path)``: the column ``bulk_items.site`` and the partial index of
  ``BulkQueue.ensure_v018_schema``; only 「其他网站」 rows have a site, and it is a registrable domain;
* ``manifest_problems(doc, row=None)``: one ``bulk_queue_sources\\<batch id>.json`` (``BulkQueue.sources_manifest``);
  with the batch's row of bulk_batches also that it says what the row says.

Normal settings retain their keys; unconfirmed default recovery alone adds settings_reset_pending.
UI state names subscription/platform geometry, author matching and the one-time notice explicitly.
The task-review sidecar and additive batch import/operation metadata have exact schema tests; no bulk status is new.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import time

import pytest

from cozone.core import bulk_queue as BQ
from cozone.core import durable
from cozone.core import scheduler as S
from cozone.core import settings as SET
from cozone.core import sites
from tests.test_contracts_v017_formats import (GUI, NUM, SETTINGS_FIELDS_V016, UI_STATE_KEYS_V016, UI_STATE_KEYS_V017,
                                               UI_STATE_KEYS_V018, V016_SCHEMA_ADDED, bulk_schema_problems,
                                               waits_problems)

# ---------------------------------------------------------------------- what v0.18 adds (written out: never derived)
V018_SCHEMA_ADDED = ("bulk_items.site", "bulk_items_site")
V018_INDEX_COLUMNS = ("batch_id", "platform", "site", "status")
V018_OP_COLUMNS = (("batch_id", "TEXT", True, True, None), ("op", "TEXT", True, False, None),
                   ("cursor", "INTEGER", True, False, "0"), ("started", "REAL", True, False, None),
                   ("batch_updated", "REAL", True, False, "0"))
V018_BATCH_METADATA = (("invalid_reasons", "TEXT", True, False, "'{}'"),
                      ("undecided", "INTEGER", True, False, "0"))
MANIFEST_KEYS = ("v", "name", "kind", "source_path", "size", "mtime_ns", "encoding", "template", "created")
SOURCE_KINDS = ("text", "txt", "csv")            # bulk_batches.source_kind: a paste, a .txt / .csv file
ITEM_STATUSES_V017 = ("pending", "claimed", "done", "failed", "canceled")


# ====================================================================== the helpers
def _domain_problem(key) -> str:
    """'' when ``key`` names a site as site_cooldown keeps it: a registrable domain, nothing more."""
    if not isinstance(key, str) or not key:
        return f"{key!r} is no domain"
    if key.startswith(sites.RATE_KEY_PREFIX):
        return f"{key!r} carries the rate key's 'sites:' prefix: the key is the domain itself"
    if "/" in key or any(c.isspace() for c in key) or key != sites.registrable_domain(key):
        return f"{key!r} is not a registrable domain (that would be {sites.registrable_domain(key)!r})"
    return ""


def waits_problems_v018(doc, now: float | None = None) -> list[str]:
    """What is wrong with ``doc`` as scheduler_state.json of v0.18: v0.17's format (``waits_problems``), and - only when
    present - ``site_cooldown`` as ``{registrable domain: wall-clock end}`` with at least one entry; with ``now`` (the
    scheduler's clock) also that every one of them still runs.  ``cooldown_until`` never has a ``'sites:'`` key."""
    if not isinstance(doc, dict):
        return [f"not an object: {type(doc).__name__}"]
    out = waits_problems({k: v for k, v in doc.items() if k != S.SITE_COOLDOWN_KEY}, now)
    cool = doc.get("cooldown_until")
    if isinstance(cool, dict):
        out += [f"cooldown_until[{p!r}]: a site's cooldown belongs in {S.SITE_COOLDOWN_KEY}" for p in cool
                if isinstance(p, str) and p.startswith(sites.RATE_KEY_PREFIX)]
    if S.SITE_COOLDOWN_KEY not in doc:
        return out
    sc = doc[S.SITE_COOLDOWN_KEY]
    if not isinstance(sc, dict):
        return out + [f"{S.SITE_COOLDOWN_KEY} is {type(sc).__name__}, not an object"]
    if not sc:
        out.append(f"{S.SITE_COOLDOWN_KEY} is empty: the key is only written when a site cools down")
    for site, t in sc.items():
        why = _domain_problem(site)
        if why:
            out.append(f"{S.SITE_COOLDOWN_KEY}: {why}")
        elif not isinstance(t, NUM) or isinstance(t, bool) or not math.isfinite(t):
            out.append(f"{S.SITE_COOLDOWN_KEY}[{site!r}] = {t!r}: not a time")
        elif now is not None and t <= now:
            out.append(f"{S.SITE_COOLDOWN_KEY}[{site!r}] is over already: only cooldowns that still run are saved")
    return out


def bulk_schema_v018_problems(db_path) -> list[str]:
    """What is wrong with the v0.18 part of the bulk queue database ``db_path``: the column ``bulk_items.site`` (TEXT,
    NULL allowed, no default), the partial index ``V018_INDEX`` (batch_id, platform, site, status) of the rows with a
    site; a site on a row that is not 「其他网站」's, or one that is no registrable domain."""
    out: list[str] = []
    conn = sqlite3.connect(str(db_path))
    try:
        cols = {r[1]: r for r in conn.execute("PRAGMA table_info(bulk_items)")}
        site = cols.get("site")
        if site is None:
            out.append("bulk_items.site is missing")
        elif (str(site[2]).upper(), bool(site[3]), site[4], bool(site[5])) != ("TEXT", False, None, False):
            out.append(f"bulk_items.site is {site[2]!r} notnull={site[3]} default={site[4]!r} pk={site[5]}, not a "
                       "plain TEXT column that may be NULL")
        idx = conn.execute("SELECT tbl_name, sql FROM sqlite_master WHERE type='index' AND name=?",
                           (BQ.V018_INDEX,)).fetchone()
        if idx is None:
            out.append(f"index {BQ.V018_INDEX} is missing")
        else:
            got = tuple(r[2] for r in conn.execute(f"PRAGMA index_info({BQ.V018_INDEX})"))
            if idx[0] != "bulk_items" or got != V018_INDEX_COLUMNS:
                out.append(f"{BQ.V018_INDEX} is on {idx[0]}{got}, not bulk_items{V018_INDEX_COLUMNS}")
            where = " ".join(str(idx[1] or "").split()).upper()
            if not where.endswith("WHERE SITE IS NOT NULL"):
                out.append(f"{BQ.V018_INDEX} is not partial (WHERE site IS NOT NULL): {idx[1]}")
            if site is not None:
                n = conn.execute("SELECT COUNT(*) FROM bulk_items WHERE site IS NOT NULL AND platform<>?",
                                 (sites.SITES,)).fetchone()[0]
                if n:
                    out.append(f"{n} rows that are not 「其他网站」's have a site")
                for (value,) in conn.execute("SELECT DISTINCT site FROM bulk_items WHERE site IS NOT NULL"):
                    why = _domain_problem(value)
                    if why:
                        out.append(f"bulk_items.site: {why}")
    finally:
        conn.close()
    return out


def manifest_problems(doc, row: dict | None = None) -> list[str]:
    """What is wrong with ``doc`` as one batch manifest (``bulk_queue_sources\\<batch id>.json``): exactly the keys
    ``SOURCES_MANIFEST_KEYS`` - ``v`` (``SOURCES_MANIFEST_VERSION``), ``name``, ``kind`` (text / txt / csv),
    ``source_path``, ``size`` and ``mtime_ns`` (the source file's, whole numbers), ``encoding``, ``template`` (the
    batch's template as an object), ``created`` (wall clock).  With ``row`` (the batch's row of bulk_batches, as a
    dict) also that each value is the row's."""
    if not isinstance(doc, dict):
        return [f"not an object: {type(doc).__name__}"]
    if tuple(sorted(doc)) != tuple(sorted(MANIFEST_KEYS)):
        return [f"the keys are {sorted(doc)}, not {sorted(MANIFEST_KEYS)}"]
    out: list[str] = []
    if doc["v"] != BQ.SOURCES_MANIFEST_VERSION or isinstance(doc["v"], bool):
        out.append(f"v is {doc['v']!r}, not {BQ.SOURCES_MANIFEST_VERSION}")
    for k in ("name", "source_path", "encoding"):
        if not isinstance(doc[k], str) or not doc[k].strip():
            out.append(f"{k} is {doc[k]!r}, not a non-empty text")
    if doc["kind"] not in SOURCE_KINDS:
        out.append(f"kind is {doc['kind']!r}, not one of {SOURCE_KINDS}")
    for k in ("size", "mtime_ns"):
        if not isinstance(doc[k], int) or isinstance(doc[k], bool) or doc[k] < 0:
            out.append(f"{k} is {doc[k]!r}, not a whole number from 0")
    if not isinstance(doc["template"], dict):
        out.append(f"template is {type(doc['template']).__name__}, not an object")
    created = doc["created"]
    if not isinstance(created, NUM) or isinstance(created, bool) or not math.isfinite(created) or created <= 0:
        out.append(f"created is {created!r}, not a time")
    if row is not None and not out:
        want = {"name": row["name"], "kind": row["source_kind"], "source_path": row["source_path"],
                "size": row["source_size"], "mtime_ns": row["source_mtime_ns"], "encoding": row["encoding"],
                "template": json.loads(row["template"]), "created": row["created_at"]}
        out += [f"{k} is {doc[k]!r}, the batch says {v!r}" for k, v in want.items() if doc[k] != v]
    return out


def manifest_of(row: dict) -> dict:
    """The manifest a batch row gives (what the bulk group writes; for the tests)."""
    return {"v": BQ.SOURCES_MANIFEST_VERSION, "name": row["name"], "kind": row["source_kind"],
            "source_path": row["source_path"], "size": row["source_size"], "mtime_ns": row["source_mtime_ns"],
            "encoding": row["encoding"], "template": json.loads(row["template"]), "created": row["created_at"]}


# ====================================================================== scheduler_state.json
def test_the_site_cooldown_key_is_new_and_only_written_when_a_site_cools_down():
    assert S.SITE_COOLDOWN_KEY == "site_cooldown"
    assert S.SITE_COOLDOWN_KEY not in S.WAITS_V017_KEYS, "a key of its own next to v0.17's"
    sched = S.Scheduler(lambda: (0, {}), lambda st: None)
    try:
        out = sched.export_waits()
        now = sched.clock()
    finally:
        sched.shutdown()
    assert S.SITE_COOLDOWN_KEY not in out, "no site cools down: no key (the exact v0.17 file)"
    assert waits_problems_v018(out, now) == [] and waits_problems(out, now) == []


def test_waits_problems_v018_takes_the_format_and_names_what_is_off():
    now = time.time()
    base = {"saved": now, "paused": False, "cooldown_until": {"instagram": now + 600.0}, "throttle": {},
            "throttle_raised": {}, "soft_block": {}}
    good = dict(base, site_cooldown={"tumblr.com": now + 900.0, "example.co.jp": now + 60})
    assert waits_problems_v018(good, now) == [] and waits_problems_v018(good) == []
    assert waits_problems_v018(base, now) == [], "v0.17's file is a v0.18 file"
    assert waits_problems(good, now), "v0.17's checker does not know the key (v0.17 itself ignores it)"
    assert waits_problems_v018([]) and waits_problems_v018(None)

    def bad(**change) -> list:
        return waits_problems_v018(dict(good, **change), now)

    assert bad(site_cooldown={}), "an empty site_cooldown is never written"
    assert bad(site_cooldown=[]) and bad(site_cooldown="tumblr.com")
    for key in ("sites:tumblr.com", "www.tumblr.com", "staff.tumblr.com", "https://tumblr.com", "tumblr.com/x", "",
                "Tumblr.com"):
        assert bad(site_cooldown={key: now + 60}), key
    assert bad(site_cooldown={"tumblr.com": "soon"}) and bad(site_cooldown={"tumblr.com": True})
    assert bad(site_cooldown={"tumblr.com": float("inf")}) and bad(site_cooldown={"tumblr.com": float("nan")})
    assert bad(site_cooldown={"tumblr.com": now - 1.0}), "a cooldown that ran out is not saved"
    assert waits_problems_v018(dict(good, site_cooldown={"tumblr.com": now - 1.0})) == [], "without a clock: shape"
    assert bad(cooldown_until={"sites:tumblr.com": now + 60}), "never a site in cooldown_until"
    assert bad(cooldown_until={"sites": now + 60}) == [], "(the whole of 其他网站 is a platform key as ever)"
    assert bad(more=1), "and still no key v0.18 does not name"
    missing = dict(good)
    del missing["throttle"]
    assert waits_problems_v018(missing, now), "v0.16's keys stay required"


# ====================================================================== bulk_queue.db
def _queue(og_tmp, name: str = "q.sqlite3") -> tuple:
    q = BQ.BulkQueue(og_tmp / name)
    batch = q.import_text("https://x.com/a/status/1\nhttps://x.com/a/status/2\nhttps://x.com/a/status/3\n",
                          {"platforms": {}})
    assert batch["status"] == "ready"
    return q, batch["id"]


def test_ensure_v018_schema_adds_the_site_column_and_a_partial_index(og_tmp):
    assert BQ.V018_COLUMNS + (BQ.V018_INDEX,) == V018_SCHEMA_ADDED
    q, batch = _queue(og_tmp)
    assert q.ensure_v016_schema() == V016_SCHEMA_ADDED and q.ensure_v017_schema() == BQ.V017_TABLES
    assert bulk_schema_v018_problems(q.path) == [], "import enables the v0.18 schema before inserting rows"
    # Reconstruct the prior schema on this synthetic DB, keeping the existing rows for migration verification.
    with q._connection() as conn:
        conn.execute(f"DROP INDEX {BQ.V018_INDEX}")
        conn.execute("ALTER TABLE bulk_items DROP COLUMN site")
    q._has_sites_column = False
    assert len(bulk_schema_v018_problems(q.path)) == 2, "a v0.17 database has neither"
    assert q.ensure_v018_schema() == V018_SCHEMA_ADDED
    assert q.ensure_v018_schema() == () and q.ensure_v017_schema() == () and q.ensure_v016_schema() == ()
    assert bulk_schema_v018_problems(q.path) == [] and bulk_schema_problems(q.path) == []
    with sqlite3.connect(str(q.path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM bulk_items WHERE site IS NULL").fetchone()[0] == 3, "no row rewritten"
        partial = {r[1]: r[4] for r in conn.execute("PRAGMA index_list(bulk_items)")}
        assert partial[BQ.V018_INDEX] == 1
        plan = " ".join(r[3] for r in conn.execute(
            "EXPLAIN QUERY PLAN SELECT id FROM bulk_items WHERE batch_id=? AND platform='sites' AND site=? "
            "AND status='pending'", (batch, "tumblr.com")))
        assert BQ.V018_INDEX in plan, plan
    # the operations of v0.17 go on as before, on the same rows (they name their columns)
    items = q.claim(10)
    assert len(items) == 3 and q.settle(items[0].id, "done") and q.release(items[1].id) and q.release(items[2].id)
    assert (q.counts()["done"], q.counts()["pending"]) == (1, 2)
    assert {r["status"] for r in q.page_items(batch)} == {"done", "pending"}
    # a database v0.15 made, opened by v0.18 first: the same result in any order
    q2 = BQ.BulkQueue(og_tmp / "q2.sqlite3")
    assert q2.ensure_v018_schema() == V018_SCHEMA_ADDED
    assert q2.ensure_v016_schema() == V016_SCHEMA_ADDED and q2.ensure_v017_schema() == BQ.V017_TABLES
    assert bulk_schema_v018_problems(q2.path) == [] and bulk_schema_problems(q2.path) == []


def test_bulk_schema_v018_problems_names_a_site_where_it_does_not_belong(og_tmp):
    q, batch = _queue(og_tmp)
    q.ensure_v018_schema()
    with q._connection() as conn:
        conn.execute("INSERT INTO bulk_items(batch_id,task_id,url,platform,kind,key,site) "
                     "VALUES (?,?,?,?,?,?,?)", (batch, "t-site", "https://staff.tumblr.com/", "sites", "profile",
                                                "https://staff.tumblr.com/", "tumblr.com"))
    assert bulk_schema_v018_problems(q.path) == []
    with q._connection() as conn:
        conn.execute("UPDATE bulk_items SET site='staff.tumblr.com' WHERE task_id='t-site'")
    assert bulk_schema_v018_problems(q.path), "the site column holds the registrable domain"
    with q._connection() as conn:
        conn.execute("UPDATE bulk_items SET site='tumblr.com' WHERE task_id='t-site'")
        conn.execute("UPDATE bulk_items SET site='x.com' WHERE platform='x'")
    assert bulk_schema_v018_problems(q.path), "a built-in platform's row has no site"


def test_no_status_value_of_the_bulk_queue_is_new():
    assert BQ.ITEM_STATUSES == ITEM_STATUSES_V017 and BQ.TERMINAL_STATUSES == ("done", "failed", "canceled")
    assert BQ.BATCH_HOLDS == ("", "startup") and BQ.ITEM_HOLDS == ("", "user_removed")


def test_operation_metadata_adds_only_the_declared_batch_version(og_tmp):
    q = BQ.BulkQueue(og_tmp / "op-metadata.db")
    try:
        assert q.ensure_v017_schema() == BQ.V017_TABLES
        with sqlite3.connect(q.path) as conn:
            before = conn.execute("PRAGMA table_info(bulk_ops)").fetchall()
        q.ensure_op_metadata()
        q.ensure_op_metadata()
        assert q.ensure_v017_schema() == (), "the frozen v0.17 migration keeps its result contract"
        with sqlite3.connect(q.path) as conn:
            after = conn.execute("PRAGMA table_info(bulk_ops)").fetchall()
            columns = tuple((r[1], str(r[2]).upper(), bool(r[3]), bool(r[5]), r[4]) for r in after)
        assert after[:len(before)] == before, "old columns and defaults remain byte-for-byte PRAGMA values"
        assert columns == V018_OP_COLUMNS
    finally:
        q.close()


def test_import_metadata_adds_only_the_two_declared_batch_statistics(og_tmp):
    q = BQ.BulkQueue(og_tmp / "import-metadata.db")
    try:
        with sqlite3.connect(q.path) as conn:
            before = conn.execute("PRAGMA table_info(bulk_batches)").fetchall()
        q.ensure_import_metadata()
        q.ensure_import_metadata()
        with sqlite3.connect(q.path) as conn:
            after = conn.execute("PRAGMA table_info(bulk_batches)").fetchall()
        assert after[:len(before)] == before
        additions = tuple((r[1], str(r[2]).upper(), bool(r[3]), bool(r[5]), r[4]) for r in after[len(before):])
        assert additions == V018_BATCH_METADATA
    finally:
        q.close()


def test_restore_review_sidecar_has_a_fixed_schema_and_keeps_task_list_format(fresh_appdata):
    from types import SimpleNamespace

    from cozone.gui.mw_tasks import TasksMixin

    marker = fresh_appdata / "tasks_restore_pending.json"
    SET.tasks_file().write_text("[]", "utf-8")
    window = SimpleNamespace(_restore_review_file=lambda: marker)
    TasksMixin._require_restore_review(window)
    assert json.loads(marker.read_text("utf-8")) == {"needs_review": True, "version": 1}
    assert SET.tasks_file().read_text("utf-8") == "[]"


# ====================================================================== bulk_queue_sources\<batch>.json
def test_the_manifest_lives_next_to_the_paste_sources_with_the_contracts_keys(fresh_appdata):
    assert BQ.SOURCES_MANIFEST_KEYS == MANIFEST_KEYS and BQ.SOURCES_MANIFEST_VERSION == 1
    q = BQ.BulkQueue()
    assert q.sources_dir == SET.app_dir() / "bulk_queue_sources"
    batch = q.import_text("https://x.com/a/status/1\n", {"platforms": {}})["id"]
    assert q.sources_manifest(batch) == q.sources_dir / f"{batch}.json"
    assert (q.sources_dir / f"{batch}.txt").is_file(), "(the paste itself sits beside it)"
    for bad in ("", ".", "..", "a/b", "a\\b", "c:x", "a*b", None):
        with pytest.raises(ValueError):
            q.sources_manifest(bad)
    with q._connection() as conn:
        row = dict(conn.execute("SELECT * FROM bulk_batches WHERE id=?", (batch,)).fetchone())
    doc = manifest_of(row)
    durable.atomic_write_text(q.sources_manifest(batch), json.dumps(doc, ensure_ascii=False))
    back = durable.read_json(q.sources_manifest(batch), expect=dict)
    assert back.source == "main" and manifest_problems(back.data, row) == []


def test_manifest_problems_takes_the_format_and_names_what_is_off(og_tmp):
    q, batch = _queue(og_tmp)
    with q._connection() as conn:
        row = dict(conn.execute("SELECT * FROM bulk_batches WHERE id=?", (batch,)).fetchone())
    good = manifest_of(row)
    assert manifest_problems(good) == [] and manifest_problems(good, row) == []
    assert manifest_problems([]) and manifest_problems(None)

    def bad(**change) -> list:
        return manifest_problems(dict(good, **change))

    assert manifest_problems({k: v for k, v in good.items() if k != "template"}), "every key"
    assert bad(batch_id=batch), "and no other"
    assert bad(v=2) and bad(v=True) and bad(name="") and bad(kind="xlsx") and bad(source_path=None)
    assert bad(size=-1) and bad(size=True) and bad(size="12") and bad(mtime_ns=1.5) and bad(encoding="")
    assert bad(template="{}") and bad(created="04:10") and bad(created=0) and bad(created=float("nan"))
    assert manifest_problems(dict(good, name="别的批次"), row), "it says what its batch says"
    assert manifest_problems(dict(good, size=good["size"] + 1), row)
    assert manifest_problems(dict(good, template={"platforms": {"x": {}}}), row)


# ====================================================================== settings.json, ui_state.ini
def test_settings_json_gains_no_key_this_round_either():
    """New state goes into side files, a new key of scheduler_state.json, a new column of the bulk database or
    ui_state.ini; the per-platform tables of settings.json only gain the new platforms' entries."""
    from tests.tools.v019_settings_rules import legacy_document, legacy_fields
    assert legacy_fields(SET.Settings.__dataclass_fields__) == SETTINGS_FIELDS_V016
    assert set(legacy_document(SET.asdict(SET.Settings()))) == set(SETTINGS_FIELDS_V016)


def test_only_unconfirmed_default_recovery_adds_the_explicit_safety_marker():
    from tests.tools.v019_settings_rules import legacy_document
    settings = SET.Settings()
    assert set(legacy_document(settings._document())) == set(SETTINGS_FIELDS_V016)
    settings._reset_pending = True
    document = settings._document()
    assert set(legacy_document(document)) == set(SETTINGS_FIELDS_V016) | {"settings_reset_pending"}
    assert document["settings_reset_pending"] is True


def _ui_state_keys() -> dict[str, set]:
    pattern = re.compile(r"\.(?:value|setValue|remove|contains)\(\s*f?\"([a-z_]+/[A-Za-z0-9_.{}]+)\"")
    used: dict[str, set] = {}
    for f in sorted(GUI.glob("*.py")):
        for key in pattern.findall(f.read_text("utf-8")):
            used.setdefault(key, set()).add(f.name)
    return used


def test_ui_state_ini_gains_only_the_named_v018_keys():
    """Only the named dialog, library filter and notice states; migration keeps the v0.17 key."""
    assert UI_STATE_KEYS_V018 == frozenset({"subs/geometry", "subs/header", "platform/geometry",
                                           "library/author_contains", "platforms/notified_v018"})
    assert not UI_STATE_KEYS_V018 & (UI_STATE_KEYS_V016 | UI_STATE_KEYS_V017)
    used = _ui_state_keys()
    new = {k: sorted(v) for k, v in used.items()
           if k not in UI_STATE_KEYS_V016 | UI_STATE_KEYS_V017 | UI_STATE_KEYS_V018}
    assert new == {}, f"ui_state.ini keys the contract does not name: {new}"
    assert not [k for k in used if k.startswith("window/migrated_") and k != "window/migrated_v017"]
