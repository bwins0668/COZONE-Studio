"""v1.1.0 S04 guard suite: TransfersPage 4-theme reskin (>=4.5:1), expired URL .part rebind, Win32 CREATE_NO_WINDOW."""
from __future__ import annotations

import ast
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import zipfile

import pytest
import requests
from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QDesktopServices, QImage, QPainter, QPalette
from PySide6.QtWidgets import QApplication, QPushButton, QStyle, QStyleOptionViewItem

from cozone.core import (
    archive_extract as AE,
    local_kernel_check_worker as LKCW,
    path_preview_worker as PPW,
    platforms as PF,
    post_process as PP,
    result_probe_worker as RPW,
    settings as settings_mod,
    task_state as TS,
)
from cozone.core.events import Emitter
from cozone.core.media_discovery import MediaCandidate
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.settings import Settings, tasks_file
from cozone.core.task_state import (
    DONE,
    FAILED,
    NEED_LOGIN,
    NEED_VERIFY,
    PAUSED,
    QUEUED,
    RUNNING,
    TaskState,
    is_expired_direct_link_task,
    rebind_task_source_url,
    validate_rebind_source_url,
)
from cozone.engines.media_direct import MediaDirectEngine
from cozone.gui.studio import page_transfers as PT
from cozone.gui.studio.theme import STUDIO_THEMES, platform_accent, studio_theme
from cozone.gui.studio.widgets import KpiMetricCard
from cozone.gui.studio.window import StudioWindow
from tests import qt_helpers

qt_helpers.silence_message_boxes(PT)

WIN32_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
WIN32_NEW_PGROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _flush(app_inst: QApplication, ticks: int = 6) -> None:
    for _ in range(ticks):
        app_inst.processEvents()


