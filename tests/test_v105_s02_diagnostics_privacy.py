"""COZONE Studio v1.0.5 S02: Diagnostics privacy, 7-DB health matrix & Browser Bridge auth hardening tests.

100% offline: all filesystem/env state is isolated under ``tmp_path`` and loopback HTTP only.
"""
from __future__ import annotations

import ast
import errno
import http.client
import json
import logging
from pathlib import Path
import sqlite3
import zipfile

import pytest
import requests

from cozone.core import browser_bridge, diagnostics, durable
from tests.test_v088_ui_polish import FORBIDDEN_DISCLOSURE_RE
from tools import privacy_gate


def _create_wal_sqlite(
    db_path: Path, payload: str, *, leave_uncheckpointed: bool = False
) -> sqlite3.Connection | None:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, secret TEXT)")
    if leave_uncheckpointed:
        conn.execute("PRAGMA wal_autocheckpoint=0")
        for idx in range(1, 30):
            conn.execute("INSERT INTO items VALUES (?, ?)", (idx, f"{payload}_{idx}_" + "x" * 512))
        conn.commit()
        return conn
    try:
        conn.execute("INSERT INTO items VALUES (1, ?)", (payload,))
        conn.commit()
    finally:
        conn.close()
    return None


# ====================================================================== 1. 7-DB Health Matrix
def test_subsystem_dbs_includes_all_7_sqlite_subsystems() -> None:
    assert len(diagnostics.SUBSYSTEM_DBS) == 7
    assert ("ebook", "ebook_library.db") in diagnostics.SUBSYSTEM_DBS
    names = {fname for _sub, fname in diagnostics.SUBSYSTEM_DBS}
    assert names == {
        "library.db",
        "cinema_state.db",
        "music_library.db",
        "comic_state.db",
        "ebook_library.db",
        "resource_results.sqlite3",
        "bulk_queue.sqlite3",
    }


def test_collect_subsystem_health_reports_ebook_quick_check_wal_and_quarantine_readonly(
    tmp_path: Path,
) -> None:
    for fname in (
        "library.db",
        "cinema_state.db",
        "music_library.db",
        "comic_state.db",
        "resource_results.sqlite3",
        "bulk_queue.sqlite3",
    ):
        _create_wal_sqlite(tmp_path / fname, f"secret_{fname}")

    ebook_db = tmp_path / "ebook_library.db"
    holder = _create_wal_sqlite(ebook_db, "SECRET_EBOOK_ROW_101", leave_uncheckpointed=True)
    # Seed both durable.quarantine_corrupt_sqlite (.corrupt.<ts>.bak) and ebook_store (.corrupt-<ts>) names
    q_names = [
        "ebook_library.db.corrupt.20261213-100000.bak",
        "ebook_library.db.corrupt-20261213-100001",
        "ebook_library.db-wal.corrupt-20261213-100001",
    ]
    for qn in q_names:
        (tmp_path / qn).write_bytes(b"corrupt-quarantine-sample")

    try:
        before_stat = ebook_db.stat()
        health = diagnostics.collect_subsystem_health(tmp_path)
        after_stat = ebook_db.stat()
        assert (after_stat.st_mtime_ns, after_stat.st_size) == (before_stat.st_mtime_ns, before_stat.st_size)

        assert len(health["databases"]) == 7
        assert health["existing_count"] == 7
        assert health["healthy_count"] == 7
        assert health["unhealthy_count"] == 0
        assert health["quarantined_count"] == 3

        eb = health["databases"]["ebook_library.db"]
        assert eb["subsystem"] == "ebook"
        assert eb["exists"] is True
        assert eb["ok"] is True
        assert eb["quick_check"] == "ok"
        assert eb["journal_mode"] == "wal"
        assert eb["wal_exists"] is True
        assert eb["wal_bytes"] > 0
        assert eb["quarantined_count"] == 3
        assert set(eb["quarantined_files"]) == set(q_names)
        assert "SECRET_EBOOK_ROW_101" not in json.dumps(health, ensure_ascii=False)
    finally:
        if holder is not None:
            holder.close()

    # Corrupt ebook_library.db is detected read-only without mutating the file
    ebook_db.write_bytes(b"CORRUPT_EBOOK_DB_BYTES_" * 16)
    corrupt_bytes = ebook_db.read_bytes()
    health_bad = diagnostics.collect_subsystem_health(tmp_path)
    eb_bad = health_bad["databases"]["ebook_library.db"]
    assert eb_bad["exists"] is True
    assert eb_bad["ok"] is False
    assert eb_bad["quick_check"].startswith("error:")
    assert health_bad["unhealthy_count"] == 1
    assert ebook_db.read_bytes() == corrupt_bytes

    # Missing ebook_library.db is reported cleanly
    ebook_db.unlink()
    wal = Path(f"{ebook_db}-wal")
    if wal.exists():
        wal.unlink()
    health_missing = diagnostics.collect_subsystem_health(tmp_path)
    eb_missing = health_missing["databases"]["ebook_library.db"]
    assert eb_missing["exists"] is False
    assert eb_missing["ok"] is True
    assert eb_missing["quick_check"] == "missing"
    assert health_missing["existing_count"] == 6


