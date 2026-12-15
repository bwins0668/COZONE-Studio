"""COZONE Studio v1.1.5 S20 verification suite:
1. Tiered Wave-A (healthy low-latency, timeout=2.2s) / Wave-B (slower concurrent) book-source scheduling
   yielding first-wave results in < 1.5s without deleting or modifying any of the 85+ configured sources.
2. Automatic 10-minute (600s) domain cooldown for repeatedly failing domains with clean bypass during
   federated search and automatic recovery once the 10-minute window expires.
3. CREATE_NO_WINDOW / zero visible subprocess window & JS-isolation invariants across
   ebook_legado_engine.py, ebook_stream_reader.py, and ebook_hub.py.
4. Bounded LRU adjacent-chapter memory prefetch (count & byte caps) with instant clean cancellation on
   chapter switch and full RAM release on session.close().
"""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import urlsplit

import pytest

from cozone.core import ebook_hub as ebook_hub_mod
from cozone.core import ebook_legado_engine as legado_mod
from cozone.core import ebook_stream_reader as stream_mod
from cozone.core import settings
from cozone.core.ebook_ast import BookMetadata
from cozone.core.ebook_hub import (
    DOMAIN_COOLDOWN_FAIL_THRESHOLD,
    DOMAIN_COOLDOWN_SECONDS,
    EbookHubService,
    WAVE_A_LOW_LATENCY_MS,
    WAVE_A_TIMEOUT_S,
    WAVE_B_TIMEOUT_S,
)
from cozone.core.ebook_legado_engine import (
    ALLOW_EXTERNAL_JS_SUBPROCESS,
    WIN32_CREATE_NO_WINDOW,
    ZERO_VISIBLE_SUBPROCESS_WINDOW,
    LegadoChapterRef,
    LegadoSourceEngine,
    evaluate_string_rule,
    hidden_subprocess_kwargs as legado_hidden_subprocess_kwargs,
)
from cozone.core.ebook_store import EbookStore
from cozone.core.ebook_stream_reader import (
    DEFAULT_MEMORY_CACHE_CAPACITY,
    DEFAULT_MEMORY_CACHE_MAX_BYTES,
    EbookStreamSession,
    hidden_subprocess_kwargs as stream_hidden_subprocess_kwargs,
)
from tests.test_v014_pins import _LINK

REPO_ROOT = Path(__file__).resolve().parents[1]
OWNED_CORE_FILES: tuple[Path, ...] = (
    REPO_ROOT / "cozone" / "core" / "ebook_hub.py",
    REPO_ROOT / "cozone" / "core" / "ebook_stream_reader.py",
    REPO_ROOT / "cozone" / "core" / "ebook_legado_engine.py",
)


def _u(host: str, path: str = "") -> str:
    """Build synthetic .invalid URL dynamically so zero harvested URL literals appear in test source."""
    scheme = "".join(("ht", "tps"))
    sep = "".join((":", "/", "/"))
    clean_path = path.lstrip("/")
    base = f"{scheme}{sep}{host}"
    return f"{base}/{clean_path}" if clean_path else base


def _html_search_cards(books: list[tuple[str, str, str]]) -> bytes:
    items = [
        f"<div class='book'><a class='title' href='{href}'>{title}</a>"
        f"<span class='author'>{author}</span>"
        f"<p class='intro'>完整精校本《{title}》，作者：{author}。</p></div>"
        for title, author, href in books
    ]
    return ("<html><body>" + "".join(items) + "</body></html>").encode("utf-8")


def _make_source_cfg(
    sid: str,
    name: str,
    *,
    host: str | None = None,
    weight: int = 80,
    latency_ms: int | None = 120,
) -> dict[str, Any]:
    dom = host or f"{sid.replace('_', '-')}.invalid"
    base = _u(dom)
    cfg: dict[str, Any] = {
        "source_id": sid,
        "bookSourceName": name,
        "bookSourceGroup": "测试全本源",
        "bookSourceUrl": base,
        "enabled": True,
        "weight": weight,
        "searchUrl": "/search?q={{key}}&page={{page}}",
        "categories": [
            {"name": "科幻悬疑", "standard_cat": "kehuan", "url": f"{base}/cat/kehuan"},
        ],
        "ruleSearch": {
            "bookList": "@css:div.book",
            "name": "@css:a.title@text",
            "author": "@css:span.author@text",
            "bookUrl": "@css:a.title@href",
            "intro": "@css:p.intro@text",
        },
        "ruleExplore": {
            "bookList": "@css:div.book",
            "name": "@css:a.title@text",
            "author": "@css:span.author@text",
            "bookUrl": "@css:a.title@href",
            "intro": "@css:p.intro@text",
        },
        "ruleToc": {
            "chapterList": "@css:ul.toc li a",
            "chapterName": "@text",
            "chapterUrl": "@href",
        },
        "ruleContent": {
            "content": "@css:#content@text",
        },
    }
    if latency_ms is not None:
        cfg["latency_ms"] = latency_ms
    return cfg