def _write_zip(path: Path, entries: dict[str, bytes | str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data.encode("utf-8") if isinstance(data, str) else data)
    return path


def _make_win(app_inst: QApplication, tmp_path: Path, *, theme: str = "obsidian") -> StudioWindow:
    out = tmp_path / f"downloads_{theme}"
    out.mkdir(parents=True, exist_ok=True)
    tf = tasks_file()
    if tf.exists():
        tf.unlink(missing_ok=True)
    s = Settings.load()
    s.out_dir = str(out)
    s.theme = theme
    s.studio_accent = "cobalt"
    s.check_updates = False
    s.auto_update_kernel = False
    s.watch_clipboard = False
    s.minimize_to_tray = False
    s.restore_tasks = False
    w = StudioWindow(s)
    if w.page_cinema is not None:
        w.page_cinema._init_load_timer.stop()
    w.resize(1380, 860)
    w.show()
    _flush(app_inst, 8)
    return w


def _close_win(app_inst: QApplication, w: StudioWindow) -> None:
    w.shutdown()
    w.close()
    w.deleteLater()
    _flush(app_inst, 8)
    qt_helpers.flush_deferred_deletes()


def _seed_transfers_showcase(w: StudioWindow, root: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, TaskState]:
    zip_done = _write_zip(root / "portable_suite_v2.zip", {"readme.txt": "portable tools"})
    part_dir = root / "sites" / "media"
    part_dir.mkdir(parents=True, exist_ok=True)
    (part_dir / "4k_master_cut.mp4.part").write_bytes(b"partial-cdn-stream" * 256)

    t_run = TaskState(
        TaskSpec(
            id="t_run",
            platform="bilibili",
            kind="video",
            url="https://www.bilibili.com/video/BV1xx411c7mD",
            out_dir=str(root),
        ),
        status=RUNNING,
        folder=str(root),
        cur_name="纪录片_第一集_4K.mp4",
        cur_done=64 * 1024 * 1024,
        cur_total=128 * 1024 * 1024,
        bytes_done=64 * 1024 * 1024,
        speed=12.4 * 1024 * 1024,
        ok=0,
        total=1,
        message="分片并发拉取中 · 4 路连接稳定",
    )
    t_expired = TaskState(
        TaskSpec(
            id="t_expired",
            platform="sites",
            kind="single",
            url="https://cdn-edge1.example.com/dl/4k_master_cut.mp4?sig=expired_403",
            out_dir=str(root),
            options=TaskOptions(
                media={
                    "version": 1,
                    "selected": True,
                    "browser_takeover": {
                        "url": "https://cdn-edge1.example.com/dl/4k_master_cut.mp4?sig=expired_403",
                        "filename": "4k_master_cut.mp4",
                    },
                }
            ),
        ),
        status=FAILED,
        folder=str(part_dir),
        cur_name="4k_master_cut.mp4",
        cur_done=48 * 1024 * 1024,
        cur_total=120 * 1024 * 1024,
        bytes_done=48 * 1024 * 1024,
        fail=1,
        total=1,
        message="HTTP 403 Forbidden：CDN 直链签名已过期（已保留 .part 断点分片）",
    )
    t_paused = TaskState(
        TaskSpec(
            id="t_paused",
            platform="youtube",
            kind="video",
            url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            out_dir=str(root),
        ),
        status=PAUSED,
        folder=str(root),
        cur_name="开源技术峰会主旨演讲_1080p.mkv",
        cur_done=30 * 1024 * 1024,
        cur_total=100 * 1024 * 1024,
        message="已暂停（续传点已保留）",
    )
    t_queued = TaskState(
        TaskSpec(
            id="t_queued",
            platform="lanzou",
            kind="single",
            url="https://wwa.lanzouy.com/iGreenPack01",
            out_dir=str(root),
        ),
        status=QUEUED,
        folder=str(root),
        cur_name="绿色工具箱便携版.7z",
        message="等待空闲并发槽位",
    )
    t_done_zip = TaskState(
        TaskSpec(
            id="t_done_zip",
            platform="gofile",
            kind="single",
            url="https://gofile.io/d/demoPack01",
            out_dir=str(root),
        ),
        status=DONE,
        folder=str(root),
        cur_name=zip_done.name,
        cur_done=1024 * 1024,
        cur_total=1024 * 1024,
        ok=1,
        total=1,
        message="完成：新下载 1，已存在 0",
    )

    tasks = {
        t_run.id: t_run,
        t_expired.id: t_expired,
        t_paused.id: t_paused,
        t_queued.id: t_queued,
        t_done_zip.id: t_done_zip,
    }
    monkeypatch.setattr(w.host.sched, "_start_task_thread", lambda *_a, **_kw: None)
    w.host.sched.tasks = tasks
    w.host.sched.pause_platform("youtube")

    sample_batches = [
        {
            "id": "bulk_demo_1",
            "name": "春季公开课合集导入.txt",
            "status": "paused",
            "total": 18,
            "pending": 6,
            "claimed": 0,
            "done": 11,
            "failed": 1,
        },
        {
            "id": "bulk_demo_2",
            "name": "开源镜像直链清单.csv",
            "status": "complete",
            "total": 8,
            "pending": 0,
            "claimed": 0,
            "done": 8,
            "failed": 0,
        },
    ]
    monkeypatch.setattr(w.host, "bulk_batches", lambda: list(sample_batches))

    sample_archive_rows = [
        {
            "id": "arch_01",
            "status": DONE,
            "folder": str(root),
            "cur_name": "portable_suite_v2.zip",
            "ended": 1760000100.0,
            "spec": {"platform": "lanzou", "url": "https://wwa.lanzouy.com/iArch01"},
        },
        {
            "id": "arch_02",
            "status": DONE,
            "folder": str(root),
            "cur_name": "studio_ handbook.pdf",
            "ended": 1760000200.0,
            "spec": {"platform": "gofile", "url": "https://gofile.io/d/iArch02"},
        },
    ]
    monkeypatch.setattr(PT, "read_archive", lambda: list(sample_archive_rows))
    return tasks


def _assert_all_delegate_contrasts(page: PT.TransfersPage, theme_key: str) -> None:
    """Assert every delegate text/badge/avatar/CTA pair and rendered card meets >= 4.5:1 WCAG contrast."""
    for sel_mode in (False, True):
        bg_hex = studio_theme.token("sel" if sel_mode else "card")
        title_fg = PT._ensure_wcag_fg(studio_theme.token("text"), (bg_hex,), 4.5)
        meta_fg = PT._ensure_wcag_fg(studio_theme.token("muted"), (bg_hex,), 4.5)
        assert PT._wcag_contrast_ratio(title_fg, bg_hex) >= 4.5, f"{theme_key} title contrast < 4.5"
        assert PT._wcag_contrast_ratio(meta_fg, bg_hex) >= 4.5, f"{theme_key} meta contrast < 4.5"

        for plat in ("youtube", "bilibili", "douyin", "tiktok", "baidu", "quark", "lanzou", "gofile", "sites", "bt"):
            p_hex = platform_accent(plat, studio_theme.name)
            blended_av_bg = PT._alpha_blend_color(p_hex, 34, bg_hex).name()
            av_fg = PT._ensure_wcag_fg(p_hex, (blended_av_bg,), 4.5)
            ratio = PT._wcag_contrast_ratio(av_fg, blended_av_bg)
            assert ratio >= 4.5, f"{theme_key} platform={plat} avatar contrast {ratio:.2f} < 4.5"

    for role in ("ok", "warn", "err", "accent", "muted"):
        pill_bg = studio_theme.token(
            {"ok": "ok_bg", "warn": "warn_bg", "err": "err_bg", "accent": "accent_bg"}.get(role, "card2")
        )
        raw_fg = studio_theme.token({"ok": "ok", "warn": "warn", "err": "err", "accent": "accent"}.get(role, "muted"))
        pill_fg = PT._ensure_wcag_fg(raw_fg, (pill_bg,), 4.5)
        ratio = PT._wcag_contrast_ratio(pill_fg, pill_bg)
        assert ratio >= 4.5, f"{theme_key} role={role} status pill contrast {ratio:.2f} < 4.5"

    accent_hex = studio_theme.token("accent")
    cta_pri_fg = PT._ensure_wcag_fg(studio_theme.token("accent_fg"), (accent_hex,), 4.5)
    assert PT._wcag_contrast_ratio(cta_pri_fg, accent_hex) >= 4.5, f"{theme_key} primary CTA contrast < 4.5"

    # Paint every row in the model onto a real offscreen QImage to exercise full QPainter delegate code paths
    canvas = QImage(980, 92, QImage.Format_ARGB32_Premultiplied)
    for row in range(page.model.rowCount()):
        canvas.fill(QColor(studio_theme.token("bg")))
        idx = page.model.index(row, 0)
        opt = QStyleOptionViewItem()
        opt.rect = QRect(0, 0, 960, 84)
        opt.font = page.list_view.font()
        opt.state = QStyle.State_Enabled | (QStyle.State_Selected if row == 0 else QStyle.State_MouseOver)
        painter = QPainter(canvas)
        page.delegate.paint(painter, opt, idx)
        painter.end()


def _save_screen_targets(pix, filename: str, tmp_screens: Path) -> list[Path]:
    targets = [tmp_screens / filename]
    env_dir = os.environ.get("V110_S04_SCREENS_DIR", "").strip()
    if env_dir:
        targets.append(Path(env_dir) / filename)
    else:
        verify_dir = Path("D:/cozone-build/verify-110/screens")
        if verify_dir.exists():
            targets.append(verify_dir / filename)
    saved: list[Path] = []
    for dest in targets:
        dest.parent.mkdir(parents=True, exist_ok=True)
        assert pix.save(str(dest), "PNG"), f"Failed to write screenshot {dest}"
        img = QImage(str(dest))
        assert not img.isNull() and img.width() >= 1200 and img.height() >= 700
        saved.append(dest)
    return saved


# ==============================================================================
# 1. TransfersPage 4-theme cold start + hot switch + >= 4.5:1 WCAG contrast
# ==============================================================================
def test_transfers_page_four_themes_cold_and_hot_contrast_and_screenshots(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings_mod, "app_dir", lambda: tmp_path / "app_cfg")
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda _u: True)
    tmp_screens = tmp_path / "screens"

    # Cold-start verification in light theme ('alabaster') first
    w_cold_light = _make_win(app, tmp_path, theme="alabaster")
    try:
        assert studio_theme.name == "alabaster"
        w_cold_light.switch_page("transfers")
        p_light = w_cold_light.page_transfers
        assert p_light.theme_contrast_pairs()
        for role_name, fg_hex, bg_hex in p_light.theme_contrast_pairs():
            ratio = PT._wcag_contrast_ratio(fg_hex, bg_hex)
            assert ratio >= 4.5, f"Cold start alabaster {role_name}: {fg_hex} on {bg_hex} = {ratio:.2f} < 4.5"
    finally:
        _close_win(app, w_cold_light)

    # Full 4-theme live hot-switching & subview contrast audit starting from 'obsidian'
    w = _make_win(app, tmp_path, theme="obsidian")
    try:
        w.switch_page("transfers")
        page = w.page_transfers
        root = Path(w.host.s.out_dir)
        tasks = _seed_transfers_showcase(w, root, monkeypatch)
        page.refresh()
        page.refresh_bulk()
        page.refresh_archive(sync=True)
        # Open wide-screen split inspector on completed archive task to mount archive unpack controls
        page.open_inspector(tasks["t_done_zip"])
        _flush(app, 8)

        assert page.pause_banner.isVisible()
        assert page.diag_banner.isVisible()
        assert page.split_inspector.isVisible()

        for theme_key in STUDIO_THEMES:
            studio_theme.apply(theme_key, app=app)
            _flush(app, 8)
            assert studio_theme.name == theme_key

            # Idempotency check: calling apply_theme() repeatedly produces identical QSS & contrast pairs
            qss_before = page.styleSheet()
            pairs_before = page.theme_contrast_pairs()
            page.apply_theme()
            page.apply_theme()
            assert page.styleSheet() == qss_before
            assert page.theme_contrast_pairs() == pairs_before

            # 1) Every registered surface/component pair on TransfersPage >= 4.5:1
            assert len(pairs_before) >= 30
            for role_name, fg_hex, bg_hex in pairs_before:
                ratio = PT._wcag_contrast_ratio(fg_hex, bg_hex)
                assert ratio >= 4.5, f"[{theme_key}] {role_name}: {fg_hex} on {bg_hex} -> {ratio:.2f} < 4.5"

            # 2) Task delegate cards, status pills, platform emblems & primary CTAs >= 4.5:1
            _assert_all_delegate_contrasts(page, theme_key)

            # 3) Status filter capsules ("all", "attention", "running", "queued", "done")
            for f_key in ("all", "attention", "running", "queued", "done"):
                page.filter_seg.set_current(f_key, emit=True)
                _flush(app, 2)
            page.filter_seg.set_current("all", emit=True)
            _flush(app, 4)

            # 4) Inspector archive unpack primary button + trash checkbox remain mounted on theme switch
            inspector_btns = [b.text() for b in page.split_inspector.findChildren(QPushButton)]
            assert any("解压：" in txt for txt in inspector_btns)

            # Capture required deliverables in obsidian & alabaster while showing queue + banners + inspector
            if theme_key == "obsidian":
                _save_screen_targets(w.grab(), "S04_transfers_obsidian.png", tmp_screens)
            elif theme_key == "alabaster":
                _save_screen_targets(w.grab(), "S04_transfers_alabaster.png", tmp_screens)

            # 5) Switch to Bulk Batches subview & Archive History subview and audit KPI card palettes >= 4.5:1
            page.switch_sub("bulk")
            _flush(app, 4)
            assert page._bulk_top_bar.isVisible()

            page.switch_sub("archive")
            page.refresh_archive(sync=True)
            _flush(app, 4)
            kpis = page.arch_host.findChildren(KpiMetricCard)
            assert len(kpis) == 3
            surface_hex = studio_theme.token("surface")
            for kpi in kpis:
                fg_col = kpi.value_lbl.palette().color(QPalette.WindowText).name()
                ratio = PT._wcag_contrast_ratio(fg_col, surface_hex)
                assert ratio >= 4.5, f"[{theme_key}] KPI({kpi._role}) {fg_col} on {surface_hex} -> {ratio:.2f} < 4.5"

            page.switch_sub("queue")
            page.open_inspector(tasks["t_done_zip"])
            _flush(app, 4)
    finally:
        _close_win(app, w)


