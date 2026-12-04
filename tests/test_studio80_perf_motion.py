"""Studio 8.0 P10 Performance, WCAG Contrast, Motion Lifecycle & 15-Netdisk End-to-End Gate."""
from __future__ import annotations

import gc
import time

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication

from cozone import __version__
from cozone.core.input_analysis import analyse_input, candidates_from_text
from cozone.core.models import TaskSpec
from cozone.core.netdisk_search_models import ALL_SEARCH_PLATFORMS, NetdiskHit, NetdiskSource, rank_netdisk_hits
from cozone.core.platform_groups import ALL_NETDISK_SET
from cozone.core.scheduler import QUEUED, RUNNING, TaskState
from cozone.core.settings import Settings
from cozone.gui.studio.netdisk_search_widget import NetdiskSearchWidget
from cozone.gui.studio.page_transfers import StudioTransferModel
from cozone.gui.studio.theme import (
    _SVG_PATHS,
    TOKENS,
    build_studio_qss,
    studio_theme,
)
from cozone.gui.studio.window import StudioWindow


def _app():
    return QApplication.instance() or QApplication([])


def _rel_luminance(hex_color: str) -> float:
    c = QColor(hex_color)
    chans = []
    for v in (c.redF(), c.greenF(), c.blueF()):
        chans.append(v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4)
    return 0.2126 * chans[0] + 0.7152 * chans[1] + 0.0722 * chans[2]


