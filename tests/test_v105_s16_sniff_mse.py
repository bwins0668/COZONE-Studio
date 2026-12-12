"""v1.0.5 S16 TDD suite: Sniff/WebScrape/SharePicker 4-theme + WCAG + responsive + MSE remux atomic validation + probe hardening."""
from __future__ import annotations

import errno
import logging
import os
from pathlib import Path
import subprocess
import threading
import time

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication
import pytest

from cozone.core import media_sniff_probe as MP
from cozone.core import mse_remux as MR
from cozone.core.media_discovery import MediaCandidate, make_candidate
from cozone.core.mse_recorder import TrackResult
from cozone.core.netdisk_preview import SharePreview
from cozone.core.netdisk_search_models import VALIDITY_EXPIRED, VALIDITY_VALID
from cozone.core.settings import Settings
from cozone.core.web_share_scraper import ScrapedWebShare, WebScrapeResult
from cozone.engines.netdisk import NetdiskFile
from cozone.gui.studio.engine_host import StudioHost
from cozone.gui.studio.page_sniff import SniffPage, SniffStudioPage
from cozone.gui.studio.share_picker_dialog import ShareFilePickerDialog, SharePickerDialog
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from cozone.gui.studio.web_scrape_dialog import WebScrapeDialog, WebScrapePickerDialog
from tests.site_server import SiteServer, ffmpeg_exe, local_only, rewrite_transport

CNW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
HOST = "probe.example.test"


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush(rounds: int = 8) -> None:
    app = _app()
    for _ in range(rounds):
        app.processEvents()