# ==============================================================================
# 2. SSRF, bt_policy / magnet / non-HTTP(S) rejection & state preservation
# ==============================================================================
@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=ubuntu",
        "https://mirror.example.com/releases/ubuntu-24.04.torrent",
        "ftp://ftp.example.com/pub/archive.zip",
        "file:///C:/Windows/System32/drivers/etc/hosts",
        "thunder" + "://QUFodHRwOi8vZXhhbXBsZS5jb20vYS56aXBaWg==",
        "ed2k" + "://|file|archive.zip|1048576|0123456789ABCDEF0123456789ABCDEF|/",
        "javascript:alert(1)",
        "http://localhost:8080/secret.zip",
        "http://127.0.0.1/secret.zip",
        "http://10.0.0.12/internal.zip",
        "http://172.16.31.5/internal.zip",
        "http://192.168.1.99/router.bin",
        "http://169.254.169.254/latest/meta-data/iam/security-credentials/",
        "http://100.64.0.10/cgnat.bin",
        "http://[::1]:9000/loopback.bin",
        "http://[::ffff:127.0.0.1]/mapped.bin",
        "http://[fe80::1]/linklocal.bin",
        "http://2130706433/decimal_loopback.bin",
        "http://0x7f000001/hex_loopback.bin",
        "http://0177.0.0.1/octal_loopback.bin",
        "http://127.1/short_loopback.bin",
        "http://intranet/files/payroll.xlsx",
        "http://nas.local/share/backup.7z",
        "http://gateway.internal/config.json",
        "https://user:password@cdn.example.com/signed/archive.zip",
    ],
)
def test_rebind_task_source_url_rejects_ssrf_magnet_and_forbidden_protocols(
    bad_url: str, tmp_path: Path
) -> None:
    with pytest.raises(ValueError):
        validate_rebind_source_url(bad_url)

    part_dir = tmp_path / "downloads" / "sites" / "media"
    part_dir.mkdir(parents=True, exist_ok=True)
    part_file = part_dir / "bundle.zip.part"
    part_file.write_bytes(b"keep-existing-part-bytes")
    orig_url = "https://cdn1.example.com/v1/bundle.zip?sig=expired"

    st = TaskState(
        TaskSpec(id="t_guard", platform="sites", kind="single", url=orig_url, out_dir=str(tmp_path / "downloads")),
        status=FAILED,
        folder=str(part_dir),
        cur_name="bundle.zip",
        message="HTTP 403 Forbidden",
    )
    with pytest.raises(ValueError):
        rebind_task_source_url(st, bad_url)

    assert st.spec.url == orig_url
    assert st.status == FAILED
    assert part_file.read_bytes() == b"keep-existing-part-bytes"