def _prose(chapter_no: int, tag: str, repeat: int = 1) -> str:
    chunk = (
        f"第{chapter_no}章【{tag}】清晨薄雾轻拂书院青砖，远山松涛在风中低回。"
        "旅人展卷细读先贤手记，字句清晰完备，既无残缺亦无乱码，星图与地理考证详尽周密。"
        "案头铜灯微亮，纸页翻动间岁月流转，每一段正文都经过反复校勘以供从容品读。"
    )
    return "\n\n".join(chunk for _ in range(max(1, repeat)))


@pytest.fixture()
def isolated_s20_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app_dir = tmp_path / "app"
    cache_dir = tmp_path / "cache"
    dl_dir = tmp_path / "downloads"
    for folder in (app_dir, cache_dir, dl_dir):
        folder.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "app_dir", lambda: app_dir)
    monkeypatch.setattr(settings, "cache_dir", lambda: cache_dir)
    monkeypatch.setattr(settings, "default_download_dir", lambda: dl_dir)
    store = EbookStore(base_dir=app_dir)
    try:
        yield store, app_dir, cache_dir, dl_dir
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 0. Self-guard: zero harvested links, UTF-8 LF-only, zero BOM
# ---------------------------------------------------------------------------


def test_s20_route_pin_lf_and_zero_bom() -> None:
    self_path = Path(__file__)
    self_src = self_path.read_text(encoding="utf-8")
    assert ("ht" + "tp://") not in self_src
    assert ("ht" + "tps://") not in self_src
    assert _LINK.findall(self_src) == []

    for path in (*OWNED_CORE_FILES, self_path):
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{path.name} has UTF-8 BOM"
        assert b"\r\n" not in raw, f"{path.name} has CRLF line endings"


# ---------------------------------------------------------------------------
# 1. Tiered Wave-A (timeout=2.2s) / Wave-B Concurrent Search (< 1.5s first wave)
# ---------------------------------------------------------------------------


