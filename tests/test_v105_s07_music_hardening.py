"""COZONE Studio v1.0.5 S07: Music atomic lyrics/cache export, 4-theme readability & 940x620 narrow layout tests."""
from __future__ import annotations

import errno
import hashlib
import json
import os
from pathlib import Path
import re
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QRect
from PySide6.QtGui import QColor, QImage, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QLabel,
    QLineEdit,
    QPushButton,
    QSlider,
    QWidget,
)

from cozone.core import settings as S
from cozone.core.audio_quality import AudioQuality
from cozone.core.hires_site_template import HiResAlbumDetail, HiResNetdiskMirror, HiResTrack
from cozone.core.free_music_hub import FreeMusicTrack
from cozone.core.music_library_store import LrcLine
from cozone.core.settings import Settings
from cozone.gui.studio import music_detail_view as MDV
from cozone.gui.studio import page_music as PM
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from cozone.gui.studio.window import StudioWindow
from tests import qt_helpers

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def app(request) -> QApplication:
    qapp = qt_helpers.qapp(request)
    studio_theme.apply("obsidian", app=qapp)
    return qapp


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _rel_luminance(col: QColor) -> float:
    def _lin(ch: float) -> float:
        return ch / 12.92 if ch <= 0.03928 else ((ch + 0.055) / 1.055) ** 2.4

    return (
        0.2126 * _lin(col.redF())
        + 0.7152 * _lin(col.greenF())
        + 0.0722 * _lin(col.blueF())
    )


def _contrast_ratio(fg: QColor | str, bg: QColor | str) -> float:
    c_fg = fg if isinstance(fg, QColor) else QColor(str(fg))
    c_bg = bg if isinstance(bg, QColor) else QColor(str(bg))
    if c_fg.alpha() < 255:
        a = c_fg.alphaF()
        c_fg = QColor.fromRgbF(
            c_fg.redF() * a + c_bg.redF() * (1.0 - a),
            c_fg.greenF() * a + c_bg.greenF() * (1.0 - a),
            c_fg.blueF() * a + c_bg.blueF() * (1.0 - a),
        )
    l1, l2 = sorted([_rel_luminance(c_fg), _rel_luminance(c_bg)], reverse=True)
    return (l1 + 0.05) / (l2 + 0.05)


def _make_png_bytes(w: int = 64, h: int = 64, color: str = "#336699") -> bytes:
    from PySide6.QtCore import QBuffer, QIODevice

    img = QImage(w, h, QImage.Format.Format_ARGB32)
    img.fill(QColor(color))
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    assert img.save(buf, "PNG")
    return bytes(buf.data())


def _make_isolated_music_page(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    theme: str = "obsidian",
):
    studio_theme.apply(theme, app=app)
    app_root = tmp_path / "appdata"
    app_root.mkdir(parents=True, exist_ok=True)
    out_dir = tmp_path / "downloads"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(S, "app_dir", lambda: app_root)
    monkeypatch.setattr(PM, "app_dir", lambda: app_root)

    toasts: list[str] = []
    host = SimpleNamespace(
        s=SimpleNamespace(out_dir=str(out_dir), proxy_for=lambda *_a: ""),
        admit_text=lambda text, **_kw: (len([ln for ln in str(text or "").splitlines() if ln.strip()]), 0, []),
        toast_requested=SimpleNamespace(emit=lambda msg: toasts.append(str(msg))),
        open_accounts=lambda *_a, **_kw: None,
    )
    page = PM.MusicHubPage(host)
    page._prefetch_track_covers = lambda *_a, **_kw: None
    page._prefetch_covers = lambda *_a, **_kw: None
    page.resize(1180, 760)
    page.show()
    app.processEvents()
    return page, host, toasts, app_root, out_dir


def _sample_album_detail() -> HiResAlbumDetail:
    return HiResAlbumDetail(
        site_id="cnhires",
        item_id="10507",
        source_url="https://www.cnhires.com/album/10507.html",
        title="坂本龙一 · 12 (24bit/96kHz 母带原盘精选)",
        artist="坂本龙一",
        release_info="2023 · Milan Records",
        spec_badge="FLAC 24bit/96kHz",
        quality=AudioQuality(codec="FLAC", bit_depth=24, sample_rate=96000, bitrate=3120000),
        tracks=(
            HiResTrack(index=1, title="20210310 — 序曲与室内钢琴", duration_sec=214, spec="FLAC 24bit/96kHz"),
            HiResTrack(index=2, title="20211130 — 合成器呼吸", duration_sec=268, spec="FLAC 24bit/96kHz"),
            HiResTrack(index=3, title="20220123 — 深夜静默变奏", duration_sec=195, spec="FLAC 24bit/96kHz"),
        ),
        mirrors=(
            HiResNetdiskMirror(
                platform="quark",
                platform_label="夸克网盘",
                url="https://pan.quark.cn/s/abcdef1234567890",
                access_code="k8m2",
                unzip_password="hires",
            ),
            HiResNetdiskMirror(
                platform="baidu",
                platform_label="百度网盘",
                url="https://pan.baidu.com/s/1ExampleShareLongToken998877",
                access_code="b7q9",
                unzip_password="",
            ),
        ),
        audition_url="https://example.invalid/audition.flac",
        description="原盘母带无损录制，包含完整曲目与高解析度动态频谱。",
    )