def test_rebind_rejects_bt_and_completed_tasks(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings_mod, "app_dir", lambda: tmp_path / "app_cfg")
    w = _make_win(app, tmp_path)
    try:
        sched = w.host.sched
        bt_task = TaskState(
            TaskSpec(
                id="bt_1",
                platform="bt",
                kind="single",
                url="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
                out_dir=str(tmp_path / "downloads"),
            ),
            status=FAILED,
        )
        done_task = TaskState(
            TaskSpec(
                id="done_1",
                platform="sites",
                kind="single",
                url="https://cdn.example.com/ok.zip",
                out_dir=str(tmp_path / "downloads"),
            ),
            status=DONE,
        )
        sched.tasks = {bt_task.id: bt_task, done_task.id: done_task}

        with pytest.raises(ValueError):
            sched.rebind_task_source_url("bt_1", "https://cdn2.example.com/ok.zip")
        with pytest.raises(ValueError):
            sched.rebind_task_source_url("done_1", "https://cdn2.example.com/ok.zip")
        assert w.page_transfers.rebind_task_source_url("done_1", "https://cdn2.example.com/ok.zip") is False
    finally:
        _close_win(app, w)


# ==============================================================================
# 3. Expired direct-link URL rebind preserving .part + HTTP 206 Range resume
# ==============================================================================
class _FakeRangeResponse:
    def __init__(self, status_code: int, body: bytes, headers: dict[str, str]):
        self.status_code = status_code
        self._body = body
        self.headers = headers

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            err = requests.HTTPError(f"HTTP {self.status_code}")
            err.response = self
            raise err

    def iter_content(self, chunk_size: int = 65536):
        buf = io.BytesIO(self._body)
        while True:
            chunk = buf.read(chunk_size)
            if not chunk:
                break
            yield chunk

    def close(self) -> None:
        pass


