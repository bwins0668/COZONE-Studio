"""Regression suite for v1.1.0 S24: six-pool source_pool_gate, Setup EXE release_gate v1.1.0, and v110 external test docs."""
from __future__ import annotations

from dataclasses import dataclass
import json
import shutil
import subprocess
import sys
import threading
import time
from types import ModuleType
from pathlib import Path
import zipfile

import pytest

from cozone.core import app_updater
from tools import release_gate, source_pool_gate

REPO_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable


def _make_v110_readme(*, extra_current: str = "", extra_history: str = "") -> str:
    setup_name = release_gate.expected_windows_name("1.1.0", "full")
    return (
        "# COZONE v1.1.0（Windows / macOS）\n\n"
        "当前版本：**v1.1.0**。\n\n"
        "内置 `obsidian`、`midnight`、`alabaster`、`paper` 四套深浅主题。\n\n"
        "### 五大主工作台\n"
        "- **影院**（`Ctrl+Shift+1`）\n"
        "- **直播**（`Ctrl+Shift+2`）\n"
        "- **音乐**（`Ctrl+Shift+3`）\n"
        "- **采集**（`Ctrl+Shift+4`）\n"
        "- **电子书**（`Ctrl+Shift+5`）\n\n"
        "快捷键：`Ctrl+Shift+1 / 2 / 3 / 4 / 5`，隔离启动：`Start-COZONE-Test.cmd` / `--test-profile`。\n"
        f"Windows 安装程序：`{setup_name}`（配 `SHA256SUMS-win64.txt`）。\n"
        f"{extra_current}\n"
        "---\n\n"
        "## 历史版本记录\n\n"
        "### v1.1.0\n\n"
        f"- 六大源池扩充与向导安装升级。{extra_history}\n\n"
        "### v1.0.9\n\n- 单文件向导安装。\n\n"
        "### v1.0.0\n\n- 跨平台支持。\n\n"
        "### v0.99.0\n\n- 视觉与代理优化。\n\n"
        "### v0.98.0\n\n- 断流与存储优化。\n"
    )