def _wcag_contrast(fg_hex: str, bg_hex: str) -> float:
    def _lum(h: str) -> float:
        c = QColor(h)
        rgb = (c.redF(), c.greenF(), c.blueF())
        lin = tuple(v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in rgb)
        return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]

    l1, l2 = _lum(fg_hex), _lum(bg_hex)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def _gen_fmp4(folder: Path, ff: str, *, video: bool = True, audio: bool = True, offset: str = "0") -> bytes:
    inputs: list[str] = []
    if video:
        inputs += ["-f", "lavfi", "-i", "testsrc=size=160x90:rate=10"]
    if audio:
        inputs += ["-f", "lavfi", "-i", "sine=frequency=440"]
    codecs: list[str] = []
    if video:
        codecs += [
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-g", "10", "-keyint_min", "10", "-sc_threshold", "0",
        ]
    if audio:
        codecs += ["-c:a", "aac", "-b:a", "48k"]
    args = [
        *inputs, "-t", "2", *codecs, "-output_ts_offset", offset,
        "-f", "hls", "-hls_time", "1", "-hls_playlist_type", "vod", "-hls_segment_type", "fmp4",
        "-hls_fmp4_init_filename", "init.mp4", "-hls_segment_filename", "seg%d.m4s", "index.m3u8",
    ]
    proc = subprocess.run(
        [ff, "-hide_banner", "-loglevel", "error", "-y", *args],
        cwd=str(folder),
        capture_output=True,
        timeout=120,
        creationflags=CNW,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")[-300:]
    init = (folder / "init.mp4").read_bytes()
    segs = sorted(folder.glob("seg*.m4s"))
    return init + b"".join(s.read_bytes() for s in segs)


@pytest.fixture(scope="module")
def fmp4_tracks(tmp_path_factory):
    ff = ffmpeg_exe()
    base = tmp_path_factory.mktemp("s16-mse")
    d_mux = base / "mux"
    d_vid = base / "vid"
    d_aud = base / "aud"
    for d in (d_mux, d_vid, d_aud):
        d.mkdir()
    mux = _gen_fmp4(d_mux, ff, video=True, audio=True, offset="45")
    vid = _gen_fmp4(d_vid, ff, video=True, audio=False)
    aud = _gen_fmp4(d_aud, ff, video=False, audio=True)
    return ff, mux, vid, aud


# ---------------------------------------------------------------------------
# 1. UI 4-Theme Adaptation, WCAG >= 4.5:1, Empty Guidance, Counters & 940x620
# ---------------------------------------------------------------------------

def test_sniff_page_4_themes_wcag_filters_counters_and_responsive(tmp_path: Path, monkeypatch) -> None:
    app = _app()
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    studio_theme.bootstrap(app, "obsidian")
    s = Settings(out_dir=str(tmp_path / "dl"), auto_update_kernel=False, motion_mode="reduced")
    host = StudioHost(s)
    page = SniffStudioPage(host)
    try:
        assert callable(getattr(page, "apply_theme", None))
        assert hasattr(page, "_unbind_theme")
        # Before initialization, empty guidance is shown with actionable copy
        assert not page.empty_guidance.isHidden()

        page.resize(940, 620)
        page.show()
        page.ensure_initialized()
        _flush()
        assert page.size() == QSize(940, 620)

        assert SniffPage is SniffStudioPage
        assert WebScrapeDialog is WebScrapePickerDialog
        assert SharePickerDialog is ShareFilePickerDialog
        # Populate realistic candidates across types and resolutions
        cands = (
            MediaCandidate(url="https://cdn.example.test/v1080.mp4", kind="video", title="1080p 主片", height=1080, width=1920, size_bytes=50_000_000),
            MediaCandidate(url="https://cdn.example.test/v720.mp4", kind="video", title="720p 标清", height=720, width=1280, size_bytes=20_000_000),
            MediaCandidate(url="https://cdn.example.test/v480.mp4", kind="video", title="480p 预览", height=480, width=854, size_bytes=5_000_000),
            MediaCandidate(url="https://cdn.example.test/a1.m4a", kind="audio", title="原声配乐", size_bytes=4_000_000),
            MediaCandidate(url="https://cdn.example.test/stream.m3u8", kind="hls", title="高清流", height=1080),
        )
        page._embedded.model.set_candidates(cands)
        page._embedded._refresh_results()
        _flush()

        # Select-all, invert, clear & live selection counter
        page.select_all_visible()
        assert len(page._embedded.model.selected()) == 5
        assert "5" in page.selection_counter_lbl.text()

        page.invert_selection()
        assert len(page._embedded.model.selected()) == 0
        assert "0" in page.selection_counter_lbl.text()

        # Resolution filter (1080p+)
        page.set_resolution_filter(1080)
        assert len(page._embedded.model.visible) == 2
        page.select_all_visible()
        assert len(page._embedded.model.selected()) == 2
        assert "2" in page.selection_counter_lbl.text()

        # Reset resolution filter and test type filter
        page.set_resolution_filter(0)
        page.set_type_filter("audio")
        assert len(page._embedded.model.visible) == 1
        page.invert_selection()
        assert len(page._embedded.model.selected()) == 1
        page.set_type_filter("all")
        assert len(page._embedded.model.visible) == 5

        # Switch all 4 themes and audit WCAG >= 4.5:1
        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=app)
            _flush(4)
            assert page._applied_theme == th
            pairs = page.theme_contrast_pairs()
            assert pairs
            for name, fg, bg in pairs:
                ratio = _wcag_contrast(fg, bg)
                assert ratio >= 4.5, f"SniffStudioPage {th} {name} contrast {ratio:.2f} < 4.5 ({fg} on {bg})"
            pm = page.grab()
            assert not pm.isNull() and pm.width() >= 940 and pm.height() >= 620
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        host.shutdown()
        _flush()