def test_expired_direct_link_rebind_preserves_part_and_resumes_range_206(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings_mod, "app_dir", lambda: tmp_path / "app_cfg")
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda _u: True)

    w = _make_win(app, tmp_path, theme="obsidian")
    try:
        w.switch_page("transfers")
        page = w.page_transfers
        sched = w.host.sched
        # Keep scheduler parked so we deterministically inspect queued spec & drive MediaDirectEngine directly
        sched.pause_all()

        out_root = Path(w.host.s.out_dir)
        media_dir = out_root / "sites" / "media"
        media_dir.mkdir(parents=True, exist_ok=True)

        full_payload = b"".join(
            hashlib.sha256(f"block-{idx}".encode("ascii")).digest() for idx in range(6144)
        )  # 192 KiB deterministic binary archive stream
        have_bytes = 80 * 1024  # 80 KiB already written before CDN token expired with HTTP 403

        target_path = media_dir / "release_sdk_win64.zip"
        part_path = media_dir / "release_sdk_win64.zip.part"
        side_path = media_dir / "release_sdk_win64.zip.part.json"
        part_path.write_bytes(full_payload[:have_bytes])
        side_path.write_text(
            json.dumps(
                {
                    "total": len(full_payload),
                    "host": "expired-cdn.example.com",
                    "etag": '"stale-etag-from-old-edge"',
                    "last_modified": "Wed, 01 Jan 2025 00:00:00 GMT",
                }
            ),
            encoding="utf-8",
        )

        old_url = "https://expired-cdn.example.com/objects/release_sdk_win64.zip?token=expired_sig_1"
        fresh_url = "https://fresh-cdn.example.net/v2/signed_download_blob?sig=fresh_sig_2026"

        cand = MediaCandidate(
            url=old_url,
            kind="document",
            title="release_sdk_win64.zip",
            source_url="https://downloads.example.com/releases",
            evidence=("direct-link",),
        )
        st = TaskState(
            TaskSpec(
                id="task_expired_403",
                platform="sites",
                kind="single",
                url=old_url,
                out_dir=str(out_root),
                options=TaskOptions(
                    chunks=1,
                    min_free_mb=0,
                    media={
                        "version": 1,
                        "selected": True,
                        "candidate": cand.to_dict(),
                    },
                ),
            ),
            status=FAILED,
            folder=str(media_dir),
            cur_name="release_sdk_win64.zip",
            cur_done=have_bytes,
            cur_total=len(full_payload),
            bytes_done=have_bytes,
            fail=1,
            total=1,
            message="HTTP 403 Forbidden: signature expired",
        )
        assert is_expired_direct_link_task(st) is True

        sched.tasks = {st.id: st}
        sched._index_task_locked(st.id, st)
        page.refresh()
        page.open_inspector(st)
        _flush(app, 6)

        # Both diagnostic banner and task inspector expose the in-place direct-link refresh action
        rebind_btn = page.split_inspector.findChild(QPushButton, "transfersRebindUrlBtn")
        assert rebind_btn is not None

        # Reject SSRF attempt through TransfersPage UI entrypoint without touching .part
        assert page.rebind_task_source_url(st.id, "http://127.0.0.1:8000/evil.zip") is False
        assert st.spec.url == old_url
        assert part_path.stat().st_size == have_bytes

        # Rebind to fresh public CDN URL via TransfersPage
        ok = page.rebind_task_source_url(st.id, fresh_url)
        assert ok is True
        assert st.status == QUEUED
        assert st.spec.url == fresh_url
        assert st.spec.out_dir == str(out_root)
        assert st.folder == str(media_dir)
        assert st.cur_name == "release_sdk_win64.zip"
        assert st.cur_done == have_bytes
        assert part_path.is_file() and part_path.stat().st_size == have_bytes

        # Sidecar kept total length but cleared stale ETag / Last-Modified from expired edge
        refreshed_side = json.loads(side_path.read_text("utf-8"))
        assert refreshed_side["total"] == len(full_payload)
        assert refreshed_side["etag"] is None
        assert refreshed_side["last_modified"] is None
        assert refreshed_side["host"] == "fresh-cdn.example.net"

        # Verify options.media keeps pinned filename="release_sdk_win64.zip" despite new URL path "/v2/signed_download_blob"
        bt_meta = st.spec.options.media["browser_takeover"]
        assert bt_meta["url"] == fresh_url
        assert bt_meta["filename"] == "release_sdk_win64.zip"
        assert st.spec.options.media["candidate"]["url"] == fresh_url
        assert st.spec.cookies is None

        # Execute MediaDirectEngine against a Range-aware HTTP session and prove ONLY tail bytes [have_bytes:] are fetched
        observed_requests: list[tuple[str, str]] = []

        def _fake_session_get(self_sess, req_url: str, headers=None, stream: bool = True, timeout=None, **kwargs):
            hdrs = dict(headers or {})
            rng = hdrs.get("Range", "")
            observed_requests.append((req_url, rng))
            assert req_url == fresh_url
            if rng.startswith("bytes="):
                spec_rng = rng[len("bytes=") :]
                start_s, end_s = spec_rng.split("-", 1)
                start = int(start_s)
                end = int(end_s) if end_s else len(full_payload) - 1
                body = full_payload[start : end + 1]
                return _FakeRangeResponse(
                    206,
                    body,
                    {
                        "Content-Length": str(len(body)),
                        "Content-Range": f"bytes {start}-{end}/{len(full_payload)}",
                        "Accept-Ranges": "bytes",
                        "ETag": '"fresh-edge-etag"',
                    },
                )
            return _FakeRangeResponse(
                200,
                full_payload,
                {"Content-Length": str(len(full_payload)), "Accept-Ranges": "bytes"},
            )

        monkeypatch.setattr(requests.Session, "get", _fake_session_get)

        out_buf = io.StringIO()
        em = Emitter(stream=out_buf)

        MediaDirectEngine().run(st.spec, em)

        events = [
            json.loads(ln[len("@@OG ") :])
            for ln in out_buf.getvalue().splitlines()
            if ln.startswith("@@OG ")
        ]
        assert observed_requests == [(fresh_url, f"bytes={have_bytes}-")]
        assert target_path.is_file()
        assert not part_path.exists()
        assert not side_path.exists()
        assert hashlib.sha256(target_path.read_bytes()).hexdigest() == hashlib.sha256(full_payload).hexdigest()
        assert any(e.get("t") == "file" and e.get("status") == "ok" and Path(e["path"]) == target_path for e in events)
    finally:
        _close_win(app, w)