def _contrast_ratio(fg: str, bg: str) -> float:
    l1, l2 = _rel_luminance(fg), _rel_luminance(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def test_p10_version_and_wcag_tokens_svg_icons() -> None:
    _app()
    assert tuple(int(x) for x in __version__.split(".")[:2]) >= (0, 65)
    for tname, tok in TOKENS.items():
        for req in ("bg", "surface", "surface0", "surface1", "surface2", "surface3", "text", "muted", "accent", "ok", "warn", "err"):
            assert req in tok, f"{tname} missing {req}"
            assert QColor(tok[req]).isValid(), f"{tname}.{req} invalid"
        # WCAG AA text contrast on primary surface
        assert _contrast_ratio(tok["text"], tok["surface"]) >= 4.5, f"{tname} text contrast too low"
        qss = build_studio_qss(tname)
        assert "QMainWindow" in qss and "#studioSplitInspector" in qss

    for icon_name in _SVG_PATHS:
        pm = studio_theme.pixmap(icon_name, "text", 16)
        assert not pm.isNull() and pm.deviceIndependentSize().width() == 16 and pm.deviceIndependentSize().height() == 16


def test_p10_5k_transfers_sync_10k_netdisk_and_frame_clock_cleanup(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace

    app = _app()
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    tasks = {}
    order = []
    for i in range(5000):
        sp = TaskSpec(url=f"https://example.com/v/{i}", platform="bilibili", kind="single", out_dir=str(tmp_path / "dl"))
        st = TaskState(spec=sp, status=RUNNING if i < 2 else QUEUED, cur_name=f"Asset {i}", bytes_done=i * 1024)
        tasks[st.id] = st
        order.append(st.id)
    fake_host = SimpleNamespace(sched=SimpleNamespace(tasks=tasks, order=order, paused_platforms=lambda: {}))

    model = StudioTransferModel(fake_host)
    resets = []
    model.modelReset.connect(lambda: resets.append(True))

    t0 = time.perf_counter()
    full_reset = model.rebuild()
    init_ms = (time.perf_counter() - t0) * 1000.0
    assert full_reset is True and model.rowCount() == 5000
    assert init_ms < 1500.0

    # Progress update across all 5k tasks must emit 0 resets
    resets.clear()
    for st in tasks.values():
        st.bytes_done += 4096
    t1 = time.perf_counter()
    full_reset_2 = model.rebuild()
    inc_ms = (time.perf_counter() - t1) * 1000.0
    assert full_reset_2 is False and not resets
    assert inc_ms < 300.0

    s = Settings(
        out_dir=str(tmp_path / "dl"),
        restore_tasks=False,
        check_updates=False,
        auto_update_kernel=False,
        motion_mode="reduced",
    )

    # 10k netdisk virtual table render check
    from cozone.core.netdisk_search_store import NetdiskSourceStore

    nw = NetdiskSearchWidget(store=NetdiskSourceStore(tmp_path))
    hits = [
        NetdiskHit(
            platform="quark",
            title=f"Perf Asset {i}",
            url=f"https://pan.quark.cn/s/p{i:06d}",
            source_name="pansearch",
            size_bytes=1024 * (i + 1),
        )
        for i in range(10_000)
    ]
    t2 = time.perf_counter()
    nw._all_hits = hits
    nw._render_table()
    assert (time.perf_counter() - t2) * 1000.0 < 500.0
    nw.close()
    nw.deleteLater()

    # Window lifecycle + 4-theme cycling leaves 0 active frame clocks
    w = StudioWindow(s)
    w.host.set_paused(True)
    clk = w.frame_clock
    w.show()
    app.processEvents()
    for pref in ("obsidian", "midnight", "alabaster", "paper"):
        w._apply_theme_pref(pref)
        app.processEvents()
    app.processEvents()
    w.shutdown()
    w.close()
    w.deleteLater()
    app.processEvents()
    gc.collect()
    diag = clk.diagnostics()
    assert clk._closed is True
    assert diag["running"] is False
    assert diag["active_subscribers"] == 0
    assert diag["timer_active"] is False


def test_p10_all_netdisk_platforms_end_to_end_offline_admit(tmp_path) -> None:
    sample_links = (
        ("baidu", "https://pan.baidu.com/s/1abcde123456?pwd=xy88"),
        ("lanzou", "https://wwm.lanzn.com/iTest123"),
        ("quark", "https://pan.quark.cn/s/abcdef123456"),
        ("uc", "https://drive.uc.cn/s/abcdef123456"),
        ("pan123", "https://www.123pan.com/s/abcd-efgh"),
        ("aliyun", "https://www.alipan.com/s/abcdefghijk"),
        ("ctfile", "https://url00.ctfile.com/f/12345-67890-abcdef"),
        ("xunlei", "https://pan.xunlei.com/s/VN123456"),
        ("cloud189", "https://cloud.189.cn/t/abcdef123456"),
        ("cloud139", "https://caiyun.139.com/m/i?abcdef123456"),
        ("pikpak", "https://mypikpak.com/s/VOabcdef1234"),
        ("gdrive", "https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQrStUvWxYz/view"),
        ("gofile", "https://gofile.io/d/abc123"),
        ("pixeldrain", "https://pixeldrain.com/u/abc123"),
        ("mediafire", "https://www.mediafire.com/file/abc123/tool.zip/file"),
    )
    assert len(ALL_NETDISK_SET) >= 15
    assert set(k for k, _ in sample_links) <= ALL_NETDISK_SET

    hits = [
        NetdiskHit(platform=plat, title=f"{plat} sample", url=url, source_name="test_src")
        for plat, url in sample_links
    ]
    ranked = rank_netdisk_hits(hits)
    assert len(ranked) == len(sample_links)
    assert set(ALL_SEARCH_PLATFORMS) <= (ALL_NETDISK_SET | {"bt"})
    src = NetdiskSource(id="perf_s", name="Test", kind="wp_json", endpoint="https://example.com/wp-json/wp/v2/posts")
    assert src.enabled is True

    # Verify input analysis recognizes all netdisk platforms cleanly offline
    for plat, url in sample_links:
        cands = candidates_from_text(url, 1)
        assert cands, f"{plat} had no candidates: {url}"
        info = analyse_input(cands)
        assert info.rows, f"{plat} not recognized: {url}"
        assert Qt.AlignCenter is not None