def test_web_scrape_dialog_4_themes_wcag_empty_filters_and_invert() -> None:
    app = _app()
    studio_theme.bootstrap(app, "obsidian")
    res = WebScrapeResult(
        page_url="https://forum.example.test/post/1",
        page_title="测试分享汇总",
        items=(
            ScrapedWebShare(title="蓝光视频合集 1080p", url="https://pan.baidu.com/s/1aliveA", platform="baidu", access_code="ab12", validity=VALIDITY_VALID, alive=True),
            ScrapedWebShare(title="无损音频包", url="https://pan.quark.cn/s/aliveB", platform="quark", access_code="", validity=VALIDITY_VALID, alive=True),
            ScrapedWebShare(title="磁力镜像备份", url="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567", platform="bt", validity=VALIDITY_VALID, alive=True),
            ScrapedWebShare(title="已失效分享", url="https://pan.quark.cn/s/deadC", platform="quark", validity=VALIDITY_EXPIRED, alive=False),
        ),
        all_count=4,
        dead_filtered_count=1,
    )
    dlg = WebScrapePickerDialog("https://forum.example.test/post/1", scrape_fn=lambda *_a, **_k: res)
    try:
        assert callable(getattr(dlg, "apply_theme", None))
        assert hasattr(dlg, "_unbind_theme")
        assert hasattr(dlg, "filter_edit")
        dlg.resize(940, 620)
        dlg.show()
        dlg._on_loaded(dlg._worker, res, None)
        _flush()

        # Default hides dead share -> 3 visible, 3 selected
        assert dlg.table.rowCount() == 3
        assert len(dlg.selected_shares()) == 3
        assert "3" in dlg.summary_lbl.text()

        # Invert selection unchecks all 3 visible -> 0 selected
        dlg._invert_selection()
        assert len(dlg.selected_shares()) == 0
        assert "0" in dlg.summary_lbl.text()

        # Invert again selects all 3 visible
        dlg._invert_selection()
        assert len(dlg.selected_shares()) == 3

        # Type filter: bt only
        dlg.set_type_filter("bt")
        assert dlg.table.rowCount() == 1
        dlg._invert_selection()
        assert len(dlg.selected_shares()) == 2  # other 2 hidden alive items stayed checked

        # Filter to empty -> empty guidance is visible
        dlg.filter_edit.setText("不存在的关键词_xyz")
        _flush()
        assert dlg.table.rowCount() == 0
        assert not dlg.empty_state.isHidden()

        # Reset filter restores table
        dlg.reset_filters()
        _flush()
        assert dlg.table.rowCount() == 3
        assert dlg.empty_state.isHidden()

        # 4-theme WCAG check including table status foregrounds
        dlg.hide_dead_cb.setChecked(False)
        _flush()
        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=app)
            _flush(4)
            assert dlg._applied_theme == th
            for name, fg, bg in dlg.theme_contrast_pairs():
                ratio = _wcag_contrast(fg, bg)
                assert ratio >= 4.5, f"WebScrapePickerDialog {th} {name} contrast {ratio:.2f} < 4.5 ({fg} on {bg})"
            # Verify status cell foregrounds also meet >= 4.5 against both card & card2
            for row in range(dlg.table_model.rowCount()):
                col_fg = dlg.table_model.data(dlg.table_model.index(row, 3), Qt.ForegroundRole)
                if col_fg is not None:
                    for bg_tok in ("card", "card2"):
                        ratio = _wcag_contrast(QColor(col_fg).name(), studio_theme.token(bg_tok))
                        assert ratio >= 4.5, f"WebScrape row {row} {th} on {bg_tok}: {ratio:.2f}"
    finally:
        dlg.close()
        dlg.deleteLater()
        _flush()