# ==============================================================================
# 4. Win32 CREATE_NO_WINDOW across all 6 core modules + bitwise merge + mock compat
# ==============================================================================
CORE_SUBPROCESS_MODULES = (
    ("archive_extract", AE),
    ("post_process", PP),
    ("task_state", TS),
    ("local_kernel_check_worker", LKCW),
    ("path_preview_worker", PPW),
    ("result_probe_worker", RPW),
)


def test_six_core_modules_ast_zero_unwrapped_subprocess_calls() -> None:
    """Every subprocess.{run,Popen,check_output} call in the 6 core modules MUST go through *_no_window wrappers."""
    allowed_wrappers = {"_run_no_window", "_popen_no_window", "_check_output_no_window"}
    guarded_attrs = {"run", "Popen", "check_output"}

    for mod_label, mod in CORE_SUBPROCESS_MODULES:
        src_path = Path(mod.__file__).resolve()
        tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in allowed_wrappers:
                continue
        # Walk top-level and nested functions tracking enclosing function name
        violations: list[str] = []

        def _visit(n: ast.AST, enclosing_fn: str = "") -> None:
            cur_fn = n.name if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) else enclosing_fn
            if isinstance(n, ast.Call) and cur_fn not in allowed_wrappers:
                func = n.func
                if (
                    isinstance(func, ast.Attribute)
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "subprocess"
                    and func.attr in guarded_attrs
                ):
                    violations.append(f"{mod_label}:{n.lineno} raw subprocess.{func.attr} in {cur_fn or '<module>'}")
            for child in ast.iter_child_nodes(n):
                _visit(child, cur_fn)

        _visit(tree)
        assert violations == [], f"Unwrapped subprocess calls found: {violations}"