def test_checkpoint_subsystem_databases_includes_ebook_db(tmp_path: Path) -> None:
    ebook_db = tmp_path / "ebook_library.db"
    holder = _create_wal_sqlite(ebook_db, "wal_checkpoint_ebook", leave_uncheckpointed=True)
    try:
        wal_path = Path(f"{ebook_db}-wal")
        assert wal_path.is_file() and wal_path.stat().st_size > 0

        res = diagnostics.checkpoint_subsystem_databases(tmp_path)
        assert "ebook_library.db" in res["databases"]
        entry = res["databases"]["ebook_library.db"]
        assert entry["subsystem"] == "ebook"
        assert entry["ok"] is True
        assert entry["before_wal_bytes"] > 0
        assert entry["reclaimed_wal_bytes"] > 0
    finally:
        if holder is not None:
            holder.close()


# ====================================================================== 2. NEVER_NAMES & Bundle Privacy
def test_never_names_and_derivative_matching_blocks_all_private_dbs_and_histories() -> None:
    required_blocked = (
        "ebook_library.db",
        "comic_state.db",
        "music_library.db",
        "library.db",
        "cinema_state.db",
        "resource_results.sqlite3",
        "bulk_queue.sqlite3",
        "search_history.json",
        "music_last_session.json",
        "library_playback.json",
        "tasks_readonly_delta.json",
        "browser_bridge.json",
    )
    for name in required_blocked:
        assert name in diagnostics.NEVER_NAMES, f"{name} missing from NEVER_NAMES"
        assert diagnostics.never_bundled(name) is True
        assert diagnostics.never_bundled(name.upper()) is True
        assert diagnostics.never_bundled(f"nested/dir/{name}") is True
        assert diagnostics.never_bundled(f"nested\\dir\\{name}") is True
        for suf in ("-wal", "-shm", "-journal", ".bak", "-wal.bak", "-shm.bak", "-journal.bak", ".tmp"):
            assert diagnostics.never_bundled(f"{name}{suf}") is True, f"{name}{suf}"
            assert diagnostics.never_bundled(f"sub/{name}{suf}".upper()) is True

    # Quarantine & temp variants must also be blocked
    for extra in (
        "ebook_library.db.corrupt-20261213-100000",
        "ebook_library.db-wal.corrupt-20261213-100000",
        "ebook_library.db.corrupt.20261213-100000.bak",
        "library-damaged-20261213.db",
        "browser_bridge.json.1234.5678.tmp",
        "search_history.json.999.111.tmp",
    ):
        assert diagnostics.never_bundled(extra) is True, extra

    # Backward-compatible negative controls (must remain allowed)
    for allowed in (
        "settings.json",
        "notify_state.json",
        "tasks_summary.json",
        "subsystem_health.json",
        "logs/app.log",
        "logs/app.log.1",
        "captures/x/a.json",
        "notices.json.txt",
        "bak",
        "x.bakery",
        "bad.json",
        "",
        None,
    ):
        assert diagnostics.never_bundled(allowed) is False, allowed