def _sample_lrc_lines() -> list[LrcLine]:
    return [
        LrcLine(time_ms=1000, text="窗外的麻雀在电线杆上多嘴\nSparrows outside chatter on the wire"),
        LrcLine(time_ms=8500, text="你说这一句很有夏天的感觉\nYou said this line feels just like summer"),
        LrcLine(time_ms=16200, text="手中的铅笔在纸上来来回回\nThe pencil in hand wanders across the page"),
        LrcLine(time_ms=24000, text="我用几行字形容你是我的谁\nA few written lines describe who you are to me"),
    ]


def _rect_in(widget: QWidget, ancestor: QWidget) -> QRect:
    tl = widget.mapTo(ancestor, widget.rect().topLeft())
    return QRect(tl, widget.size())


def _assert_controls_unclipped_and_non_overlapping(
    container: QWidget,
    controls: list[QWidget],
    *,
    label: str,
    tol_px: int = 2,
) -> None:
    c_rect = container.rect()
    visible_rects: list[tuple[str, QRect]] = []
    for w in controls:
        if not w.isVisible():
            continue
        r = _rect_in(w, container)
        name = w.objectName() or (w.text() if hasattr(w, "text") else w.__class__.__name__)
        assert r.width() > 0 and r.height() > 0, f"[{label}] control {name!r} has empty geometry {r}"
        assert r.left() >= c_rect.left() - tol_px, f"[{label}] control {name!r} clips left: {r} vs {c_rect}"
        assert r.right() <= c_rect.right() + tol_px, f"[{label}] control {name!r} clips right: {r} vs {c_rect}"
        assert r.top() >= c_rect.top() - tol_px, f"[{label}] control {name!r} clips top: {r} vs {c_rect}"
        assert r.bottom() <= c_rect.bottom() + tol_px, f"[{label}] control {name!r} clips bottom: {r} vs {c_rect}"
        visible_rects.append((name, r))
    for i in range(len(visible_rects)):
        name_a, ra = visible_rects[i]
        for j in range(i + 1, len(visible_rects)):
            name_b, rb = visible_rects[j]
            inter = ra.intersected(rb)
            if not inter.isEmpty() and inter.width() > tol_px and inter.height() > tol_px:
                pytest.fail(f"[{label}] controls overlap: {name_a!r} {ra} vs {name_b!r} {rb} (inter={inter})")


# ============================================================================
# 1. Atomic Lyrics Export + Audio Overwrite Guard + ENOSPC Safety
# ============================================================================