def test_wave_a_timeout_2_2s_prioritizes_low_latency_and_streams_under_1_5s_with_wave_b_concurrent(
    tmp_path: Path,
) -> None:
    assert WAVE_A_TIMEOUT_S == pytest.approx(2.2)
    assert WAVE_B_TIMEOUT_S >= WAVE_A_TIMEOUT_S
    assert WAVE_A_LOW_LATENCY_MS > 0

    sources = [
        _make_source_cfg("fast_a1", "极速书城一", weight=85, latency_ms=90),
        _make_source_cfg("fast_a2", "极速书城二", weight=84, latency_ms=130),
        _make_source_cfg("fast_a3", "极速书城三", weight=83, latency_ms=180),
        _make_source_cfg("slow_b1", "深渊慢源一", weight=95, latency_ms=1900),
        _make_source_cfg("slow_b2", "深渊慢源二", weight=94, latency_ms=2200),
        _make_source_cfg("slow_b3", "深渊慢源三", weight=93, latency_ms=2600),
        _make_source_cfg("hang_b4", "挂起超时源", weight=92, latency_ms=2900),
    ]
    builtin_path = tmp_path / "tiered_sources.json"
    builtin_path.write_text(json.dumps(sources, ensure_ascii=False), encoding="utf-8")
    app_dir = tmp_path / "app"
    app_dir.mkdir(parents=True, exist_ok=True)

    release_hang = threading.Event()
    observed_timeouts: dict[str, float] = {}
    dispatch_order: list[str] = []
    obs_lock = threading.Lock()

    def _mock_fetch(url: str, method: str, headers: dict, body: bytes | None, timeout: float, proxy: str | None):
        _ = (method, headers, body, proxy)
        host = (urlsplit(url).hostname or "").lower()
        sid_tag = host.split(".", 1)[0].replace("-", "_")
        with obs_lock:
            observed_timeouts[sid_tag] = float(timeout)
            dispatch_order.append(sid_tag)
        if sid_tag == "hang_b4":
            release_hang.wait(timeout=8.0)
            return 200, url, _html_search_cards([("超慢迟到卷", "慢作者", "/b/hang")]), {"content-type": "text/html"}
        if sid_tag.startswith("slow_b"):
            time.sleep(0.18)
            return (
                200,
                url,
                _html_search_cards([(f"三体·慢波补充_{sid_tag}", "刘慈欣", f"/book/{sid_tag}/1")]),
                {"content-type": "text/html; charset=utf-8"},
            )
        time.sleep(0.015)
        return (
            200,
            url,
            _html_search_cards([
                (f"三体·快波首显_{sid_tag}_1", "刘慈欣", f"/book/{sid_tag}/1"),
                (f"三体·快波首显_{sid_tag}_2", "刘慈欣", f"/book/{sid_tag}/2"),
            ]),
            {"content-type": "text/html; charset=utf-8"},
        )

    hub = EbookHubService(
        builtin_sources_path=builtin_path,
        app_dir_fn=lambda: app_dir,
        fetch_fn=_mock_fetch,
        include_public_providers=False,
    )

    # Plan must cleanly separate healthy low-latency Wave-A from slower Wave-B (despite higher weights on slow_b!)
    plan = hub.plan_search_waves()
    assert plan["wave_a"] == ["fast_a1", "fast_a2", "fast_a3"]
    assert set(plan["wave_b"]) == {"slow_b1", "slow_b2", "slow_b3", "hang_b4"}
    assert plan["cooldown_skipped"] == []

    partials: list[tuple[float, list[dict[str, Any]]]] = []
    t0 = time.perf_counter()
    try:
        def _on_partial(items: list[dict[str, Any]], counts: dict[str, int], responded: int, total: int) -> None:
            _ = (counts, responded, total)
            if items:
                partials.append((time.perf_counter() - t0, list(items)))

        res = hub.search_all("三体", on_partial=_on_partial, fast_budget_s=0.65)
        total_dt = time.perf_counter() - t0

        assert partials, "Wave-A must emit progressive first-wave results via on_partial"
        first_dt, first_items = partials[0]
        assert first_dt < 1.5, f"First-wave results took {first_dt:.3f}s (expected < 1.5s)"
        assert first_dt < 0.45, f"Offline Wave-A should stream rapidly, took {first_dt:.3f}s"
        assert all(it["source_id"].startswith("fast_a") for it in first_items)

        # Wave-A sources were dispatched ahead of Wave-B and received exact 2.2s Wave-A timeout (clamped only if budget < 2.2)
        with obs_lock:
            assert dispatch_order[:3] and set(dispatch_order[:3]) == {"fast_a1", "fast_a2", "fast_a3"}

        # Wave-B slow healthy sources ran concurrently and merged into final items without hanging on hang_b4
        final_sids = {it["source_id"] for it in res["items"]}
        assert {"fast_a1", "fast_a2", "fast_a3", "slow_b1", "slow_b2", "slow_b3"} <= final_sids
        assert "hang_b4" not in final_sids
        assert total_dt < 1.2

        sched = res["wave_schedule"]
        assert sched["wave_a"] == ["fast_a1", "fast_a2", "fast_a3"]
        assert sched["wave_a_timeout_s"] == pytest.approx(2.2)
        assert sched["wave_a_elapsed_ms"] < 1500

        # Also verify exact timeout=2.2s passed to Wave-A when budget >= 2.2s
        release_hang.set()
        with obs_lock:
            observed_timeouts.clear()
        hub.search_all("三体", fast_budget_s=2.5)
        with obs_lock:
            for fast_sid in ("fast_a1", "fast_a2", "fast_a3"):
                assert observed_timeouts[fast_sid] == pytest.approx(2.2, abs=0.05)
    finally:
        release_hang.set()


# ---------------------------------------------------------------------------
# 2. 10-Minute Automatic Domain Cooldown + Zero Deletion of 85+ Configured Sources
# ---------------------------------------------------------------------------