def test_build_bundle_never_exports_raw_dbs_histories_or_bridge_token(tmp_path: Path) -> None:
    app = tmp_path / "app"
    app.mkdir()

    # Seed all 7 SQLite DBs + sidecars + quarantine files
    sentinels: list[str] = []
    holders: list[sqlite3.Connection] = []
    for idx, (_sub, fname) in enumerate(diagnostics.SUBSYSTEM_DBS):
        marker = f"PRIVATE_DB_MARKER_{idx}_{fname}"
        sentinels.append(marker)
        h = _create_wal_sqlite(app / fname, marker, leave_uncheckpointed=True)
        if h is not None:
            holders.append(h)
        (app / f"{fname}.bak").write_text(f"BAK_{marker}", encoding="utf-8")
        (app / f"{fname}.corrupt-20261213-110000").write_text(f"CORRUPT_{marker}", encoding="utf-8")

    # Seed private JSON files in root, captures/, and logs/<today>/
    bridge_tok = "BridgeSecret_DiagScrub_9876543210ABCDEF"
    private_jsons = {
        "search_history.json": {"queries": ["PRIVATE_SEARCH_QUERY_801"]},
        "music_last_session.json": {"track": "PRIVATE_MUSIC_SESSION_802"},
        "library_playback.json": {"path": "PRIVATE_PLAYBACK_HISTORY_803"},
        "tasks_readonly_delta.json": {"tasks": ["PRIVATE_DELTA_TASK_804"]},
        "browser_bridge.json": {"token": bridge_tok, "schema": 1},
    }
    sentinels.extend(
        [
            "PRIVATE_SEARCH_QUERY_801",
            "PRIVATE_MUSIC_SESSION_802",
            "PRIVATE_PLAYBACK_HISTORY_803",
            "PRIVATE_DELTA_TASK_804",
            bridge_tok,
            "HeaderLeakedBearerSecret_77777777",
        ]
    )

    cap_dir = app / "captures" / "demo"
    cap_dir.mkdir(parents=True)
    log_day = app / "logs" / "2026-12-13"
    log_day.mkdir(parents=True)

    for fname, payload in private_jsons.items():
        raw = json.dumps(payload, ensure_ascii=False)
        (app / fname).write_text(raw, encoding="utf-8")
        (cap_dir / fname).write_text(raw, encoding="utf-8")
        (log_day / fname).write_text(raw, encoding="utf-8")

    # Also drop a raw DB & sidecars inside logs/ and captures/ to prove never_bundled blocks everywhere
    (log_day / "ebook_library.db").write_bytes(b"PRIVATE_DB_MARKER_LOG_COPY")
    (log_day / "ebook_library.db-wal").write_bytes(b"PRIVATE_DB_MARKER_WAL_COPY")
    (log_day / "ebook_library.db-shm").write_bytes(b"PRIVATE_DB_MARKER_SHM_COPY")
    (log_day / "ebook_library.db-journal").write_bytes(b"PRIVATE_DB_MARKER_JRN_COPY")
    sentinels.extend(
        [
            "PRIVATE_DB_MARKER_LOG_COPY",
            "PRIVATE_DB_MARKER_WAL_COPY",
            "PRIVATE_DB_MARKER_SHM_COPY",
            "PRIVATE_DB_MARKER_JRN_COPY",
        ]
    )

    # App log accidentally contains bridge token & an Authorization Bearer header
    (app / "logs" / "app.log").write_text(
        f"12:00:00 [warn] bridge token={bridge_tok}\n"
        "12:00:01 [warn] Authorization: Bearer HeaderLeakedBearerSecret_77777777\n",
        encoding="utf-8",
    )

    try:
        bundle = diagnostics.build_bundle(
            tmp_path / "diag_out",
            app_dir=app,
            settings_dict={},
            now=1797163200.0,  # 2026-12-13
        )
    finally:
        for h in holders:
            h.close()

    with zipfile.ZipFile(bundle, "r") as zf:
        names = zf.namelist()
        assert "subsystem_health.json" in names
        assert "logs/app.log" in names

        for n in names:
            assert not diagnostics.never_bundled(n), f"forbidden member bundled: {n}"
            low = n.lower()
            assert not low.endswith((".db", ".sqlite3", "-wal", "-shm", "-journal", ".bak")), n

        sub_health = json.loads(zf.read("subsystem_health.json").decode("utf-8"))
        assert "ebook_library.db" in sub_health["databases"]
        assert sub_health["existing_count"] == 7
        assert sub_health["healthy_count"] == 7

        app_log = zf.read("logs/app.log").decode("utf-8")
        assert "<已隐去>" in app_log

        for n in names:
            raw_bytes = zf.read(n)
            for s in sentinels:
                assert s.encode("utf-8") not in raw_bytes, f"sentinel {s!r} leaked in {n}"