@pytest.mark.parametrize("ext", [".flac", ".mp3", ".wav", ".m4a", ".dsf", ".cue"])
def test_export_lyrics_forbids_audio_extension_overwrite(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ext: str,
) -> None:
    page, _host, toasts, _app_root, _out_dir = _make_isolated_music_page(app, tmp_path, monkeypatch)
    try:
        audio_file = tmp_path / f"master_track{ext}"
        orig_bytes = b"AUDIO_MASTER_SENTINEL_" + ext.encode("ascii") * 64
        audio_file.write_bytes(orig_bytes)
        orig_sha = _sha256(audio_file)

        tr = PM._MusicQueueTrack(
            track_id="local:audio1",
            title="七里香",
            artist="周杰伦",
            local_path=str(audio_file),
            source="local",
            lrc_lines=_sample_lrc_lines(),
        )
        page._queue = [tr]
        page._queue_index = 0
        page._set_lyrics_lines(tr.lrc_lines)
        toasts.clear()

        with pytest.raises(ValueError, match="音频"):
            page.export_current_lyrics(audio_file)

        assert audio_file.read_bytes() == orig_bytes
        assert _sha256(audio_file) == orig_sha
        assert list(tmp_path.glob("*.tmp")) == []
        assert toasts and "失败" in toasts[-1]
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_export_lyrics_forbids_hardlink_and_symlink_to_audio_file(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, _host, toasts, _app_root, _out_dir = _make_isolated_music_page(app, tmp_path, monkeypatch)
    try:
        audio_file = tmp_path / "album_master.flac"
        orig_bytes = b"fLaC_LOSSLESS_PROTECTED_AUDIO_" * 128
        audio_file.write_bytes(orig_bytes)
        orig_sha = _sha256(audio_file)

        # Hardlink disguised with .lrc extension sharing the exact same (st_dev, st_ino)
        hardlink_lrc = tmp_path / "disguised_hardlink.lrc"
        os.link(audio_file, hardlink_lrc)

        other_mp3 = tmp_path / "other_song.mp3"
        other_bytes = b"ID3_OTHER_AUDIO_" * 64
        other_mp3.write_bytes(other_bytes)
        other_sha = _sha256(other_mp3)

        tr = PM._MusicQueueTrack(
            track_id="local:audio2",
            title="七里香",
            artist="周杰伦",
            local_path=str(audio_file),
            source="local",
            lrc_lines=_sample_lrc_lines(),
        )
        page._queue = [tr]
        page._queue_index = 0
        page._set_lyrics_lines(tr.lrc_lines)
        toasts.clear()

        with pytest.raises(ValueError, match="音频"):
            page.export_current_lyrics(hardlink_lrc)

        assert _sha256(audio_file) == orig_sha
        assert _sha256(hardlink_lrc) == orig_sha
        assert list(tmp_path.glob("*.tmp")) == []
        assert toasts and "失败" in toasts[-1]

        # Symlink disguised with .lrc pointing to active track AND another audio file (if OS allows symlinks)
        sym_active = tmp_path / "symlink_to_active.lrc"
        sym_other = tmp_path / "symlink_to_other.lrc"
        try:
            os.symlink(audio_file, sym_active)
            os.symlink(other_mp3, sym_other)
            symlinks_supported = True
        except OSError:
            symlinks_supported = False

        if symlinks_supported:
            toasts.clear()
            with pytest.raises(ValueError, match="音频"):
                page.export_current_lyrics(sym_active)
            assert _sha256(audio_file) == orig_sha

            toasts.clear()
            with pytest.raises(ValueError, match="音频"):
                page.export_current_lyrics(sym_other)
            assert _sha256(other_mp3) == other_sha
            assert list(tmp_path.glob("*.tmp")) == []
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_export_lyrics_atomic_fsync_and_enospc_preserves_original_and_foreign_tmp(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, _host, toasts, _app_root, _out_dir = _make_isolated_music_page(app, tmp_path, monkeypatch)
    try:
        tr = PM._MusicQueueTrack(
            track_id="qq:7001",
            title="七里香",
            artist="周杰伦",
            album="七里香",
            source="qq",
            lrc_lines=_sample_lrc_lines(),
        )
        page._queue = [tr]
        page._queue_index = 0
        page._set_lyrics_lines(tr.lrc_lines)

        lrc_dir = tmp_path / "lyrics_out"
        lrc_dir.mkdir(parents=True, exist_ok=True)
        dest = lrc_dir / "qilixiang.lrc"
        orig_lrc = "[00:00.00]原始已保存的珍贵歌词版本\n".encode("utf-8")
        dest.write_bytes(orig_lrc)
        orig_sha = _sha256(dest)

        # Unrelated foreign temp file in the same directory MUST NOT be deleted
        foreign_tmp = lrc_dir / "qilixiang.lrc.foreign.tmp"
        foreign_tmp.write_bytes(b"FOREIGN_TMP_DO_NOT_DELETE")

        # 1) Simulated ENOSPC during os.fsync preserves original .lrc & SHA-256 and cleans ONLY owned temp
        real_fsync = os.fsync

        def _enospc_fsync(_fd: int) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(os, "fsync", _enospc_fsync)
        toasts.clear()
        with pytest.raises(OSError) as exc_info:
            page.export_current_lyrics(dest)
        assert exc_info.value.errno == errno.ENOSPC
        assert dest.read_bytes() == orig_lrc
        assert _sha256(dest) == orig_sha
        assert foreign_tmp.exists() and foreign_tmp.read_bytes() == b"FOREIGN_TMP_DO_NOT_DELETE"
        # Only foreign_tmp should remain as *.tmp in lrc_dir
        assert [p.name for p in lrc_dir.glob("*.tmp")] == [foreign_tmp.name]
        assert toasts and ("磁盘" in toasts[-1] or "空间" in toasts[-1] or "失败" in toasts[-1])

        # 2) Simulated ENOSPC during os.replace also preserves original .lrc & cleans ONLY owned temp
        monkeypatch.setattr(os, "fsync", real_fsync)
        real_replace = os.replace

        def _enospc_replace(_src, _dst) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(os, "replace", _enospc_replace)
        toasts.clear()
        with pytest.raises(OSError) as exc_info2:
            page.export_current_lyrics(dest)
        assert exc_info2.value.errno == errno.ENOSPC
        assert _sha256(dest) == orig_sha
        assert [p.name for p in lrc_dir.glob("*.tmp")] == [foreign_tmp.name]
        assert toasts and "失败" in toasts[-1]

        # 3) Happy path uses fsync + same-dir temp + os.replace atomically
        monkeypatch.setattr(os, "replace", real_replace)
        fsync_calls: list[int] = []
        replace_pairs: list[tuple[Path, Path]] = []

        def _spy_fsync(fd: int) -> None:
            fsync_calls.append(fd)
            return real_fsync(fd)

        def _spy_replace(src, dst) -> None:
            replace_pairs.append((Path(src), Path(dst)))
            return real_replace(src, dst)

        monkeypatch.setattr(os, "fsync", _spy_fsync)
        monkeypatch.setattr(os, "replace", _spy_replace)
        out = page.export_current_lyrics(dest)
        assert out == dest
        assert len(fsync_calls) >= 1
        assert len(replace_pairs) == 1
        src_p, dst_p = replace_pairs[0]
        assert src_p.parent == dest.parent and dst_p == dest
        txt = dest.read_text(encoding="utf-8")
        assert "[ti:七里香]" in txt and "窗外的麻雀" in txt
        assert [p.name for p in lrc_dir.glob("*.tmp")] == [foreign_tmp.name]
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_on_export_lyrics_clicked_handles_audio_guard_and_enospc_without_crash(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, _host, toasts, _app_root, _out_dir = _make_isolated_music_page(app, tmp_path, monkeypatch)
    try:
        audio_file = tmp_path / "protected.flac"
        audio_file.write_bytes(b"FLAC_CLICK_GUARD" * 32)
        orig_sha = _sha256(audio_file)
        tr = PM._MusicQueueTrack(
            track_id="local:click1",
            title="七里香",
            artist="周杰伦",
            local_path=str(audio_file),
            source="local",
            lrc_lines=_sample_lrc_lines(),
        )
        page._queue = [tr]
        page._queue_index = 0
        page._set_lyrics_lines(tr.lrc_lines)

        # 1) Picking an audio file from QFileDialog -> caught gracefully with single toast, audio untouched
        monkeypatch.setattr(
            PM.QFileDialog,
            "getSaveFileName",
            lambda *_a, **_kw: (str(audio_file), "LRC 歌词 (*.lrc)"),
        )
        toasts.clear()
        page._on_export_lyrics_clicked()
        assert _sha256(audio_file) == orig_sha
        assert len(toasts) == 1 and "失败" in toasts[0]

        # 2) Picking a valid .lrc under ENOSPC -> caught gracefully with single toast, existing .lrc untouched
        lrc_target = tmp_path / "existing.lrc"
        lrc_target.write_bytes(b"[00:00.00]KEEP\n")
        lrc_sha = _sha256(lrc_target)
        monkeypatch.setattr(
            PM.QFileDialog,
            "getSaveFileName",
            lambda *_a, **_kw: (str(lrc_target), "LRC 歌词 (*.lrc)"),
        )
        monkeypatch.setattr(
            os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError(errno.ENOSPC, "No space left"))
        )
        toasts.clear()
        page._on_export_lyrics_clicked()
        assert _sha256(lrc_target) == lrc_sha
        assert len(toasts) == 1 and ("磁盘" in toasts[0] or "失败" in toasts[0])
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_cover_cache_and_last_session_atomic_fsync_and_enospc_safety(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, _host, _toasts, app_root, _out_dir = _make_isolated_music_page(app, tmp_path, monkeypatch)
    try:
        # 1) _AlbumCoverCache.save_disk_bytes & put() atomic write + ENOSPC safety
        cache_dir = tmp_path / "cover_cache"
        cache = PM._AlbumCoverCache(cache_dir)
        png_bytes = _make_png_bytes(64, 64, "#52525b")
        url_a = "https://img.example.test/cover_a.png"
        url_b = "https://img.example.test/cover_b.png"
        cache_dir.mkdir(parents=True, exist_ok=True)
        foreign_cover_tmp = cache_dir / "unrelated.tmp"
        foreign_cover_tmp.write_bytes(b"KEEP_ME")

        real_fsync = os.fsync
        fsync_hits: list[int] = []

        def _spy_fsync(fd: int) -> None:
            fsync_hits.append(fd)
            return real_fsync(fd)

        monkeypatch.setattr(os, "fsync", _spy_fsync)
        cache.save_disk_bytes(url_a, png_bytes)
        dp_a = cache._disk_path(url_a)
        assert dp_a is not None and dp_a.is_file() and dp_a.read_bytes() == png_bytes
        assert len(fsync_hits) >= 1

        # put(..., raw_bytes=...) MUST also use fsync + atomic temp (not bare dp.write_bytes)
        fsync_hits.clear()
        pix = QPixmap()
        assert pix.loadFromData(png_bytes)
        cache.put(url_b, pix, raw_bytes=png_bytes)
        dp_b = cache._disk_path(url_b)
        assert dp_b is not None and dp_b.is_file() and dp_b.read_bytes() == png_bytes
        assert len(fsync_hits) >= 1

        # Simulate ENOSPC on cover write -> no 0-byte target, owned temp cleaned, foreign tmp intact
        url_c = "https://img.example.test/cover_c.png"
        monkeypatch.setattr(
            os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError(errno.ENOSPC, "No space left"))
        )
        cache.put(url_c, pix, raw_bytes=png_bytes)
        dp_c = cache._disk_path(url_c)
        assert dp_c is not None and not dp_c.exists()
        assert [p.name for p in cache_dir.glob("*.tmp")] == [foreign_cover_tmp.name]

        # 2) _save_last_session atomic fsync + ENOSPC preservation
        monkeypatch.setattr(os, "fsync", _spy_fsync)
        fsync_hits.clear()
        page._queue = [
            PM._MusicQueueTrack(
                track_id="qq:901",
                title="第一版会话曲目",
                artist="歌手甲",
                source="qq",
                free_track=FreeMusicTrack("qq:901", "qq", "901", "第一版会话曲目", "歌手甲"),
            )
        ]
        page._queue_index = 0
        page._save_last_session()
        sess_path = page._session_file_path()
        assert sess_path.is_file()
        assert len(fsync_hits) >= 1
        v1_bytes = sess_path.read_bytes()
        v1_sha = _sha256(sess_path)
        foreign_sess_tmp = sess_path.parent / "music_last_session.json.other.tmp"
        foreign_sess_tmp.write_bytes(b"OTHER_SESSION_TMP")

        # Update queue and fail with ENOSPC -> v1 bytes & SHA-256 preserved 100%
        page._queue = [
            PM._MusicQueueTrack(
                track_id="qq:902",
                title="第二版未落盘曲目",
                artist="歌手乙",
                source="qq",
                free_track=FreeMusicTrack("qq:902", "qq", "902", "第二版未落盘曲目", "歌手乙"),
            )
        ]
        monkeypatch.setattr(
            os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError(errno.ENOSPC, "No space left"))
        )
        page._save_last_session()
        assert sess_path.read_bytes() == v1_bytes
        assert _sha256(sess_path) == v1_sha
        assert json.loads(sess_path.read_text(encoding="utf-8"))["queue"][0]["title"] == "第一版会话曲目"
        assert [p.name for p in sess_path.parent.glob("*.tmp")] == [foreign_sess_tmp.name]
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        qt_helpers.flush_deferred_deletes()


# ============================================================================
# 2. Zero Hardcoded Hexes + _bind_theme_changed + 4-Theme WCAG >= 4.5:1
# ============================================================================


def test_zero_hardcoded_hex_colors_and_standard_theme_binding() -> None:
    hex_re = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    for rel in ("cozone/gui/studio/music_detail_view.py", "cozone/gui/studio/page_music.py"):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        hits = [
            f"{rel}:{idx}: {line.strip()}"
            for idx, line in enumerate(src.splitlines(), 1)
            if hex_re.search(line) and not line.lstrip().startswith("#")
        ]
        assert not hits, f"Hardcoded hex colors remain in {rel}:\n" + "\n".join(hits)
        assert '_bind_theme_changed(self, "apply_theme")' in src, (
            f"{rel} must bind studio_theme via _bind_theme_changed(self, \"apply_theme\")"
        )


def test_four_theme_live_refresh_and_wcag_contrast_music_hub(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, _host, _toasts, _app_root, _out_dir = _make_isolated_music_page(app, tmp_path, monkeypatch)
    try:
        # Populate tracklist, lyrics, queue, favorites, and active track
        tracks = [
            FreeMusicTrack("qq:1", "qq", "1", "七里香", "周杰伦", album="七里香", duration_s=299, source_label="QQ音乐"),
            FreeMusicTrack("wy:2", "wy", "2", "晴天", "周杰伦", album="叶惠美", duration_s=269, source_label="网易云"),
        ]
        page._populate_free_tracklist(tracks, title="热门华语榜单", subtitle="聚合推荐 · 2 首")
        q_tr = PM._MusicQueueTrack(
            track_id="qq:1",
            title="七里香",
            artist="周杰伦",
            album="七里香",
            source="qq",
            source_label="QQ音乐",
            spec_badge="无损 FLAC",
            codec="FLAC",
            duration_s=299,
            free_track=tracks[0],
            lrc_lines=_sample_lrc_lines(),
        )
        page._queue = [q_tr]
        page._queue_index = 0
        page._rebuild_queue_list()
        page._update_now_playing_metadata(q_tr)
        page.lrc_list.setCurrentRow(1)
        page._active_lrc_idx = 1
        page._update_bar_lyrics_at(1)
        app.processEvents()

        theme_lums: dict[str, float] = {}
        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=app)
            app.processEvents()

            bg_card = studio_theme.token("card")
            bg_card2 = studio_theme.token("card2")
            bg_sel = studio_theme.token("sel")
            bg_page = studio_theme.token("bg")
            text_c = studio_theme.token("text")
            muted_c = studio_theme.token("muted")

            # Track table row foregrounds updated live to active theme tokens & >= 4.5:1
            title_fg = page.track_table.item(0, 1).foreground().color()
            artist_fg = page.track_table.item(0, 2).foreground().color()
            assert title_fg == QColor(text_c)
            assert artist_fg == QColor(muted_c)
            assert _contrast_ratio(title_fg, bg_page) >= 4.5
            assert _contrast_ratio(title_fg, bg_sel) >= 4.5
            assert _contrast_ratio(artist_fg, bg_page) >= 4.5
            assert _contrast_ratio(artist_fg, bg_sel) >= 4.5

            # Lyrics active & inactive contrast >= 4.5:1
            lrc_qss = page.lrc_list.styleSheet()
            assert text_c.lower() in lrc_qss.lower()
            assert muted_c.lower() in lrc_qss.lower()
            assert "selected:!active" in lrc_qss
            assert _contrast_ratio(text_c, bg_sel) >= 4.5
            assert _contrast_ratio(muted_c, bg_card) >= 4.5

            # Bottom transport bar readable text & primary play button contrast >= 4.5:1
            pri_bg, pri_fg, _pri_h, _pri_p = PM._primary_btn_colors()
            assert _contrast_ratio(pri_fg, pri_bg) >= 4.5
            assert _contrast_ratio(text_c, bg_card) >= 4.5
            assert _contrast_ratio(muted_c, bg_card) >= 4.5
            assert page.bar_sub_lbl.property("role") == "muted"
            assert page.pos_lbl.property("role") == "muted"
            assert page.dur_lbl.property("role") == "muted"
            assert page.stage_pos_lbl.property("role") == "muted"
            assert page.stage_dur_lbl.property("role") == "muted"
            assert page.lrc_offset_lbl.property("role") == "muted"
            assert text_c.lower() in page.bar_lyric_lbl.styleSheet().lower()
            assert muted_c.lower() in page.bar_lyric_next_lbl.styleSheet().lower()

            # Playlist card delegate cover badge & text contrast >= 4.5:1
            assert _contrast_ratio(text_c, bg_card2) >= 4.5
            assert _contrast_ratio(muted_c, bg_card) >= 4.5

            # Render real widget to verify visual theme refresh actually repaints pixels
            page.set_section("music_player")
            app.processEvents()
            img = page.grab().toImage()
            assert not img.isNull()
            corner = img.pixelColor(4, 4)
            theme_lums[th] = _rel_luminance(corner)

        # Dark themes must render visibly darker than light themes
        assert theme_lums["obsidian"] < 0.15 and theme_lums["midnight"] < 0.15
        assert theme_lums["alabaster"] > 0.75 and theme_lums["paper"] > 0.70
    finally:
        studio_theme.apply("obsidian", app=app)
        page.shutdown()
        page.close()
        page.deleteLater()
        qt_helpers.flush_deferred_deletes()


def test_four_theme_live_refresh_and_wcag_contrast_album_detail_view(
    app: QApplication,
) -> None:
    studio_theme.apply("obsidian", app=app)
    dv = MDV.AlbumDetailView()
    dv.resize(940, 620)
    dv.set_netdisk_auth_map({"quark": True, "baidu": False})
    dv.set_detail(_sample_album_detail())
    dv.show()
    app.processEvents()
    try:
        cover_lums: dict[str, float] = {}
        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=app)
            app.processEvents()

            bg_card = studio_theme.token("card")
            bg_card2 = studio_theme.token("card2")
            bg_input = studio_theme.token("input")
            text_c = studio_theme.token("text")
            muted_c = studio_theme.token("muted")

            # Primary icon fg vs primary button bg (theme.py uses #ffffff dark / #09090b light)
            pri_btn_bg = "#ffffff" if studio_theme.is_dark else "#09090b"
            assert _contrast_ratio(MDV._primary_fg(), pri_btn_bg) >= 4.5

            # Telemetry frame & values contrast >= 4.5:1
            assert bg_input.lower() in dv.telemetry_frame.styleSheet().lower()
            for lbl in dv._telemetry_labels.values():
                assert text_c.lower() in lbl.styleSheet().lower()
            assert _contrast_ratio(text_c, bg_input) >= 4.5
            assert _contrast_ratio(muted_c, bg_input) >= 4.5

            # Spec badge & track rows contrast >= 4.5:1
            for spec in ("DSD128", "FLAC 24bit/96kHz", "WAV 16bit/44.1kHz"):
                fg_c, bg_c = MDV._badge_palette(spec)
                assert _contrast_ratio(fg_c, bg_c) >= 4.5

            assert dv._track_rows
            for row in dv._track_rows:
                assert row._spec_lbl is not None
                assert text_c.lower() in row._spec_lbl.styleSheet().lower()
                assert bg_card2.lower() in row._spec_lbl.styleSheet().lower()
                assert _contrast_ratio(text_c, bg_card2) >= 4.5

            # Readable secondary labels use 'muted' (>= 5.35:1) rather than low-contrast 'subtle'
            assert dv.track_count_lbl.property("role") == "muted"

            # Cover placeholder repaints dynamically for each theme
            cov_img = dv.cover_frame.grab().toImage()
            assert not cov_img.isNull()
            cover_lums[th] = _rel_luminance(cov_img.pixelColor(8, 8))

        assert cover_lums["obsidian"] < 0.15 and cover_lums["midnight"] < 0.20
        assert cover_lums["alabaster"] > 0.70 and cover_lums["paper"] > 0.65
    finally:
        dv.shutdown()
        dv.close()
        dv.deleteLater()
        qt_helpers.flush_deferred_deletes()
        # Theme switch after shutdown/deleteLater must never raise RuntimeError
        studio_theme.apply("paper", app=app)
        studio_theme.apply("obsidian", app=app)