def test_share_picker_dialog_4_themes_wcag_empty_resolution_and_invert() -> None:
    app = _app()
    studio_theme.bootstrap(app, "obsidian")
    files = (
        NetdiskFile(fid="f1", name="Movie.2160p.4K.mkv", size=4 * 1024**3, rel_dir="Movies"),
        NetdiskFile(fid="f2", name="Episode01.1080p.mp4", size=800 * 1024**2, rel_dir="Series"),
        NetdiskFile(fid="f3", name="Clip.720p.mp4", size=200 * 1024**2, rel_dir="Series"),
        NetdiskFile(fid="f4", name="Soundtrack.flac", size=40 * 1024**2, rel_dir="Audio"),
        NetdiskFile(fid="f5", name="Pack.part1.rar", size=100 * 1024**2, rel_dir="Pack"),
        NetdiskFile(fid="f6", name="Pack.part2.rar", size=100 * 1024**2, rel_dir="Pack"),
    )
    preview = SharePreview(
        platform="quark",
        title="4K 与剧集资源包",
        url="https://pan.quark.cn/s/s16test",
        files=files,
        total_bytes=sum(f.size for f in files),
    )
    dlg = ShareFilePickerDialog("https://pan.quark.cn/s/s16test", preview_fn=lambda *_a, **_k: preview)
    try:
        assert callable(getattr(dlg, "apply_theme", None))
        assert hasattr(dlg, "_unbind_theme")
        assert hasattr(dlg, "filter_edit")
        dlg.resize(940, 620)
        dlg.show()
        dlg._on_loaded(dlg._worker, preview, None)
        _flush()

        assert dlg.table.rowCount() == 6
        assert len(dlg.selected_fids()) == 6

        # Resolution filter 1080p+ keeps 2160p & 1080p
        dlg.set_resolution_filter("1080p")
        assert dlg.table.rowCount() == 2
        dlg._invert_selection()
        assert set(dlg.selected_fids()) == {"f3", "f4", "f5", "f6"}
        assert "4 / 6" in dlg.summary_lbl.text()

        # Reset & trigger empty guidance
        dlg.filter_edit.setText("没有这个文件_999")
        _flush()
        assert dlg.table.rowCount() == 0
        assert not dlg.empty_state.isHidden()

        dlg.reset_filters()
        _flush()
        assert dlg.table.rowCount() == 6
        assert dlg.empty_state.isHidden()

        # Trigger incomplete split warning so warn label is visible during WCAG check
        dlg.set_media_filter("archive")
        dlg.table_model.setData(dlg.table_model.index(1, 0), Qt.Unchecked, Qt.CheckStateRole)
        assert not dlg.split_warn_lbl.isHidden()

        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=app)
            _flush(4)
            assert dlg._applied_theme == th
            for name, fg, bg in dlg.theme_contrast_pairs():
                ratio = _wcag_contrast(fg, bg)
                assert ratio >= 4.5, f"ShareFilePickerDialog {th} {name} contrast {ratio:.2f} < 4.5 ({fg} on {bg})"
    finally:
        dlg.close()
        dlg.deleteLater()
        _flush()


# ---------------------------------------------------------------------------
# 2. MSE Remux Hardening (Real FFmpeg, Atomic os.replace, Non-Conflict, Cleanup)
# ---------------------------------------------------------------------------

def _assert_no_remux_remnants(out_dir: Path) -> None:
    for item in out_dir.iterdir():
        assert not item.name.startswith(".mse-work"), f"leaked temp work dir: {item}"
        assert ".tmp" not in item.name, f"leaked temp container: {item}"
        if item.is_file() and item.suffix.lower() in (".mp4", ".webm"):
            assert item.stat().st_size > 0, f"0-byte remnant left behind: {item}"


def test_mse_remux_atomic_replace_and_non_conflicting_naming(fmp4_tracks, tmp_path: Path, monkeypatch) -> None:
    ff, _, vid, aud = fmp4_tracks
    tracks = [
        TrackResult(sb="v", mime="video/mp4", extension="mp4", data=vid, switched=False),
        TrackResult(sb="a", mime="audio/mp4", extension="m4a", data=aud, switched=False),
    ]
    replaced: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def spy_replace(src, dst):
        src_p, dst_p = Path(src), Path(dst)
        assert src_p.parent == dst_p.parent == tmp_path
        assert src_p.stat().st_size > 0
        replaced.append((src_p, dst_p))
        return real_replace(src, dst)

    monkeypatch.setattr(MR.os, "replace", spy_replace)

    out1 = MR.remux_recordings(tracks, tmp_path, ffmpeg=ff)
    assert len(out1) == 1 and out1[0].name == "recording.mp4"
    assert len(replaced) == 1 and replaced[0][1] == out1[0]
    first_bytes = out1[0].read_bytes()
    _assert_no_remux_remnants(tmp_path)

    # Second run without overwrite -> recording (2).mp4, preserving original recording.mp4
    out2 = MR.remux_recordings(tracks, tmp_path, ffmpeg=ff)
    assert len(out2) == 1 and out2[0].name == "recording (2).mp4"
    assert out1[0].read_bytes() == first_bytes
    _assert_no_remux_remnants(tmp_path)

    # Explicit overwrite=True replaces recording.mp4 atomically
    out3 = MR.remux_recordings(tracks, tmp_path, ffmpeg=ff, overwrite=True)
    assert len(out3) == 1 and out3[0].name == "recording.mp4"
    _assert_no_remux_remnants(tmp_path)