def _stage_v110_synthetic_release(
    root: Path,
    *,
    version: str = "1.1.0",
    with_shortcut: bool = False,
) -> dict[str, object]:
    """Build an isolated synthetic v1.1.0 Windows Setup EXE release + pack_dir using real docs/v110-external-test.md."""
    fake_repo = root / "repo"
    (fake_repo / "docs").mkdir(parents=True, exist_ok=True)
    (fake_repo / "assets" / "portable").mkdir(parents=True, exist_ok=True)
    (fake_repo / "cozone").mkdir(parents=True, exist_ok=True)
    (fake_repo / "cozone" / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8", newline="\n")
    (fake_repo / "README.md").write_text(_make_v110_readme(), encoding="utf-8", newline="\n")
    (fake_repo / "LICENSE").write_text("GPL-2.0\n", encoding="utf-8", newline="\n")
    (fake_repo / "THIRD_PARTY_NOTICES.md").write_text("# Third Party Notices\n", encoding="utf-8", newline="\n")
    (fake_repo / "assets" / "portable" / "Start-COZONE-Test.cmd").write_text(
        "@echo off\nCOZONE.exe --test-profile\n", encoding="utf-8", newline="\n"
    )
    real_ext = REPO_ROOT / "docs" / "v110-external-test.md"
    shutil.copy2(real_ext, fake_repo / "docs" / "v110-external-test.md")

    source_root = root / "out"
    release_dir = source_root / "release"
    dist_dir = source_root / "dist-full" / "COZONE"
    release_dir.mkdir(parents=True, exist_ok=True)
    dist_dir.mkdir(parents=True, exist_ok=True)

    runtime_entries: dict[str, bytes] = {
        "COZONE.exe": release_gate._make_minimal_pe_bytes(b"COZONE-110-APP"),
        "_internal/cozone_variant.txt": b"full\n",
        "_internal/imageio_ffmpeg/binaries/ffmpeg-win-x86_64-v7.1.exe": app_updater.make_minimal_pe_bytes(b"FFMPEG"),
        "_internal/deno/deno.exe": app_updater.make_minimal_pe_bytes(b"DENO"),
        "_internal/PySide6/QtWebEngineProcess.exe": app_updater.make_minimal_pe_bytes(b"QWEP"),
        "_internal/PySide6/resources/v8_context_snapshot.bin": b"V8SNAP",
    }
    for i in range(6):
        runtime_entries[f"_internal/mod_{i:02d}.dat"] = f"payload-{i}".encode("utf-8")
    for rel, content in runtime_entries.items():
        dst = dist_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(content)

    release_gate.prepare_bundle_docs(fake_repo, dist_dir, version)

    setup_name = release_gate.expected_windows_name(version, "full")
    setup_exe = release_dir / setup_name
    installer_bytes = app_updater.make_minimal_pe_bytes(f"INNO-SETUP-v{version}".encode("ascii"))
    setup_exe.write_bytes(installer_bytes)

    man_res = release_gate.write_release_manifest(source_root, version, ["full"])
    setup_sha = str(man_res["hashes"][setup_name])  # type: ignore[index]

    pack_dir = root / "pack" / f"v{version}"
    pack_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(setup_exe, pack_dir / setup_name)
    shutil.copy2(real_ext, pack_dir / "外测说明.md")
    (pack_dir / release_gate.PACK_MANIFEST_NAME).write_text(
        f"{setup_sha}  {setup_name}\n", encoding="utf-8", newline="\n"
    )
    (pack_dir / "测试说明.txt").write_text(
        f"COZONE v{version} 向导安装说明\n安装包：{setup_name}\n校验清单：SHA256SUMS.txt\n",
        encoding="utf-8",
        newline="\n",
    )

    install_root = root / "programs"
    installed_dir = install_root / "COZONE"
    shutil.copytree(dist_dir, installed_dir)
    licenses_dir = installed_dir / "licenses"
    licenses_dir.mkdir(parents=True, exist_ok=True)
    comp_path = licenses_dir / release_gate.COMPANION_NAME
    with zipfile.ZipFile(comp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("README.txt", "synthetic gpl source companion\n")
    comp_sha = release_gate.sha256_file(comp_path)

    desktop_dir = root / "desktop"
    desktop_dir.mkdir(parents=True, exist_ok=True)
    lnk_path = desktop_dir / "COZONE 最新版.lnk"
    if with_shortcut:
        release_gate._create_windows_shortcut(lnk_path, installed_dir / "COZONE.exe", installed_dir)

    receipt = {
        "version": version,
        "installer": setup_name,
        "sha256": setup_sha,
        "size": len(installer_bytes),
        "zero_zip_files": True,
        "zip_files": [],
        "files": [setup_name, release_gate.PACK_MANIFEST_NAME, "外测说明.md", "测试说明.txt"],
    }
    (pack_dir / release_gate.DELIVERY_RECEIPT_NAME).write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return {
        "fake_repo": fake_repo,
        "source_root": source_root,
        "release_dir": release_dir,
        "dist_dir": dist_dir,
        "pack_dir": pack_dir,
        "install_root": install_root,
        "installed_dir": installed_dir,
        "desktop_dir": desktop_dir,
        "setup_name": setup_name,
        "setup_exe": setup_exe,
        "setup_sha": setup_sha,
        "companion_sha": comp_sha,
    }


def _make_base_synthetic_pools() -> dict[str, list[source_pool_gate.PoolSourceItem]]:
    return {
        "cinema": [
            source_pool_gate.PoolSourceItem("cinema", "cinema", "vod_a", "线路A", True, ("https://vod-a.example.com/api",)),
            source_pool_gate.PoolSourceItem("cinema", "cinema", "vod_b", "线路B", True, ("https://vod-b.example.com/api",)),
        ],
        "live": [
            source_pool_gate.PoolSourceItem("live", "channels", "ch_1", "新闻台", True, ("https://live.example.com/1.m3u8",)),
            source_pool_gate.PoolSourceItem("live", "epg_guides", "epg:tw", "EPG TW", True, ("https://epg.example.com/tw.xml.gz",)),
        ],
        "music_radio": [
            source_pool_gate.PoolSourceItem("music_radio", "podcasts", "pod_1", "科技播客", True, ("https://pod.example.com/rss.xml",)),
        ],
        "ebook": [
            source_pool_gate.PoolSourceItem("ebook", "ebook", "book_1", "公版书库", True, ("https://books.example.com/opds",)),
        ],
        "netdisk": [
            source_pool_gate.PoolSourceItem("netdisk", "netdisk", "pan_1", "聚合搜盘", True, ("https://pan.example.com/?q={keyword}",)),
        ],
        "portal_media": [
            source_pool_gate.PoolSourceItem(
                "portal_media",
                "portal_video",
                "raw_sensitive_key_alpha",
                "Raw Sensitive Site Title",
                True,
                ("https://video-alpha.example.com/api",),
                sensitive_surface=True,
            ),
            source_pool_gate.PoolSourceItem(
                "portal_media",
                "comic",
                "comic:mangadex",
                "MangaDex",
                True,
                ("https://api.mangadex.org",),
            ),
        ],
    }


# =====================================================================
# 1. tools/source_pool_gate.py — Static Audit, Dynamic Discovery & CLI
# =====================================================================


def test_source_pool_gate_repo_audit_static_and_neutral_report(tmp_path: Path) -> None:
    out_json = tmp_path / "audit_static.json"
    proc = subprocess.run(
        [
            PYTHON,
            "-B",
            "-X",
            "utf8",
            str(REPO_ROOT / "tools" / "source_pool_gate.py"),
            "audit-static",
            "--out",
            str(out_json),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert out_json.is_file()

    raw_bytes = out_json.read_bytes()
    assert b"\r\n" not in raw_bytes
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")

    raw_text = raw_bytes.decode("utf-8")
    assert release_gate.FORBIDDEN_DISCLOSURE_RE.findall(raw_text) == []
    assert release_gate.FORBIDDEN_DISCLOSURE_RE.findall(proc.stdout) == []

    report = json.loads(raw_text)
    assert report["ok"] is True
    assert report["mode"] == "audit-static"
    assert report["forbidden_disclosure_hits"] == 0
    assert report["violations"] == []
    assert set(report["pools"].keys()) == set(source_pool_gate.POOL_NAMES)
    for pool_key in source_pool_gate.POOL_NAMES:
        p_info = report["pools"][pool_key]
        assert p_info["total"] >= 1
        assert p_info["enabled"] >= 1
        assert p_info["duplicate_ids"] == []
        assert p_info["invalid_urls"] == []
        assert p_info["ssrf_violations"] == []
        assert p_info["forbidden_disclosure_hits"] == 0

    # Neutral portal_media contract: contains portal_video & comic subpools, zero archived_legacy entries
    pm = report["pools"]["portal_media"]
    assert pm["subpools"]["portal_video"] >= 30
    assert pm["subpools"]["comic"] >= 2


def test_source_pool_gate_excludes_disabled_pansou_local_but_catches_enabled_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.core import netdisk_search_store
    from cozone.core.netdisk_search_models import NetdiskSource

    netdisk_items = source_pool_gate.collect_netdisk_pool()
    ids = {it.source_id for it in netdisk_items}
    assert "pansou_local" not in ids
    assert "preset_panseek_local" not in ids

    # If pansou_local were mistakenly flipped to enabled=True, it MUST NOT be excluded and MUST fail SSRF audit
    bad_local = NetdiskSource(
        id="pansou_local",
        name="误开启本机源",
        kind="pansou_api",
        endpoint="http://127.0.0.1:8888/api/search",
        enabled=True,
        needs_proxy=False,
    )
    monkeypatch.setattr(netdisk_search_store, "default_netdisk_sources", lambda: (bad_local,))
    monkeypatch.setattr(netdisk_search_store, "curated_netdisk_source_presets", lambda: ())

    pools = _make_base_synthetic_pools()
    pools["netdisk"] = source_pool_gate.collect_netdisk_pool()
    res = source_pool_gate.audit_static(pools)
    assert res["ok"] is False
    assert len(res["pools"]["netdisk"]["ssrf_violations"]) == 1


def test_source_pool_gate_dynamic_audiophile_radios_and_open_comics_compat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cozone.core import free_music_hub

    @dataclass(frozen=True)
    class _FakeRadio:
        id: str
        name: str
        stream_url: str
        enabled: bool = True

    fake_radios = (
        _FakeRadio("radio_linn_jazz", "Linn Jazz Studio", "https://radio.linn.co.uk/jazz"),
        {"id": "radio_somafm_groovesalad", "title": "SomaFM Groove Salad", "url": "https://ice2.somafm.com/groovesalad-256-mp3"},
    )
    monkeypatch.setattr(free_music_hub, "BUILTIN_AUDIOPHILE_RADIOS", fake_radios, raising=False)
    music_items = source_pool_gate.collect_music_radio_pool()
    music_ids = {it.source_id for it in music_items}
    assert {"radio_linn_jazz", "radio_somafm_groovesalad"}.issubset(music_ids)

    # Simulate wave-1 cozone.core.comic_open_sources expansion with 8 online comic sources
    fake_comic_mod = ModuleType("cozone.core.comic_open_sources")
    fake_comic_mod.BUILTIN_COMIC_SOURCES = tuple(  # type: ignore[attr-defined]
        {
            "id": f"open_comic_{idx}",
            "name": f"Open Comic {idx}",
            "url": f"https://comic-{idx}.example.org/api",
            "enabled": True,
        }
        for idx in range(1, 9)
    )
    monkeypatch.setitem(sys.modules, "cozone.core.comic_open_sources", fake_comic_mod)
    pm_items = source_pool_gate.collect_portal_media_pool()
    comic_items = [it for it in pm_items if it.subpool == "comic"]
    assert len(comic_items) >= 8
    audit = source_pool_gate.audit_static(
        {**_make_base_synthetic_pools(), "portal_media": pm_items},
        min_counts=source_pool_gate.parse_min_counts("comic=8"),
    )
    assert audit["ok"] is True


@pytest.mark.parametrize("target_pool", list(source_pool_gate.POOL_NAMES))
def test_source_pool_gate_rejects_duplicate_ids_in_every_pool(target_pool: str) -> None:
    pools = _make_base_synthetic_pools()
    first = pools[target_pool][0]
    dup = source_pool_gate.PoolSourceItem(
        pool=target_pool,
        subpool=first.subpool,
        source_id=first.source_id,
        name="Duplicate Copy",
        enabled=True,
        urls=("https://dup-target.example.com/feed",),
        sensitive_surface=first.sensitive_surface,
    )
    pools[target_pool].append(dup)

    res = source_pool_gate.audit_static(pools)
    assert res["ok"] is False
    assert first.public_id() in res["pools"][target_pool]["duplicate_ids"]
    assert any(target_pool in v for v in res["violations"])


@pytest.mark.parametrize(
    ("bad_url", "expected_bucket"),
    [
        ("http://127.0.0.1:8080/api/vod", "ssrf_violations"),
        ("http://localhost:9000/search", "ssrf_violations"),
        ("http://[::1]:8000/live.m3u8", "ssrf_violations"),
        ("http://[::ffff:127.0.0.1]/api", "ssrf_violations"),
        ("http://10.0.0.8/api.php", "ssrf_violations"),
        ("http://172.16.31.5/vod", "ssrf_violations"),
        ("http://192.168.1.100/m3u", "ssrf_violations"),
        ("http://169.254.169.254/latest/meta-data/", "ssrf_violations"),
        ("http://100.64.0.10/internal", "ssrf_violations"),
        ("http://0177.0.0.1/api", "ssrf_violations"),
        ("http://0x7f000001/api", "ssrf_violations"),
        ("https://box.local/api", "ssrf_violations"),
        ("https://service.internal/feed", "ssrf_violations"),
        ("http://intranet/vod", "ssrf_violations"),
        ("https://hidden.onion/feed", "ssrf_violations"),
        ("file:///C:/Windows/System32/drivers/etc/hosts", "invalid_urls"),
        ("ftp://files.example.com/archive.zip", "invalid_urls"),
        ("javascript:alert(1)", "invalid_urls"),
        ("https://admin:secret@vod.example.com/api", "invalid_urls"),
        ("https://{host_inject}/api", "invalid_urls"),
        ("", "invalid_urls"),
    ],
)
def test_source_pool_gate_rejects_ssrf_and_invalid_urls(bad_url: str, expected_bucket: str) -> None:
    pools = _make_base_synthetic_pools()
    pools["cinema"].append(
        source_pool_gate.PoolSourceItem(
            pool="cinema",
            subpool="cinema",
            source_id="bad_injected_src",
            name="Bad Source",
            enabled=True,
            urls=(bad_url,) if bad_url else (),
        )
    )
    res = source_pool_gate.audit_static(pools)
    assert res["ok"] is False
    assert len(res["pools"]["cinema"][expected_bucket]) >= 1


@pytest.mark.parametrize("forbidden_word", ["JavDB", "五击", "五次", "连点", "隐藏入口", "隐藏工作区"])
def test_source_pool_gate_catches_and_redacts_forbidden_disclosure_terms(
    tmp_path: Path, forbidden_word: str
) -> None:
    pools = _make_base_synthetic_pools()
    pools["ebook"].append(
        source_pool_gate.PoolSourceItem(
            pool="ebook",
            subpool="ebook",
            source_id="leak_book_src",
            name=f"测试书源 {forbidden_word}",
            enabled=True,
            urls=("https://clean-books.example.org/catalog",),
            note=f"备注含禁词 {forbidden_word}",
        )
    )
    res = source_pool_gate.audit_static(pools)
    assert res["ok"] is False
    assert res["forbidden_disclosure_hits"] >= 2
    assert res["pools"]["ebook"]["forbidden_disclosure_hits"] == 2

    # Serialized JSON audit report MUST NOT echo the forbidden disclosure word into public logs
    out_file = tmp_path / f"redacted_{hash(forbidden_word) & 0xFFFF}.json"
    source_pool_gate.write_json_report(out_file, res)
    saved_text = out_file.read_text(encoding="utf-8")
    assert release_gate.FORBIDDEN_DISCLOSURE_RE.findall(saved_text) == []


def test_source_pool_gate_min_counts_wave2_thresholds_positive_and_negative() -> None:
    spec = "cinema=50,ebook=85,netdisk=28,live=260,vhub=60,comic=8"
    thresholds = source_pool_gate.parse_min_counts(spec)
    assert thresholds == {
        "cinema": 50,
        "ebook": 85,
        "netdisk": 28,
        "live": 260,
        "portal_video": 60,
        "comic": 8,
    }

    expanded_pools: dict[str, list[source_pool_gate.PoolSourceItem]] = {
        "cinema": [
            source_pool_gate.PoolSourceItem("cinema", "cinema", f"cin_{i}", f"影源{i}", True, (f"https://c{i}.example.com/vod",))
            for i in range(50)
        ],
        "live": [
            source_pool_gate.PoolSourceItem("live", "channels", f"live_{i}", f"频道{i}", True, (f"https://l{i}.example.com/s.m3u8",))
            for i in range(260)
        ],
        "music_radio": [
            source_pool_gate.PoolSourceItem("music_radio", "podcasts", f"pod_{i}", f"播客{i}", True, (f"https://m{i}.example.com/rss",))
            for i in range(12)
        ],
        "ebook": [
            source_pool_gate.PoolSourceItem("ebook", "ebook", f"eb_{i}", f"书源{i}", True, (f"https://e{i}.example.com/b",))
            for i in range(85)
        ],
        "netdisk": [
            source_pool_gate.PoolSourceItem("netdisk", "netdisk", f"nd_{i}", f"网盘{i}", True, (f"https://n{i}.example.com/q",))
            for i in range(28)
        ],
        "portal_media": [
            *[
                source_pool_gate.PoolSourceItem(
                    "portal_media", "portal_video", f"pv_{i}", f"PV{i}", True, (f"https://pv{i}.example.com/api",), sensitive_surface=True
                )
                for i in range(60)
            ],
            *[
                source_pool_gate.PoolSourceItem("portal_media", "comic", f"comic:c_{i}", f"漫画{i}", True, (f"https://cm{i}.example.com",))
                for i in range(8)
            ],
        ],
    }

    pos = source_pool_gate.audit_static(expanded_pools, min_counts=thresholds)
    assert pos["ok"] is True
    assert pos["threshold_failures"] == []

    # Drop 1 cinema source and 1 comic source -> exact shortfall reported
    short_pools = dict(expanded_pools)
    short_pools["cinema"] = expanded_pools["cinema"][:-1]
    short_pools["portal_media"] = expanded_pools["portal_media"][:-1]
    neg = source_pool_gate.audit_static(short_pools, min_counts=thresholds)
    assert neg["ok"] is False
    failed_keys = {item["key"] for item in neg["threshold_failures"]}
    assert failed_keys == {"cinema", "comic"}

    with pytest.raises(source_pool_gate.SourcePoolGateError, match="未知资源池键名"):
        source_pool_gate.parse_min_counts("unknown_pool=10")
    with pytest.raises(source_pool_gate.SourcePoolGateError, match="负数"):
        source_pool_gate.parse_min_counts("cinema=-1")


def test_source_pool_gate_offline_simulated_probe_live_24_workers(tmp_path: Path) -> None:
    pools = _make_base_synthetic_pools()
    # Add multi-item cinema latencies + mirror fallback item + SSRF blocked item
    pools["cinema"] = [
        source_pool_gate.PoolSourceItem("cinema", "cinema", f"vod_{i}", f"线路{i}", True, (f"https://v{i}.example.com/api",))
        for i in range(1, 11)
    ]
    pools["live"].append(
        source_pool_gate.PoolSourceItem(
            "live",
            "epg_guides",
            "epg:mirror_test",
            "EPG Mirror Failover",
            True,
            ("https://dead-mirror.example.com/epg.xml", "https://good-mirror.example.com/epg.xml"),
        )
    )
    pools["netdisk"].append(
        source_pool_gate.PoolSourceItem(
            "netdisk",
            "netdisk",
            "ssrf_blocked_in_probe",
            "Should Never Reach Network",
            True,
            ("http://127.0.0.1:9999/secret",),
        )
    )

    called_urls: list[str] = []
    seen_threads: set[int] = set()
    lock = threading.Lock()

    def _fake_probe(item: source_pool_gate.PoolSourceItem, url: str, timeout: float) -> tuple[bool, float, int, str]:
        assert timeout > 0
        time.sleep(0.005)
        with lock:
            called_urls.append(url)
            seen_threads.add(threading.get_ident())
        if "dead-mirror.example.com" in url:
            return False, 45.0, 502, "HTTP 502"
        if "v10.example.com" in url:
            return False, 3000.0, 0, "TimeoutError"
        # Deterministic latency 10, 20, ..., 90 ms for vod_1..vod_9
        if item.pool == "cinema" and item.source_id.startswith("vod_"):
            idx = int(item.source_id.split("_")[1])
            return True, float(idx * 10), 200, "HTTP 200"
        return True, 35.0, 200, "HTTP 200"

    report = source_pool_gate.probe_live(pools, workers=24, timeout=3.0, probe_fn=_fake_probe, min_response_rate=0.7)
    assert report["ok"] is True
    assert report["workers"] == 24
    assert len(seen_threads) >= 2
    # SSRF target must be rejected statically BEFORE invoking transport probe_fn
    assert not any("127.0.0.1" in u for u in called_urls)

    cin = report["pools"]["cinema"]
    assert cin["probed"] == 10
    assert cin["ok"] == 9
    assert cin["failed"] == 1
    assert cin["response_rate"] == 0.9
    # Latencies [10, 20, 30, 40, 50, 60, 70, 80, 90] -> P50 = 50.0, P90 = 82.0
    assert cin["p50_ms"] == 50.0
    assert cin["p90_ms"] == 82.0

    # Mirror failover succeeded on second mirror
    live_ids_ok = {row["id"]: row["ok"] for row in report["pools"]["live"]["items"]}
    assert live_ids_ok["epg:mirror_test"] is True

    # Sensitive surface anonymized & zero raw sensitive title/URL leaked in report JSON
    out_probe = tmp_path / "probe_live.json"
    source_pool_gate.write_json_report(out_probe, report)
    probe_txt = out_probe.read_text(encoding="utf-8")
    assert "raw_sensitive_key_alpha" not in probe_txt
    assert "Raw Sensitive Site Title" not in probe_txt
    assert "pm_video_" in probe_txt

    # High min_response_rate gate fails cleanly when actual rate is below floor
    strict_fail = source_pool_gate.probe_live(pools, workers=24, timeout=3.0, probe_fn=_fake_probe, min_response_rate=0.99)
    assert strict_fail["ok"] is False


# =====================================================================
# 2. tools/release_gate.py — v1.1.0 Setup EXE Gate & ZIP Rejection
# =====================================================================


def test_release_gate_v110_self_test_and_backward_compat(tmp_path: Path) -> None:
    # 1. Version naming contract across 1.0.4-1.0.8 (archival zip), 1.0.9 (Setup EXE), and 1.1.0 (Setup EXE)
    assert release_gate.expected_windows_name("1.0.4", "full") == "COZONE-win64-v1.0.4.zip"
    assert release_gate.expected_windows_name("1.0.8", "lite") == "COZONE-win64-lite-v1.0.8.zip"
    assert release_gate.expected_windows_name("1.0.9", "full") == "COZONE-Setup-win64-v1.0.9.exe"
    assert release_gate.expected_windows_name("1.1.0", "full") == "COZONE-Setup-win64-v1.1.0.exe"
    with pytest.raises(release_gate.ReleaseGateError, match="完整版"):
        release_gate.expected_windows_name("1.1.0", "lite")

    # 2. CLI subprocess `--version 1.1.0` runs full 13-case isolated Setup EXE self-test matrix
    report_path = tmp_path / "rg_v110_selftest.json"
    proc = subprocess.run(
        [
            PYTHON,
            "-B",
            "-X",
            "utf8",
            str(REPO_ROOT / "tools" / "release_gate.py"),
            "--self-test",
            "--version",
            "1.1.0",
            "--report",
            str(report_path),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    data = json.loads(report_path.read_text(encoding="utf-8"))
    assert data["ok"] is True
    assert data["version"] == "1.1.0"
    assert data["installer"] == "COZONE-Setup-win64-v1.1.0.exe"
    assert data["passed"] >= 13
    assert "negative_arbitrary_zip_in_release_dir" in {c["name"] for c in data["cases"]}


def test_release_gate_v110_prepare_docs_delivery_and_strict_zip_rejection(tmp_path: Path) -> None:
    env = _stage_v110_synthetic_release(tmp_path / "v110_env", version="1.1.0", with_shortcut=False)
    fake_repo = Path(env["fake_repo"])  # type: ignore[arg-type]
    source_root = Path(env["source_root"])  # type: ignore[arg-type]
    release_dir = Path(env["release_dir"])  # type: ignore[arg-type]
    pack_dir = Path(env["pack_dir"])  # type: ignore[arg-type]
    comp_sha = str(env["companion_sha"])

    # 1. CLI `prepare-docs --version 1.1.0` positive check (repo-only and bundle mode)
    assert release_gate.main(["prepare-docs", "--repo", str(fake_repo), "--version", "1.1.0"]) == 0
    fresh_bundle = tmp_path / "fresh_bundle" / "COZONE"
    fresh_bundle.mkdir(parents=True)
    assert (
        release_gate.main(
            ["prepare-docs", "--repo", str(fake_repo), "--bundle", str(fresh_bundle), "--version", "1.1.0"]
        )
        == 0
    )

    # 2. Historical pre-1.0.9 archive in release/ stays preserved untouched, while v1.1.0 Setup EXE delivery passes
    hist_zip = release_dir / "COZONE-win64-v1.0.5.zip"
    hist_zip.write_bytes(b"historical-105-preserved")
    pos = release_gate.verify_delivery_package(
        version="1.1.0",
        source_root=source_root,
        pack_dir=pack_dir,
        no_install=True,
        strict_payload=True,
        companion_sha256=comp_sha,
    )
    assert pos["ok"] is True
    assert pos["installer"] == "COZONE-Setup-win64-v1.1.0.exe"
    assert hist_zip.read_bytes() == b"historical-105-preserved"

    # 3. Any .zip mixed into release/ (v1.1.0 zip, lite zip, arbitrary zip, nested zip) -> IMMEDIATELY REJECTED
    for bad_rel_zip in (
        release_dir / "COZONE-win64-v1.1.0.zip",
        release_dir / "COZONE-win64-lite-v1.1.0.zip",
        release_dir / "portable-extra.zip",
        release_dir / "nested" / "sneaky.zip",
    ):
        bad_rel_zip.parent.mkdir(parents=True, exist_ok=True)
        bad_rel_zip.write_bytes(b"PK\x03\x04retired")
        try:
            with pytest.raises(release_gate.ReleaseGateError, match="ZIP"):
                release_gate.verify_delivery_package(
                    version="1.1.0",
                    source_root=source_root,
                    pack_dir=pack_dir,
                    no_install=True,
                    companion_sha256=comp_sha,
                )
        finally:
            bad_rel_zip.unlink()

    # 4. Any .zip mixed into pack_dir (top-level or nested) -> IMMEDIATELY REJECTED
    for bad_pack_zip in (
        pack_dir / "COZONE-win64-v1.1.0.zip",
        pack_dir / "companion.zip",
        pack_dir / "sub" / "extra.zip",
    ):
        bad_pack_zip.parent.mkdir(parents=True, exist_ok=True)
        bad_pack_zip.write_bytes(b"PK\x03\x04forbidden-pack-zip")
        try:
            with pytest.raises(release_gate.ReleaseGateError, match="ZIP"):
                release_gate.verify_delivery_package(
                    version="1.1.0",
                    source_root=source_root,
                    pack_dir=pack_dir,
                    no_install=True,
                    companion_sha256=comp_sha,
                )
        finally:
            bad_pack_zip.unlink()

    # 5. Stale 1.0.9 copy-paste leak or retired Windows ZIP mention in v1.1.0 external test doc -> REJECTED
    clean_v110_ext = (REPO_ROOT / "docs" / "v110-external-test.md").read_text(encoding="utf-8")
    with pytest.raises(release_gate.ReleaseGateError, match="1.0.9"):
        release_gate.verify_external_test_doc_content(
            clean_v110_ext + "\n旧版残留：COZONE-Setup-win64-v1.0.9.exe\n", "1.1.0"
        )
    with pytest.raises(release_gate.ReleaseGateError, match="ZIP"):
        release_gate.verify_external_test_doc_content(
            clean_v110_ext + "\n旧包残留：COZONE-win64-v1.0.8.zip\n", "1.1.0"
        )


# =====================================================================
# 3. docs/v110-external-test.md & Pure UTF-8 LF Hygiene Contract
# =====================================================================


def test_v110_external_test_doc_zero_forbidden_words_and_feature_coverage() -> None:
    import cozone

    assert cozone.__version__ == "1.10.0"
    slug = cozone.__version__.replace(".", "")
    assert slug == "1100"
    assert "v110-external-test.md" not in release_gate.external_test_doc_candidates("1.10.0")
    assert release_gate.resolve_external_test_doc(REPO_ROOT, "1.10.0") == REPO_ROOT / "docs" / "v1100-external-test.md"

    doc_path = release_gate.resolve_external_test_doc(REPO_ROOT, "1.1.0")
    assert doc_path == REPO_ROOT / "docs" / "v110-external-test.md"
    text = doc_path.read_text(encoding="utf-8")

    release_gate.verify_external_test_doc_content(text, "1.1.0")
    assert release_gate.find_broken_markdown_links(REPO_ROOT, [doc_path]) == []
    assert release_gate.FORBIDDEN_DISCLOSURE_RE.findall(text) == []
    assert ".zip" not in text.lower()

    for required_kw in (
        "v1.1.0",
        "COZONE-Setup-win64-v1.1.0.exe",
        "SHA256SUMS-win64.txt",
        "`1.1.0`",
        '"1.1.0"',
        "COZONE 最新版",
        "Start-COZONE-Test.cmd",
        "--test-profile",
        "Ctrl+Shift+1 / 2 / 3 / 4 / 5",
        "断点续下",
        "双波",
        "自动切线",
        "字幕",
        "电子书",
        "音乐",
        "直播",
        "同一目录",
        "tasks.json",
        "只读保护",
        "obsidian",
        "midnight",
        "alabaster",
        "paper",
    ):
        assert required_kw in text, f"docs/v110-external-test.md 缺少关键说明项: {required_kw}"


@pytest.mark.parametrize(
    "rel_path",
    [
        "tools/release_gate.py",
        "tools/source_pool_gate.py",
        "docs/v110-external-test.md",
        "tests/test_v110_s24_release_and_source_gate.py",
    ],
)
def test_s24_deliverables_are_pure_utf8_lf_zero_bom(rel_path: str) -> None:
    path = REPO_ROOT / rel_path
    assert path.is_file(), f"Missing S24 deliverable: {path}"
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), f"{rel_path} contains UTF-8 BOM"
    assert b"\r" not in raw, f"{rel_path} contains CR/CRLF line endings"
    raw.decode("utf-8")