# ============================================================================
# 3. Narrow Layout (940x620) Zero Overlap & Zero Clipping + Offscreen Screens
# ============================================================================


def test_narrow_layout_940x620_zero_overlap_and_clipping(
    app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OG_INTENT_PROBE", "0")
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    studio_theme.apply("obsidian", app=app)

    app_root = tmp_path / "narrow_appdata"
    app_root.mkdir(parents=True, exist_ok=True)
    out_dir = tmp_path / "narrow_downloads"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(S, "app_dir", lambda: app_root)
    monkeypatch.setattr(PM, "app_dir", lambda: app_root)

    settings = Settings()
    settings.out_dir = str(out_dir)
    settings.theme = "obsidian"
    settings.check_updates = False
    settings.auto_update_kernel = False
    settings.watch_clipboard = False
    settings.minimize_to_tray = False
    settings.restore_tasks = False

    win = StudioWindow(settings)
    if win.page_cinema is not None and hasattr(win.page_cinema, "_init_load_timer"):
        win.page_cinema._init_load_timer.stop()
    win.host.set_paused(True)
    try:
        win.resize(940, 620)
        win.show()
        win.switch_workspace("music", target_page="music_discover")
        app.processEvents()

        page = win.page_music
        assert page is not None
        page._prefetch_track_covers = lambda *_a, **_kw: None
        page._prefetch_covers = lambda *_a, **_kw: None

        # Seed track + lyrics so every control is active
        tracks = [
            FreeMusicTrack("qq:1", "qq", "1", "七里香 (24bit/96kHz 无损原盘)", "周杰伦", album="七里香", duration_s=299, source_label="QQ音乐"),
            FreeMusicTrack("wy:2", "wy", "2", "以父之名", "周杰伦", album="叶惠美", duration_s=342, source_label="网易云"),
        ]
        q_tr = PM._MusicQueueTrack(
            track_id="qq:1",
            title="七里香 (24bit/96kHz 无损原盘)",
            artist="周杰伦",
            album="七里香",
            source="qq",
            source_label="QQ音乐",
            spec_badge="无损 FLAC",
            codec="FLAC",
            duration_s=299,
            free_track=tracks[0],
            lrc_lines=_sample_lrc_lines(),
        )
        page._queue = [q_tr]
        page._queue_index = 0
        page._rebuild_queue_list()
        page._update_now_playing_metadata(q_tr)
        page.lrc_list.setCurrentRow(1)
        page._active_lrc_idx = 1
        page._update_bar_lyrics_at(1)
        app.processEvents()

        # (A) Discover wall + Bottom bar at StudioWindow 940x620
        _assert_controls_unclipped_and_non_overlapping(
            page.bottom_bar,
            [
                page.bar_cover_lbl,
                page.fav_btn,
                page.mode_btn,
                page.prev_btn,
                page.play_btn,
                page.next_btn,
                page.bar_lyric_box,
                page.quality_combo,
                page.bar_dl_btn,
                page.stage_btn,
                page.vol_slider,
            ],
            label="bottom_bar@940x620",
        )
        cat_controls = list(page._cat_buttons.values()) + [page.discover_status_lbl]
        top_card = page.search_input.parentWidget()
        assert top_card is not None
        _assert_controls_unclipped_and_non_overlapping(
            top_card,
            list(page._source_buttons.values()) + [page.search_input, page.search_btn] + cat_controls,
            label="discover_top_card@940x620",
        )

        # (B) Discover tracklist table at 940x620
        page._populate_free_tracklist(tracks, title="热门华语榜单", subtitle="聚合推荐 · 2 首")
        page.discover_stack.setCurrentIndex(1)
        app.processEvents()
        assert page.track_table.columnWidth(1) >= 160, (
            f"Track title column too narrow at 940x620: {page.track_table.columnWidth(1)}"
        )

        # (C) Now Playing stage + synced lyrics toolbar at 940x620
        win.switch_page("music_player")
        app.processEvents()
        lrc_card = page.lrc_list.parentWidget()
        stage_card = page.stage_cover.parentWidget()
        assert lrc_card is not None and stage_card is not None
        _assert_controls_unclipped_and_non_overlapping(
            lrc_card,
            [
                page.lrc_offset_minus_btn,
                page.lrc_offset_lbl,
                page.lrc_offset_plus_btn,
                page.lrc_bilingual_btn,
                page.lrc_export_btn,
                page.lrc_list,
            ],
            label="lrc_card@940x620",
        )
        _assert_controls_unclipped_and_non_overlapping(
            stage_card,
            [
                page.stage_cover,
                page.stage_prev_btn,
                page.stage_play_btn,
                page.stage_next_btn,
                page.stage_pos_lbl,
                page.stage_pos_slider,
                page.stage_dur_lbl,
            ],
            label="stage_card@940x620",
        )

        # (D) Library favorites toolbar at 940x620
        win.switch_page("music_library")
        app.processEvents()
        fav_top = page.playlist_combo.parentWidget()
        assert fav_top is not None
        _assert_controls_unclipped_and_non_overlapping(
            fav_top,
            [
                page.fav_stats_lbl,
                page.fav_play_all_btn,
                page.playlist_combo,
                page.pl_new_btn,
                page.pl_add_cur_btn,
                page.pl_remove_track_btn,
                page.pl_delete_btn,
                page.pl_cur_hint_lbl,
            ],
            label="library_fav_top@940x620",
        )

        # (E) Standalone AlbumDetailView at 940x620 AND narrow 680x540 (inside StudioWindow)
        dv = MDV.AlbumDetailView()
        dv.set_netdisk_auth_map({"quark": True, "baidu": False})
        dv.set_detail(_sample_album_detail())
        try:
            for sz_w, sz_h in ((940, 620), (680, 540)):
                dv.resize(sz_w, sz_h)
                dv.show()
                app.processEvents()
                hero_card = dv.cover_frame.parentWidget()
                assert hero_card is not None
                _assert_controls_unclipped_and_non_overlapping(
                    hero_card,
                    [
                        dv.cover_frame,
                        dv.site_badge,
                        dv.spec_badge_widget,
                        dv.mirror_count_badge,
                        dv.telemetry_frame,
                        dv.play_highest_btn,
                        dv.download_auto_btn,
                        dv.audition_btn,
                    ],
                    label=f"album_detail_hero@{sz_w}x{sz_h}",
                )
        finally:
            dv.shutdown()
            dv.close()
            dv.deleteLater()

        # Optional real offscreen screenshots export when S07_SHOTS_DIR is set
        shots_env = os.environ.get("S07_SHOTS_DIR", "").strip()
        if shots_env:
            out_screens = Path(shots_env)
            out_screens.mkdir(parents=True, exist_ok=True)
            win.resize(1220, 780)
            for th in STUDIO_THEMES:
                studio_theme.apply(th, app=app)
                win.switch_page("music_player")
                app.processEvents()
                p_shot = out_screens / f"S07_music_player_{th}.png"
                assert win.grab().save(str(p_shot)) and p_shot.stat().st_size > 0
            # Narrow 940x620 captures (player + discover/tracklist + album detail)
            studio_theme.apply("paper", app=app)
            win.resize(940, 620)
            win.switch_page("music_discover")
            page.discover_stack.setCurrentIndex(1)
            app.processEvents()
            p_narrow_tr = out_screens / "S07_narrow_940x620_tracklist_paper.png"
            assert win.grab().save(str(p_narrow_tr)) and p_narrow_tr.stat().st_size > 0

            studio_theme.apply("obsidian", app=app)
            win.switch_page("music_player")
            app.processEvents()
            p_narrow_pl = out_screens / "S07_narrow_940x620_player_obsidian.png"
            assert win.grab().save(str(p_narrow_pl)) and p_narrow_pl.stat().st_size > 0

            dv_shot = MDV.AlbumDetailView()
            dv_shot.set_netdisk_auth_map({"quark": True, "baidu": False})
            dv_shot.set_detail(_sample_album_detail())
            try:
                for th in ("obsidian", "alabaster", "paper"):
                    studio_theme.apply(th, app=app)
                    dv_shot.resize(940, 620)
                    dv_shot.show()
                    app.processEvents()
                    p_dv = out_screens / f"S07_album_detail_940x620_{th}.png"
                    assert dv_shot.grab().save(str(p_dv)) and p_dv.stat().st_size > 0
            finally:
                dv_shot.shutdown()
                dv_shot.close()
                dv_shot.deleteLater()
    finally:
        studio_theme.apply("obsidian", app=app)
        win.shutdown()
        win.close()
        win.deleteLater()
        qt_helpers.flush_deferred_deletes()