def test_mse_remux_truncated_mismatched_cancel_and_enospc_leave_zero_remnants(fmp4_tracks, tmp_path: Path, monkeypatch) -> None:
    ff, mux, vid, aud = fmp4_tracks

    # 1. Truncated fragment
    d_trunc = tmp_path / "trunc"
    truncated = TrackResult(sb="v", mime="video/mp4", extension="mp4", data=mux[:64], switched=False)
    with pytest.raises(RuntimeError):
        MR.remux_recordings([truncated], d_trunc, ffmpeg=ff)
    _assert_no_remux_remnants(d_trunc)
    assert list(d_trunc.iterdir()) == []

    # 2. Mismatched tracks (video track actually holds audio-only bytes)
    d_mismatch = tmp_path / "mismatch"
    mismatched = [
        TrackResult(sb="v", mime="video/mp4", extension="mp4", data=aud, switched=False),
        TrackResult(sb="a", mime="audio/mp4", extension="m4a", data=vid, switched=False),
    ]
    with pytest.raises(RuntimeError):
        MR.remux_recordings(mismatched, d_mismatch, ffmpeg=ff)
    _assert_no_remux_remnants(d_mismatch)
    assert list(d_mismatch.iterdir()) == []

    # 3. Non-zero FFmpeg exit (corrupt payload)
    d_bad = tmp_path / "bad"
    bad_track = TrackResult(sb="v", mime="video/mp4", extension="mp4", data=b"not-a-valid-mp4-stream" * 20, switched=False)
    with pytest.raises(RuntimeError):
        MR.remux_recordings([bad_track], d_bad, ffmpeg=ff)
    _assert_no_remux_remnants(d_bad)
    assert list(d_bad.iterdir()) == []

    # 4. Cancellation mid-remux
    d_cancel = tmp_path / "cancel"
    calls = {"n": 0}

    def cancel_after_write() -> bool:
        calls["n"] += 1
        return calls["n"] >= 2

    with pytest.raises(RuntimeError):
        MR.remux_recordings(
            [TrackResult(sb="v", mime="video/mp4", extension="mp4", data=mux, switched=False)],
            d_cancel,
            ffmpeg=ff,
            cancel=cancel_after_write,
        )
    _assert_no_remux_remnants(d_cancel)
    assert list(d_cancel.iterdir()) == []

    # 5. ENOSPC during fragment write & WebM write
    d_nospace = tmp_path / "nospace"
    real_write = MR._atomic_write_bytes

    def fail_enospc(*_a, **_k):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(MR, "_atomic_write_bytes", fail_enospc)
    with pytest.raises(OSError) as ei:
        MR.remux_recordings(
            [TrackResult(sb="w", mime="video/webm", extension="webm", data=b"\x1a\x45\xdf\xa3" + b"x" * 64, switched=False)],
            d_nospace,
            ffmpeg=ff,
        )
    assert ei.value.errno == errno.ENOSPC
    _assert_no_remux_remnants(d_nospace)
    assert list(d_nospace.iterdir()) == []

    monkeypatch.setattr(MR, "_atomic_write_bytes", real_write)

    def fail_frag_enospc(*_a, **_k):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(MR, "_write_fragment_file", fail_frag_enospc)
    d_frag_nospace = tmp_path / "frag_nospace"
    with pytest.raises(OSError) as ei2:
        MR.remux_recordings(
            [TrackResult(sb="v", mime="video/mp4", extension="mp4", data=mux, switched=False)],
            d_frag_nospace,
            ffmpeg=ff,
        )
    assert ei2.value.errno == errno.ENOSPC
    _assert_no_remux_remnants(d_frag_nospace)
    assert list(d_frag_nospace.iterdir()) == []