# ====================================================================== 3. Browser Bridge Persistence & Auth Hardening
def test_browser_bridge_ast_enforces_hmac_and_no_bare_write_text() -> None:
    src = Path(browser_bridge.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)

    imported_mods: set[str] = set()
    attr_calls: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_mods.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_mods.add(node.module)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            attr_calls.append(node.func.attr)

    assert "hmac" in imported_mods
    assert "write_text" not in attr_calls, "browser_bridge.py must not use bare .write_text()"
    assert "compare_digest" in attr_calls


def test_browser_bridge_token_atomic_persistence_and_optional_atomic_write_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Default path routes through durable.atomic_write_text (no .tmp / 0-byte leftovers)
    calls: list[Path] = []
    real_write = durable.atomic_write_text

    def _spy_write(path, text, **kwargs):
        calls.append(Path(path))
        return real_write(path, text, **kwargs)

    monkeypatch.setattr(durable, "atomic_write_json", None, raising=False)
    monkeypatch.setattr(durable, "atomic_write_text", _spy_write)

    tok1 = browser_bridge.load_or_create_bridge_token(tmp_path)
    assert len(tok1) >= 16
    assert calls == [tmp_path / browser_bridge.BRIDGE_STATE_FILE]
    assert list(tmp_path.glob("*.tmp")) == []

    # Second load reuses existing token without rewriting
    tok2 = browser_bridge.load_or_create_bridge_token(tmp_path)
    assert tok2 == tok1
    assert len(calls) == 1

    # 2. When durable.atomic_write_json exists, browser_bridge delegates to it directly
    json_calls: list[tuple[Path, dict]] = []

    def _fake_atomic_write_json(path, payload, **_kw):
        json_calls.append((Path(path), dict(payload)))
        real_write(path, json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    monkeypatch.setattr(durable, "atomic_write_json", _fake_atomic_write_json, raising=False)
    sub = tmp_path / "with_atomic_json"
    tok3 = browser_bridge.load_or_create_bridge_token(sub)
    assert len(tok3) >= 16
    assert len(json_calls) == 1
    assert json_calls[0][0] == sub / browser_bridge.BRIDGE_STATE_FILE
    assert json_calls[0][1]["token"] == tok3


@pytest.mark.parametrize(
    "corrupt_bytes",
    [
        b"",
        b"{not valid json",
        b"\x00" * 64,
        b"[]",
        b'{"token": "too_short"}',
        b'{"token": 12345678901234567890}',
        b'{"token": "contains spaces not allowed 1234"}',
        b"\xff\xfe\x00\x01",
    ],
)
def test_browser_bridge_regenerates_corrupt_state_atomically_without_leaks(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, corrupt_bytes: bytes
) -> None:
    state_file = tmp_path / browser_bridge.BRIDGE_STATE_FILE
    state_file.write_bytes(corrupt_bytes)

    with caplog.at_level(logging.DEBUG):
        tok = browser_bridge.load_or_create_bridge_token(tmp_path)

    assert isinstance(tok, str) and len(tok) >= 16
    assert state_file.is_file() and state_file.stat().st_size > 0
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved["token"] == tok
    assert saved["schema"] == 1
    assert list(tmp_path.glob("*.tmp")) == []
    assert tok not in caplog.text


def test_browser_bridge_enospc_failure_leaves_no_zero_byte_or_tmp_remnants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _boom_replace(_src, _dst):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(durable.os, "replace", _boom_replace)

    with caplog.at_level(logging.DEBUG):
        tok = browser_bridge.load_or_create_bridge_token(tmp_path)

    assert isinstance(tok, str) and len(tok) >= 16
    assert not (tmp_path / browser_bridge.BRIDGE_STATE_FILE).exists()
    assert list(tmp_path.glob("*.tmp")) == []
    assert tok not in caplog.text


def test_browser_bridge_enforces_hmac_compare_digest_and_handles_non_ascii_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    compare_calls: list[tuple[bytes, bytes]] = []
    real_compare = browser_bridge.hmac.compare_digest

    def _spy_compare(a, b):
        compare_calls.append((a, b))
        return real_compare(a, b)

    monkeypatch.setattr(browser_bridge.hmac, "compare_digest", _spy_compare)

    admitted: list[tuple[str, str]] = []
    srv = browser_bridge.BrowserBridgeServer(
        on_admit=lambda text, pwd: admitted.append((text, pwd)),
        port=0,
        token="ValidBridgeSecretToken_0123456789",
        base_dir=tmp_path,
    )
    port = srv.start()
    try:
        sess = requests.Session()
        sess.trust_env = False
        url = f"http://127.0.0.1:{port}/api/v1/admit"

        # 1. Missing auth -> 401
        r_missing = sess.post(url, json={"url": "https://example.org/a"}, timeout=3)
        assert r_missing.status_code == 401

        # 2. Wrong scheme -> 401
        r_basic = sess.post(
            url,
            headers={"Authorization": "Basic dXNlcjpwYXNz"},
            json={"url": "https://example.org/a"},
            timeout=3,
        )
        assert r_basic.status_code == 401

        # 3. Wrong bearer token -> 401 via hmac.compare_digest
        before = len(compare_calls)
        r_wrong = sess.post(
            url,
            headers={"Authorization": "Bearer WrongToken_999999999999"},
            json={"url": "https://example.org/a"},
            timeout=3,
        )
        assert r_wrong.status_code == 401
        assert len(compare_calls) == before + 1

        # 4. Non-ASCII bearer token -> cleanly 401 (never 500 TypeError) via hmac.compare_digest
        assert browser_bridge.verify_bearer_token("Bearer 中文令牌测试", srv.token) is False
        assert len(compare_calls) == before + 2
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            payload = b'{"url": "https://example.org/nonascii"}'
            conn.request(
                "POST",
                "/api/v1/admit",
                body=payload,
                headers={
                    "Authorization": "Bearer \xe9\xe8nonascii_token",
                    "Content-Type": "application/json",
                    "Content-Length": str(len(payload)),
                },
            )
            r_nonascii = conn.getresponse()
            assert r_nonascii.status == 401
            r_nonascii.read()
        finally:
            conn.close()
        assert len(compare_calls) == before + 3

        # 5. Valid bearer token -> 200 via hmac.compare_digest
        r_ok = sess.post(
            url,
            headers={"Authorization": f"Bearer {srv.token}"},
            json={"url": "https://example.org/ok", "password": "abcd"},
            timeout=3,
        )
        assert r_ok.status_code == 200
        assert len(compare_calls) == before + 4
        assert admitted == [("https://example.org/ok", "abcd")]

        # 6. Case-insensitive Bearer scheme -> 200 via hmac.compare_digest
        r_ci = sess.post(
            url,
            headers={"Authorization": f"bearer {srv.token}"},
            json={"url": "https://example.org/ci"},
            timeout=3,
        )
        assert r_ci.status_code == 200
        assert len(compare_calls) == before + 5
    finally:
        srv.stop()


def test_browser_bridge_zero_plaintext_token_in_errors_logs_and_repr(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret_tok = "BridgeTopSecretToken_NeverLeak_774411"
    wrong_tok = "SuppliedClientWrongToken_NeverLeak_885522"

    def _boom_takeover(_payload: dict) -> None:
        raise RuntimeError(f"callback error leaking {secret_tok}")

    def _boom_admit(_text: str, _pwd: str) -> None:
        raise RuntimeError(f"admit error leaking {secret_tok}")

    srv = browser_bridge.BrowserBridgeServer(
        on_takeover=_boom_takeover,
        on_admit=_boom_admit,
        port=0,
        token=secret_tok,
        base_dir=tmp_path,
    )
    assert secret_tok not in repr(srv)

    port = srv.start()
    responses_text: list[str] = []
    try:
        sess = requests.Session()
        sess.trust_env = False
        auth_hdr = {"Authorization": f"Bearer {secret_tok}"}

        with caplog.at_level(logging.DEBUG, logger="cozone"):
            reqs = [
                sess.get(f"http://127.0.0.1:{port}/api/v1/ping", timeout=3),
                sess.get(f"http://127.0.0.1:{port}/api/v1/unknown?token={secret_tok}", timeout=3),
                sess.post(
                    f"http://127.0.0.1:{port}/api/v1/takeover",
                    headers={"Authorization": f"Bearer {wrong_tok}"},
                    json={"url": "https://example.org/x.zip"},
                    timeout=3,
                ),
                sess.post(
                    f"http://127.0.0.1:{port}/api/v1/takeover",
                    headers=auth_hdr,
                    data=b"{bad json",
                    timeout=3,
                ),
                sess.post(
                    f"http://127.0.0.1:{port}/api/v1/takeover",
                    headers=auth_hdr,
                    json=["not-a-dict"],
                    timeout=3,
                ),
                sess.post(
                    f"http://127.0.0.1:{port}/api/v1/takeover",
                    headers=auth_hdr,
                    json={"url": "ftp://example.org/x"},
                    timeout=3,
                ),
                sess.post(
                    f"http://127.0.0.1:{port}/api/v1/takeover",
                    headers=auth_hdr,
                    json={"url": "https://example.org/x.zip", "total_bytes": "not-an-int"},
                    timeout=3,
                ),
                sess.post(
                    f"http://127.0.0.1:{port}/api/v1/admit",
                    headers=auth_hdr,
                    json={"text": ""},
                    timeout=3,
                ),
                sess.post(
                    f"http://127.0.0.1:{port}/api/v1/admit",
                    headers=auth_hdr,
                    json={"text": "https://example.org/a"},
                    timeout=3,
                ),
            ]
            # Check status codes for callback failure paths
            assert reqs[6].status_code == 500
            assert reqs[8].status_code == 500

            for r in reqs:
                responses_text.append(r.text)
                responses_text.append(json.dumps(dict(r.headers)))

            # Unsupported HTTP method (PUT) must also never echo headers/tokens
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            try:
                conn.request("PUT", "/api/v1/takeover", headers=auth_hdr)
                put_resp = conn.getresponse()
                responses_text.append(put_resp.read().decode("utf-8", errors="replace"))
            finally:
                conn.close()
    finally:
        srv.stop()

    captured = capsys.readouterr()
    combined = "\n".join(responses_text + [caplog.text, captured.out, captured.err, repr(srv)])
    assert secret_tok not in combined
    assert wrong_tok not in combined


# ====================================================================== 4. Privacy & Copy Gate
def test_s02_touched_files_have_zero_owner_or_forbidden_disclosure_leaks() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    needles = privacy_gate.words()
    touched = [
        repo_root / "cozone" / "core" / "diagnostics.py",
        repo_root / "cozone" / "core" / "browser_bridge.py",
        Path(__file__).resolve(),
    ]
    for p in touched:
        raw = p.read_bytes()
        assert not privacy_gate.hit(p.name.encode("utf-8") + b"\n" + raw, needles), f"privacy hit in {p.name}"

    for p in (repo_root / "cozone" / "core" / "browser_bridge.py", Path(__file__).resolve()):
        text = p.read_text(encoding="utf-8")
        assert not FORBIDDEN_DISCLOSURE_RE.search(text), f"forbidden disclosure in {p.name}"