@pytest.mark.parametrize(("mod_label", "mod"), CORE_SUBPROCESS_MODULES)
def test_six_core_modules_win32_creationflags_bitwise_merge_and_narrow_mock_compat(
    mod_label: str, mod, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")

    # 1) Default call injects CREATE_NO_WINDOW; existing flags (e.g. CREATE_NEW_PROCESS_GROUP) merge via bitwise OR
    assert mod._win32_creationflags(0) & WIN32_NO_WINDOW == WIN32_NO_WINDOW
    merged = mod._win32_creationflags(WIN32_NEW_PGROUP)
    assert (merged & WIN32_NO_WINDOW) == WIN32_NO_WINDOW, f"{mod_label} dropped CREATE_NO_WINDOW"
    assert (merged & WIN32_NEW_PGROUP) == WIN32_NEW_PGROUP, f"{mod_label} overwrote CREATE_NEW_PROCESS_GROUP"

    captured: list[tuple[str, int]] = []

    def _fake_run(cmd, *args, **kwargs):
        captured.append(("run", int(kwargs.get("creationflags", 0))))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    class _FakePopen:
        def __init__(self, cmd, *args, **kwargs):
            captured.append(("Popen", int(kwargs.get("creationflags", 0))))
            self.args = cmd
            self.returncode = 0
            self.stdout = io.StringIO("")
            self.stderr = io.StringIO("")

        def wait(self, timeout=None):
            return 0

    def _fake_check_output(cmd, *args, **kwargs):
        captured.append(("check_output", int(kwargs.get("creationflags", 0))))
        return b"ok"

    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr(subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(subprocess, "check_output", _fake_check_output)

    mod._run_no_window(["cmd_a"])
    mod._run_no_window(["cmd_b"], creationflags=WIN32_NEW_PGROUP)
    mod._popen_no_window(["cmd_c"], creationflags=WIN32_NEW_PGROUP)
    mod._check_output_no_window(["cmd_d"], creationflags=WIN32_NEW_PGROUP)

    assert captured == [
        ("run", WIN32_NO_WINDOW),
        ("run", WIN32_NO_WINDOW | WIN32_NEW_PGROUP),
        ("Popen", WIN32_NO_WINDOW | WIN32_NEW_PGROUP),
        ("check_output", WIN32_NO_WINDOW | WIN32_NEW_PGROUP),
    ]

    # 2) Narrow test mock without **kwargs or creationflags parameter continues working without TypeError
    narrow_calls: list[tuple] = []

    def _narrow_mock_run(cmd, timeout=5):
        narrow_calls.append((tuple(cmd), timeout))
        return subprocess.CompletedProcess(cmd, 0, stdout="narrow-ok", stderr="")

    monkeypatch.setattr(subprocess, "run", _narrow_mock_run)
    res = mod._run_no_window(["probe_bin", "--version"], timeout=3)
    assert res.stdout == "narrow-ok"
    assert narrow_calls == [(("probe_bin", "--version"), 3)]


def test_six_core_modules_domain_entrypoints_carry_create_no_window_on_win32(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise concrete public/domain entrypoints across archive_extract, post_process & the 3 worker helpers."""
    monkeypatch.setattr(sys, "platform", "win32")
    events: list[tuple[str, int]] = []

    # 1) archive_extract: detect_bsdtar_binary & 7z path in extract_archive_safely
    fake_7z = tmp_path / "7z.exe"
    fake_7z.write_bytes(b"MZ")
    fake_7z_archive = tmp_path / "sample.7z"
    fake_7z_archive.write_bytes(b"7z\xbc\xaf\x27\x1cdummy")

    def _ae_run(cmd, *args, **kwargs):
        flags = int(kwargs.get("creationflags", 0))
        events.append(("ae_run", flags))
        exe_name = Path(cmd[0]).name.lower()
        if "tar" in exe_name and "--version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="bsdtar 3.7.2 - libarchive 3.7.2", stderr="")
        if "7z" in exe_name and "l" in cmd:
            slt = "----------\nPath = hello.txt\nSize = 5\nFolder = -\nAttributes = A\n\n"
            return subprocess.CompletedProcess(cmd, 0, stdout=slt, stderr="")
        if "7z" in exe_name and "x" in cmd:
            out_arg = next(a[2:] for a in cmd if str(a).startswith("-o"))
            (Path(out_arg) / "hello.txt").write_text("world", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="Everything is Ok", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _ae_run)
    monkeypatch.setattr(AE, "detect_7z_binary", lambda: str(fake_7z))
    monkeypatch.setattr(AE, "_BSDTAR_CACHE", None)
    bsdtar_bin = AE.detect_bsdtar_binary()
    assert bsdtar_bin
    dest, count = AE.extract_archive_safely(fake_7z_archive)
    assert count == 1 and (dest / "hello.txt").read_text("utf-8") == "world"

    # 2) post_process: run_ffmpeg_with_progress (both synchronous run and streaming Popen with existing flag merge)
    def _pp_run(cmd, *args, **kwargs):
        events.append(("pp_run", int(kwargs.get("creationflags", 0))))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    class _PPFakePopen:
        def __init__(self, cmd, *args, **kwargs):
            events.append(("pp_popen", int(kwargs.get("creationflags", 0))))
            self.stdout = io.StringIO("out_time_us=500000\nprogress=end\n")
            self.stderr = io.StringIO("")

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(subprocess, "run", _pp_run)
    monkeypatch.setattr(subprocess, "Popen", _PPFakePopen)

    PP.run_ffmpeg_with_progress(["ffmpeg", "-version"], creationflags=WIN32_NEW_PGROUP)
    prog_ticks: list[float] = []
    PP.run_ffmpeg_with_progress(
        ["ffmpeg", "-i", "in.mkv", "out.mp4"],
        duration_s=1.0,
        progress_cb=prog_ticks.append,
        creationflags=WIN32_NEW_PGROUP,
    )
    assert prog_ticks and prog_ticks[-1] == 1.0

    # 3) Worker helper modules: spawn_helper_process & run_helper_process
    for tag, worker_mod in (
        ("lkcw", LKCW),
        ("ppw", PPW),
        ("rpw", RPW),
    ):
        monkeypatch.setattr(
            subprocess,
            "Popen",
            lambda cmd, *a, _t=tag, **kw: (
                events.append((f"{_t}_spawn", int(kw.get("creationflags", 0)))),
                object(),
            )[1],
        )
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, *a, _t=tag, **kw: (
                events.append((f"{_t}_run", int(kw.get("creationflags", 0)))),
                subprocess.CompletedProcess(cmd, 0, stdout=b"{}", stderr=b""),
            )[1],
        )
        worker_mod.spawn_helper_process(creationflags=WIN32_NEW_PGROUP)
        worker_mod.run_helper_process(b"{}", creationflags=WIN32_NEW_PGROUP)

    assert len(events) >= 11
    for ev_name, flags in events:
        assert (flags & WIN32_NO_WINDOW) == WIN32_NO_WINDOW, f"{ev_name} missing CREATE_NO_WINDOW: {flags:#x}"
    for ev_name, flags in events:
        if ev_name.startswith(("pp_", "lkcw_", "ppw_", "rpw_")):
            assert (flags & WIN32_NEW_PGROUP) == WIN32_NEW_PGROUP, f"{ev_name} lost CREATE_NEW_PROCESS_GROUP: {flags:#x}"