def test_mse_remux_rejects_zero_byte_staged_output_before_replace(fmp4_tracks, tmp_path: Path, monkeypatch) -> None:
    ff, mux, _, _ = fmp4_tracks
    d_zero = tmp_path / "zero_staged"
    replaced = []

    def fake_run(_ff, args, _cwd, _cancel, _timeout, *, loglevel="error"):
        if loglevel == "error":
            # Simulate FFmpeg exiting 0 while writing a 0-byte output file
            Path(args[-1]).write_bytes(b"")
            return ""
        return ""

    monkeypatch.setattr(MR, "_run", fake_run)
    monkeypatch.setattr(MR.os, "replace", lambda s, d: replaced.append((s, d)))
    with pytest.raises(RuntimeError):
        MR.remux_recordings(
            [TrackResult(sb="v", mime="video/mp4", extension="mp4", data=mux, switched=False)],
            d_zero,
            ffmpeg=ff,
        )
    assert replaced == []
    _assert_no_remux_remnants(d_zero)
    assert list(d_zero.iterdir()) == []


# ---------------------------------------------------------------------------
# 3. Media Sniff Probe: Timeout Cancellation & Redirect Sensitive Query Redaction
# ---------------------------------------------------------------------------

def test_probe_redacts_all_sensitive_query_params_and_redirect_logs(monkeypatch, caplog) -> None:
    raw = (
        "https://user:pass@cdn.example.test/stream/video.mp4"
        "?id=42&format=mp4&token=TOK_SECRET_1&auth=AUTH_SECRET_2&sig=SIG_SECRET_3"
        "&key=KEY_SECRET_4&cookie=CK_SECRET_5&jwt=JWT_SECRET_6&session=SESS_SECRET_7"
        "&access_token=AT_SECRET_8&x-amz-signature=AWS_SECRET_9#frag_secret"
    )
    cleaned = MP.redact_url_for_log(raw)
    for secret in (
        "user", "pass", "TOK_SECRET_1", "AUTH_SECRET_2", "SIG_SECRET_3",
        "KEY_SECRET_4", "CK_SECRET_5", "JWT_SECRET_6", "SESS_SECRET_7",
        "AT_SECRET_8", "AWS_SECRET_9", "frag_secret",
    ):
        assert secret not in cleaned, f"leaked {secret} in {cleaned}"
    assert "id=42" in cleaned and "format=mp4" in cleaned

    # End-to-end redirect logging through default_fetcher over local SiteServer
    with SiteServer() as server:
        rewrite_transport(monkeypatch, server, [HOST])
        server.add(
            HOST,
            "/start",
            b"",
            status=302,
            headers={
                "Location": (
                    f"https://{HOST}/final.mp4?format=mp4&token=LIVE_TOK_99&auth=LIVE_AUTH_99"
                    "&sig=LIVE_SIG_99&key=LIVE_KEY_99&cookie=LIVE_CK_99&jwt=LIVE_JWT_99&session=LIVE_SESS_99"
                )
            },
        )
        server.add(HOST, "/final.mp4", b"v" * 2048, content_type="video/mp4")
        fetch = MP.default_fetcher(timeout=5.0)
        try:
            with caplog.at_level(logging.DEBUG, logger=MP.__name__), local_only(server) as guard:
                info = MP.probe(f"https://{HOST}/start?token=INIT_TOK_77", "video", fetch=fetch)
            assert guard.count == 0
            assert info.size_bytes == 2048
        finally:
            fetch.close()

    joined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "redirect" in joined_logs.lower()
    assert "format=mp4" in joined_logs
    for secret in (
        "INIT_TOK_77", "LIVE_TOK_99", "LIVE_AUTH_99", "LIVE_SIG_99",
        "LIVE_KEY_99", "LIVE_CK_99", "LIVE_JWT_99", "LIVE_SESS_99",
    ):
        assert secret not in joined_logs, f"redirect log leaked {secret}: {joined_logs}"