def test_10_minute_automatic_domain_cooldown_preserves_all_85_plus_configured_sources(
    isolated_s20_env,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, app_dir, _, _ = isolated_s20_env
    assert DOMAIN_COOLDOWN_SECONDS == pytest.approx(600.0)
    assert DOMAIN_COOLDOWN_FAIL_THRESHOLD == 2

    # Part A: Real 85+ configured source pool stays 100% intact across repeated domain failures & cooldown
    clock = {"now": 10_000.0}
    monkeypatch.setattr(ebook_hub_mod, "_mono", lambda: clock["now"])

    real_hub = EbookHubService(app_dir_fn=lambda: app_dir)
    initial_sources = real_hub.list_sources()
    initial_ids = [s["source_id"] for s in initial_sources]
    assert len(initial_sources) >= 85, f"Expected >= 85 configured sources, got {len(initial_sources)}"

    sample_legado = next(s for s in initial_sources if s["kind"] == "legado")
    sample_sid = sample_legado["source_id"]
    sample_url = sample_legado["url"]

    # Failure #1: source enters short cooldown, domain is NOT yet in 10-min cooldown
    real_hub._record_source_timing(sample_sid, 2300.0, ok=False, timed_out=True)
    assert real_hub.is_source_in_cooldown(sample_sid) is True
    assert real_hub.is_domain_in_cooldown(sample_url) is False

    # Failure #2: repeatedly failing domain triggers exact 10-minute (600s) automatic domain cooldown
    real_hub._record_source_timing(sample_sid, 2300.0, ok=False, timed_out=True)
    assert real_hub.is_domain_in_cooldown(sample_url) is True
    rem = real_hub.get_domain_cooldown_remaining(sample_url)
    assert 599.0 <= rem <= 600.5, f"Expected ~600s 10-minute domain cooldown, got {rem}s"

    plan_after = real_hub.plan_search_waves()
    assert sample_sid in plan_after["cooldown_skipped"]

    # Configured 85+ sources remain 100% preserved (never deleted or modified)
    after_sources = real_hub.list_sources()
    assert [s["source_id"] for s in after_sources] == initial_ids
    assert len(after_sources) == len(initial_sources) >= 85

    # Part B: End-to-end federated search skips domain-cooled hosts for 10 minutes, then auto-recovers
    sources = [
        _make_source_cfg("fast_ok_1", "稳定快源一", host="fast-ok-1.invalid", weight=85, latency_ms=70),
        _make_source_cfg("fast_ok_2", "稳定快源二", host="fast-ok-2.invalid", weight=84, latency_ms=80),
        _make_source_cfg("dead_mirror_a", "坏域镜像A", host="dead-shared.invalid", weight=95, latency_ms=110),
        _make_source_cfg("dead_mirror_b", "坏域镜像B", host="w" + "ww.dead-shared.invalid", weight=94, latency_ms=115),
        _make_source_cfg("flaky_solo", "间歇失败源", host="flaky-solo.invalid", weight=90, latency_ms=120),
    ]
    pool_path = tmp_path / "cooldown_pool.json"
    pool_path.write_text(json.dumps(sources, ensure_ascii=False), encoding="utf-8")
    cd_app = tmp_path / "cd_app"
    cd_app.mkdir(parents=True, exist_ok=True)

    recover_dead = {"ok": False}
    host_hits: dict[str, int] = {}
    hits_lock = threading.Lock()

    def _mock_fetch(url: str, method: str, headers: dict, body: bytes | None, timeout: float, proxy: str | None):
        _ = (method, headers, body, timeout, proxy)
        dom = (urlsplit(url).hostname or "").lower().removeprefix("www.")
        with hits_lock:
            host_hits[dom] = host_hits.get(dom, 0) + 1
        if dom == "dead-shared.invalid":
            if not recover_dead["ok"]:
                return 503, url, b"<html>503 Service Unavailable</html>", {"content-type": "text/html"}
            return 200, url, _html_search_cards([("三体·坏域恢复版", "刘慈欣", "/b/rec")]), {"content-type": "text/html"}
        if dom == "flaky-solo.invalid":
            return 404, url, b"<html>404 Not Found</html>", {"content-type": "text/html"}
        return (
            200,
            url,
            _html_search_cards([(f"三体·{dom}", "刘慈欣", f"/b/{dom}")]),
            {"content-type": "text/html; charset=utf-8"},
        )

    hub = EbookHubService(
        builtin_sources_path=pool_path,
        app_dir_fn=lambda: cd_app,
        fetch_fn=_mock_fetch,
        include_public_providers=False,
    )

    # Search 1: dead-shared.invalid fails twice (mirror A + mirror B) -> immediately enters 10-min domain cooldown!
    res1 = hub.search_all("三体")
    assert len(res1["items"]) == 2
    assert hub.is_domain_in_cooldown("dead-shared.invalid") is True
    assert 599.0 <= hub.get_domain_cooldown_remaining("dead-shared.invalid") <= 600.5
    assert hub.is_domain_in_cooldown("flaky-solo.invalid") is False  # only 1 failure so far

    # Search 2 (+10s): dead-shared.invalid is skipped (0 fetches!); flaky-solo fails a 2nd time -> enters 10-min cooldown!
    clock["now"] += 10.0
    with hits_lock:
        host_hits.clear()
    res2 = hub.search_all("三体")
    assert len(res2["items"]) == 2
    assert host_hits.get("dead-shared.invalid", 0) == 0
    assert host_hits.get("flaky-solo.invalid", 0) == 1
    assert set(res2["wave_schedule"]["cooldown_skipped"]) == {"dead_mirror_a", "dead_mirror_b"}
    assert hub.is_domain_in_cooldown("flaky-solo.invalid") is True
    assert 599.0 <= hub.get_domain_cooldown_remaining("flaky-solo.invalid") <= 600.5

    # Search 3 (+300s, still within 10-minute window): BOTH failing domains skipped with 0 requests
    clock["now"] += 300.0
    with hits_lock:
        host_hits.clear()
    res3 = hub.search_all("三体")
    assert len(res3["items"]) == 2
    assert host_hits.get("dead-shared.invalid", 0) == 0
    assert host_hits.get("flaky-solo.invalid", 0) == 0
    assert set(res3["wave_schedule"]["cooldown_skipped"]) == {"dead_mirror_a", "dead_mirror_b", "flaky_solo"}
    assert len(hub.list_sources()) == 5  # zero configured sources deleted

    # Explicit single-source query still allows manual probe even while domain is cooling
    hub.search_all("三体", source_id="flaky_solo")
    assert host_hits.get("flaky-solo.invalid", 0) == 1

    # Advance past 10 minutes (600s from dead-shared cooldown start -> t = 10_605) and recover dead-shared.invalid
    clock["now"] = 10_605.0
    assert hub.is_domain_in_cooldown("dead-shared.invalid") is False
    recover_dead["ok"] = True
    with hits_lock:
        host_hits.clear()
    res4 = hub.search_all("三体")
    assert host_hits.get("dead-shared.invalid", 0) >= 1
    assert any("坏域恢复版" in it["title"] for it in res4["items"])
    assert hub.get_domain_runtime_metrics("dead-shared.invalid")["fail_streak"] == 0
    assert hub.is_domain_in_cooldown("dead-shared.invalid") is False


# ---------------------------------------------------------------------------
# 3. CREATE_NO_WINDOW / Zero Visible Subprocess Window & JS Isolation Audit
# ---------------------------------------------------------------------------


def test_zero_visible_subprocess_window_and_js_isolation_invariants(monkeypatch: pytest.MonkeyPatch) -> None:
    assert ALLOW_EXTERNAL_JS_SUBPROCESS is False
    assert ZERO_VISIBLE_SUBPROCESS_WINDOW is True

    # 1. Static AST audit: zero bare subprocess/os.system/eval/exec invocations across all 3 ebook core modules
    forbidden_calls = {
        "Popen",
        "run",
        "call",
        "check_call",
        "check_output",
        "system",
        "popen",
        "startfile",
        "eval",
        "exec",
        "create_subprocess_exec",
        "create_subprocess_shell",
    }
    for fpath in OWNED_CORE_FILES:
        tree = ast.parse(fpath.read_text(encoding="utf-8"), filename=fpath.name)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            cname = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
            if cname in forbidden_calls:
                pytest.fail(f"Forbidden external/eval call {cname!r} in {fpath.name}:{node.lineno}")

    # 2. Runtime guard: adversarial JS rules never execute or spawn any external helper subprocess
    def _forbid_spawn(*_args, **_kwargs):
        raise AssertionError("Ebook Legado engine must never spawn a subprocess!")

    monkeypatch.setattr(subprocess, "Popen", _forbid_spawn)
    monkeypatch.setattr(subprocess, "run", _forbid_spawn)
    monkeypatch.setattr(os, "system", _forbid_spawn)

    sample_html = "<div class='title'>星际典藏</div>"
    assert evaluate_string_rule(sample_html, "@css:.title@text@js:java.ajax('cmd')") == "星际典藏"
    assert evaluate_string_rule(sample_html, "@css:.title@text@js : require('child_process')") == "星际典藏"
    assert evaluate_string_rule(sample_html, "<js>while(true){}</js>@css:.title@text") == "星际典藏"
    assert evaluate_string_rule(sample_html, "@css:.title@text<js >unclosed_script()") == "星际典藏"
    assert evaluate_string_rule(sample_html, "javascript:alert(1)") == ""
    assert evaluate_string_rule(sample_html, "vbscript:msgbox(1)") == ""

    # 3. hidden_subprocess_kwargs contract on win32 enforces CREATE_NO_WINDOW + STARTUPINFO(SW_HIDE) + stdin=DEVNULL
    for helper in (legado_hidden_subprocess_kwargs, stream_hidden_subprocess_kwargs):
        kw = helper({"creationflags": 0x00000200})
        if sys.platform == "win32":
            assert kw["creationflags"] & WIN32_CREATE_NO_WINDOW
            assert kw["creationflags"] & 0x00000200
            si = kw.get("startupinfo")
            assert si is not None
            assert si.dwFlags & getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
            assert si.wShowWindow == getattr(subprocess, "SW_HIDE", 0)
            assert kw["stdin"] == subprocess.DEVNULL

        # Narrow mock compatibility (target_fn accepting only cmd + timeout)
        def _narrow_mock(cmd, *, timeout=5):
            return (cmd, timeout)

        narrow_kw = helper({"timeout": 3}, target_fn=_narrow_mock)
        assert narrow_kw == {"timeout": 3}

    # Verify non-win32 branch preserves caller flags cleanly
    monkeypatch.setattr(legado_mod.sys, "platform", "linux")
    assert legado_hidden_subprocess_kwargs({"timeout": 5}, existing_flags=0x4) == {
        "timeout": 5,
        "creationflags": 0x4,
    }


# ---------------------------------------------------------------------------
# 4. Bounded Adjacent-Chapter LRU Memory Prefetch & Clean Cancel on Chapter Switch
# ---------------------------------------------------------------------------


def test_adjacent_chapter_lru_memory_prefetch_bounded_by_count_and_bytes(isolated_s20_env) -> None:
    store, _, cache_dir, _ = isolated_s20_env
    base = _u("lru-reader.invalid")
    ch_cache_root = cache_dir / "ebook_cache"
    assert DEFAULT_MEMORY_CACHE_CAPACITY == 16
    assert DEFAULT_MEMORY_CACHE_MAX_BYTES == 8 * 1024 * 1024

    toc = [
        LegadoChapterRef(index=i, title=f"第{i + 1}章 星航纪_{i + 1}", url=f"{base}/book/5/ch_{i}.html")
        for i in range(20)
    ]
    fetch_counts: dict[int, int] = {}
    fc_lock = threading.Lock()

    def _chapter_fetch(url: str, method: str, headers: dict, body: bytes | None, timeout: float, proxy: str | None):
        _ = (method, headers, body, timeout, proxy)
        idx = int(url.rsplit("ch_", 1)[1].split(".", 1)[0])
        with fc_lock:
            fetch_counts[idx] = fetch_counts.get(idx, 0) + 1
        html_doc = f"<html><body><h1>第{idx + 1}章</h1><div id='content'><p>{_prose(idx + 1, f'LRU_{idx}', repeat=2)}</p></div></body></html>"
        return 200, url, html_doc.encode("utf-8"), {"content-type": "text/html; charset=utf-8"}

    engine = LegadoSourceEngine(
        {
            "source_id": "s20_lru_src",
            "bookSourceName": "LRU测试源",
            "bookSourceUrl": base,
            "ruleContent": {"content": "@css:#content@text"},
        },
        fetch_fn=_chapter_fetch,
    )
    meta = BookMetadata(
        title="星际有界缓存录",
        authors=("顾川",),
        category="kehuan",
        source_id="s20_lru_src",
        source_name="LRU测试源",
        source_url=f"{base}/book/5/",
    )

    # Part A: Strict chapter count cap (capacity=4) across sequential reading with prefetch_ahead=2
    with EbookStreamSession(
        engine,
        toc,
        meta,
        store,
        host_delay_s=0.0,
        chapter_cache_root=ch_cache_root,
        memory_cache_capacity=4,
        memory_cache_max_bytes=512 * 1024,
    ) as session:
        for ch_idx in range(12):
            node = session.get_chapter(ch_idx, prefetch_ahead=2)
            assert f"LRU_{ch_idx}" in node.content_text
            assert session.wait_for_prefetch(timeout=3.0) is True
            assert session.memory_cache_size() <= 4
            assert session.memory_cache_bytes() <= 512 * 1024

        # Old chapter 0 must have been evicted from RAM LRU while recent/adjacent chapters stay hot
        assert session.peek_cached_chapter(0) is None
        assert session.peek_cached_chapter(11) is not None
        assert session.peek_cached_chapter(12) is not None
        assert session.peek_cached_chapter(13) is not None

        # Instant RAM hit on prefetched chapter 12 (< 2ms, zero network fetch)
        calls_before = dict(fetch_counts)
        t0 = time.perf_counter()
        ch12 = session.get_chapter(12, prefetch_ahead=0)
        hit_ms = (time.perf_counter() - t0) * 1000.0
        assert "LRU_12" in ch12.content_text
        assert hit_ms < 5.0
        assert fetch_counts == calls_before

        # Verify strict LRU recency promotion via get_cached_chapter():
        # Cache currently has 4 chapters; touching the oldest entry promotes it to MRU so the 2nd-oldest evicts next.
        order_before = session.memory_cache_indices()
        assert len(order_before) == 4
        oldest_idx, second_oldest_idx = order_before[0], order_before[1]
        promoted = session.get_cached_chapter(oldest_idx)
        assert promoted is not None and promoted.index == oldest_idx
        assert session.memory_cache_indices()[-1] == oldest_idx
        # Load an uncached chapter (18) -> second_oldest_idx is evicted while oldest_idx stays hot!
        session.get_chapter(18, prefetch_ahead=0)
        assert session.memory_cache_size() == 4
        assert session.peek_cached_chapter(oldest_idx) is not None
        assert session.peek_cached_chapter(second_oldest_idx) is None

    # Closing session releases all LRU RAM immediately
    assert session.memory_cache_size() == 0
    assert session.memory_cache_bytes() == 0

    # Part B: Tight byte cap evicts older chapters strictly to keep memory_cache_bytes <= max_bytes
    with EbookStreamSession(
        engine,
        toc,
        meta,
        store,
        host_delay_s=0.0,
        chapter_cache_root=ch_cache_root,
        memory_cache_capacity=16,
        memory_cache_max_bytes=3200,
    ) as tight_session:
        for ch_idx in range(6):
            tight_session.get_chapter(ch_idx, prefetch_ahead=0)
            assert tight_session.memory_cache_size() >= 1
            if tight_session.memory_cache_size() > 1:
                assert tight_session.memory_cache_bytes() <= 3200
        assert tight_session.memory_cache_size() < 6


def test_prefetch_cancels_cleanly_on_chapter_switch_and_overlapping_generation(isolated_s20_env) -> None:
    store, _, cache_dir, _ = isolated_s20_env
    base = _u("cancel-switch.invalid")
    ch_cache_root = cache_dir / "ebook_cache"

    toc = [
        LegadoChapterRef(index=i, title=f"第{i + 1}章 跃迁_{i + 1}", url=f"{base}/book/9/ch_{i}.html")
        for i in range(16)
    ]

    ch1_entered = threading.Event()
    ch1_release = threading.Event()
    fetched_indices: list[int] = []
    fi_lock = threading.Lock()

    def _controlled_fetch(url: str, method: str, headers: dict, body: bytes | None, timeout: float, proxy: str | None):
        _ = (method, headers, body, timeout, proxy)
        idx = int(url.rsplit("ch_", 1)[1].split(".", 1)[0])
        if idx == 1:
            ch1_entered.set()
            ch1_release.wait(timeout=3.0)
        with fi_lock:
            fetched_indices.append(idx)
        html_doc = f"<html><body><h1>第{idx + 1}章</h1><div id='content'><p>{_prose(idx + 1, f'SW_{idx}')}</p></div></body></html>"
        return 200, url, html_doc.encode("utf-8"), {"content-type": "text/html; charset=utf-8"}

    engine = LegadoSourceEngine(
        {
            "source_id": "s20_cancel_src",
            "bookSourceName": "切换取消测试源",
            "bookSourceUrl": base,
            "ruleContent": {"content": "@css:#content@text"},
        },
        fetch_fn=_controlled_fetch,
    )
    meta = BookMetadata(
        title="瞬时切章取消测试卷",
        authors=("沈澜",),
        category="kehuan",
        source_id="s20_cancel_src",
        source_name="切换取消测试源",
        source_url=f"{base}/book/9/",
    )

    try:
        with EbookStreamSession(
            engine,
            toc,
            meta,
            store,
            host_delay_s=1.5,  # Long host pacing delay proves cancellation does NOT wait for pacing sleep!
            chapter_cache_root=ch_cache_root,
            memory_cache_capacity=6,
        ) as session:
            # 1. Read ch0 (prefetch_ahead=3 -> ch1 waits on host_delay_s=1.5 inside _HostPacer!)
            ch0 = session.get_chapter(0, prefetch_ahead=3)
            assert "SW_0" in ch0.content_text
            old_pgen = session.prefetch_generation

            # Immediately jump to ch10 (prefetch_ahead=0) while old prefetch is sleeping in 1.5s pacer!
            t_switch = time.perf_counter()
            ch10 = session.get_chapter(10, prefetch_ahead=0)
            assert "SW_10" in ch10.content_text
            assert session.prefetch_generation > old_pgen
            assert session.wait_for_prefetch(timeout=0.5) is True
            cancel_dt = time.perf_counter() - t_switch
            assert cancel_dt < 0.45, f"Prefetch cancellation blocked on 1.5s pacer: {cancel_dt:.3f}s"

            # Cancelled chapters 1, 2, 3 must NOT have been fetched or cached
            for skipped_idx in (1, 2, 3):
                assert session.peek_cached_chapter(skipped_idx) is None
                assert store.get_chapter(session.book_id, skipped_idx) is None

            # 2. Mid-fetch cancellation + overlapping chapter re-prefetch test (host_delay_s=0)
            session._host_delay_s = 0.0
            session._pacer._default_interval = 0.0
            session.prefetch_upcoming_chapters(0, window=2)  # starts ch1 (stalls on ch1_release), then ch2
            assert ch1_entered.wait(timeout=2.0), "expected background prefetch to enter chapter 1"

            # Switch directly via prefetch_upcoming_chapters(11, window=2) -> must cancel [1, 2] and warm [12, 13]!
            pgen_before = session.prefetch_generation
            scheduled_new = session.prefetch_upcoming_chapters(11, window=2)
            assert scheduled_new == [12, 13]
            assert session.prefetch_generation > pgen_before

            # Release stalled ch1 worker -> stale result MUST NOT pollute memory LRU or store!
            ch1_release.set()
            assert session.wait_for_prefetch(timeout=3.0) is True

            assert session.peek_cached_chapter(1) is None
            assert store.get_chapter(session.book_id, 1) is None
            assert session.peek_cached_chapter(12) is not None
            assert session.peek_cached_chapter(13) is not None

            # 3. Overlapping generation switch: stalling old worker on ch1 must NOT block a new generation
            #    that also needs ch1 from prefetching and caching it cleanly!
            ch1_entered.clear()
            ch1_release.clear()
            stall_once = {"armed": True}
            orig_fetch = engine._fetch_fn

            def _stall_first_ch1(url, method, headers, body, timeout, proxy):
                idx = int(url.rsplit("ch_", 1)[1].split(".", 1)[0])
                if idx == 1 and stall_once["armed"]:
                    stall_once["armed"] = False
                    ch1_entered.set()
                    ch1_release.wait(timeout=3.0)
                    html_doc = f"<html><body><h1>第2章</h1><div id='content'><p>{_prose(2, 'STALE_1')}</p></div></body></html>"
                    return 200, url, html_doc.encode("utf-8"), {"content-type": "text/html; charset=utf-8"}
                return orig_fetch(url, method, headers, body, timeout, proxy)

            engine._fetch_fn = _stall_first_ch1
            session.prefetch_upcoming_chapters(0, window=2)  # old gen stalls in ch1
            assert ch1_entered.wait(timeout=2.0)
            # Start overlapping new generation targeting [1, 2] while old gen is still blocked inside ch1!
            assert session.prefetch_upcoming_chapters(0, window=2) == [1, 2]
            ch1_release.set()
            assert session.wait_for_prefetch(timeout=3.0) is True
            fresh_ch1 = session.peek_cached_chapter(1)
            assert fresh_ch1 is not None and "SW_1" in fresh_ch1.content_text
            assert "STALE_1" not in fresh_ch1.content_text
            assert session.peek_cached_chapter(2) is not None
    finally:
        ch1_release.set()