def test_probe_timeout_and_cancellation_propagate_cleanly(monkeypatch) -> None:
    class _ProbeStopped(Exception):
        pass

    # 1. Cancellation raised inside check() during fetch MUST NOT be swallowed by probe()
    def slow_fetch_calls_check(method, url, *, headers=None, range_header=None):
        raise AssertionError("should not run after cancel")

    with pytest.raises(_ProbeStopped):
        MP.probe(f"https://{HOST}/a.mp4", "video", fetch=slow_fetch_calls_check, check=lambda: (_ for _ in ()).throw(_ProbeStopped()))

    # 2. Cancellation triggered during redirect hop in default_fetcher propagates out of probe()
    with SiteServer() as server:
        rewrite_transport(monkeypatch, server, [HOST])
        server.add(HOST, "/hop1", b"", status=302, headers={"Location": f"https://{HOST}/hop2?token=NO_LEAK"})
        server.add(HOST, "/hop2", b"x" * 1024, content_type="video/mp4")
        cancel_ev = threading.Event()
        calls = {"n": 0}

        def check_on_second_call():
            calls["n"] += 1
            if calls["n"] >= 3:
                cancel_ev.set()
            if cancel_ev.is_set():
                raise _ProbeStopped()

        fetch = MP.default_fetcher(timeout=5.0, check=check_on_second_call)
        try:
            with pytest.raises(_ProbeStopped), local_only(server):
                MP.probe(f"https://{HOST}/hop1", "video", fetch=fetch, check=check_on_second_call)
        finally:
            fetch.close()

    # 3. Wall-clock timeout cleanly bounds slow server probe
    with SiteServer() as server:
        rewrite_transport(monkeypatch, server, [HOST])
        server.add(HOST, "/slow.mp4", lambda _req: (time.sleep(0.8), (200, {"Content-Type": "video/mp4"}, b"x" * 1024))[1])
        fetch = MP.default_fetcher(timeout=0.15)
        try:
            t0 = time.monotonic()
            with local_only(server):
                info = MP.probe(f"https://{HOST}/slow.mp4", "video", fetch=fetch)
            elapsed = time.monotonic() - t0
            assert info.failed is True
            assert elapsed < 0.65, f"probe timeout took too long: {elapsed:.2f}s"
        finally:
            fetch.close()

    # 4. fetch.cancel() prevents further requests cleanly
    fetch_c = MP.default_fetcher(timeout=5.0)
    fetch_c.cancel()
    with pytest.raises(TimeoutError):
        fetch_c("HEAD", f"https://{HOST}/after_cancel.mp4")


def test_probe_blocked_redirect_logs_redacted_urls(monkeypatch, caplog) -> None:
    with SiteServer() as server:
        rewrite_transport(monkeypatch, server, [HOST])
        server.add(
            HOST,
            "/downgrade",
            b"",
            status=302,
            headers={"Location": f"http://{HOST}/plain.mp4?jwt=JWT_LEAK_BLOCKED&session=SESS_LEAK_BLOCKED"},
        )
        fetch = MP.default_fetcher(timeout=5.0)
        try:
            with caplog.at_level(logging.WARNING, logger=MP.__name__), local_only(server):
                info = MP.probe(f"https://{HOST}/downgrade?auth=AUTH_LEAK_BLOCKED", "video", fetch=fetch)
            assert info.failed is True
        finally:
            fetch.close()
    joined = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "downgrade" in joined.lower() or "redirect" in joined.lower()
    for secret in ("JWT_LEAK_BLOCKED", "SESS_LEAK_BLOCKED", "AUTH_LEAK_BLOCKED"):
        assert secret not in joined

