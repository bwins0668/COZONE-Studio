"""大图浏览的常量与纯函数 (从 gui/viewer.py 拆出, v0.43)。

这一层不依赖任何窗口/播放器: 页面编排 (``build_pages`` / ``natural_key``)、几何 (``fit_size``)、
图片解码 (``read_image_fit`` / ``read_image_full``)、视频首帧 (``video_poster``) 与时间格式化
(``fmt_ms``)，以及全部文案/尺寸常量。``viewer.py`` 从这里重新导出这些名字，旧的
``from cozone.gui.viewer import X`` 与测试的 ``viewer.X`` 访问保持不变。
"""
from __future__ import annotations

import itertools
import os
import re
import struct

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QImage, QImageReader

from ..core.library import FILE_KINDS
from ..core.models import PLATFORM_LABELS, Platform
from . import thumbs

PAGE = 200                      # posts per page fetched when the walk reaches the end of the loaded rows
PREFETCH_ROWS = 5               # ... started this many posts before the end
CACHE_MAX = 10                  # decoded pictures kept (current + neighbours)
VIDEO_FRAME_MAX = 1600          # long side of a video's still frame (px)
RESIZE_DELAY_MS = 150           # a bigger window re-decodes the current picture once it stopped changing
FLASH_MS = 4000
MARGIN = 8                      # free border around the picture (logical px)
PANEL_W = 300
DEFAULT_SIZE = (1180, 780)
UI_STATE_FILE = "ui_state.ini"  # same ini as the main window and the library (group "viewer/")
HELP = ("←/→ 切作品 · ↑/↓ 切图片 · Home/End 首尾 · "
        "空格/Enter 播放或暂停 · Shift+←/→ 跳转 5 秒 · M 静音 · F 收藏 · Del 删除 · "
        "Z/双击 原尺寸 · 滚轮切换或缩放 · F11 全屏 · S 幻灯片 · Esc 退出全屏或关闭")
# v0.13: 原尺寸 / 全屏 / 幻灯片
MAX_ZOOM = 8.0                  # the most a picture is enlarged (device px per picture px)
ZOOM_STEP = 1.25                # one wheel notch while zoomed
WHEEL_NOTCH = 120
SLIDE_S = 5                     # 幻灯片: seconds per post (a video plays to its end)
ZOOM_HINT = "原尺寸：拖动查看其他部分，滚轮以鼠标处为中心缩放，Z 或双击回到适应窗口"
ZOOM_TOO_BIG = "这张图片太大，无法按原尺寸显示（已回到适应窗口）"
ZOOM_ONLY_PICTURES = "原尺寸查看只用于图片"
ZOOM_NOT_READY = "图片还在加载，稍后再按 Z"
ZOOM_FAILED = "这张图片无法解码，不能按原尺寸查看"
SLIDE_ON = "幻灯片：每 {n} 秒换下一个作品，视频播完再换（S 停止）"
SLIDE_OFF = "幻灯片已停止"
SLIDE_END = "幻灯片结束：已经是最后一个作品"
FULL_HINT = "全屏：Esc 或 F11 退出"
PLAY_HINT = "视频：按空格或 Enter 播放 / 暂停"
LIVE_HINT = "实况照片：动态部分静音循环播放（空格暂停）"
SYSTEM_PLAY_HINT = "视频：按 Enter 或空格用系统播放器播放"
SYSTEM_LIVE_HINT = "实况照片：按 Enter 或空格用系统播放器播放动态部分"
FAILED_HINT = "按 Enter 或空格用系统播放器播放"
OTHER_HINT = "无法预览此类文件，按 Enter 用系统程序打开"
OPEN_HINT = "按 Enter 用系统程序打开"
BUSY_OP = "正在进行另一项导出或删除，请稍后再试"
LAST_POST = "已经是最后一个作品"
FIRST_POST = "已经是第一个作品"
FALLBACK_FLASH = "程序内无法播放，已用系统播放器打开"
PLAY_DELAY_MS = 150             # a video page starts playing once the user stops on it (fast ←/→ starts nothing)
SEEK_STEP_MS = 5000             # Shift+← / Shift+→
_NUM = re.compile(r"(\d+)")


# ====================================================================== pure helpers
def _label_platform(p: str) -> str:
    try:
        return PLATFORM_LABELS[Platform(p)]
    except ValueError:
        return p


def _fmt_date(d: str) -> str:
    return f"{d[:4]}-{d[4:6]}-{d[6:]}" if len(d) == 8 and d.isdigit() else (d or "—")


def _tags(row: dict) -> list[str]:
    t = row.get("tags") or ""
    return [x for x in t.split(",") if x] if isinstance(t, str) else list(t)


def natural_key(name: str) -> list:
    """``"x_10.jpg"`` sorts after ``"x_2.jpg"``."""
    return [int(t) if t.isdigit() else t.casefold() for t in _NUM.split(name)]


def build_pages(files: list[dict], kind: str | None = None) -> list[dict]:
    """The viewer pages of one post: ``[{"path", "kind", "size", "live"}]`` in natural file order.

    A Live Photo's motion part (a video ``<stem>_live.<ext>`` next to the image ``<stem>.<ext>``) is attached to
    its still (``live``) instead of being a page of its own.  ``kind`` ("image" / "video", the library's 类型
    filter) keeps only those files - with "video" the motion parts are pages again; if the filter leaves
    nothing every file is shown."""
    files = sorted((f for f in files if f.get("path")), key=lambda f: natural_key(os.path.basename(f["path"])))
    stills = {os.path.splitext(f["path"])[0].casefold() for f in files if f.get("kind") == "image"}
    motion: dict[str, str] = {}
    if kind != "video":
        for f in files:
            stem = os.path.splitext(f["path"])[0].casefold()
            if f.get("kind") == "video" and stem.endswith("_live") and stem[:-5] in stills:
                motion[stem[:-5]] = f["path"]
    pages = []
    for f in files:
        stem = os.path.splitext(f["path"])[0].casefold()
        k = f.get("kind") or "other"
        if k == "video" and stem.endswith("_live") and stem[:-5] in motion:
            continue
        if kind in FILE_KINDS and k != kind:
            continue
        pages.append({"path": f["path"], "kind": k, "size": int(f.get("size") or 0),
                      "live": motion.get(stem) if k == "image" else None})
    if not pages and files and kind in ("image", "video"):
        return build_pages(files, None)
    return pages


def fit_size(src: QSize, box: QSize, upscale: bool = False) -> QSize:
    """``src`` scaled to fit into ``box`` keeping the aspect ratio (never below 1 px); a picture that fits
    already keeps its size unless ``upscale``."""
    if not src.isValid() or src.isEmpty() or not box.isValid() or box.isEmpty():
        return QSize(src)
    if not upscale and src.width() <= box.width() and src.height() <= box.height():
        return QSize(src)
    s = src.scaled(box, Qt.KeepAspectRatio)
    return QSize(max(1, s.width()), max(1, s.height()))


_EXIF_HEAD_BYTES = 65536
_EXIF_ROTATED_90_VALUES = frozenset({5, 6, 7, 8})


def _parse_tiff_orientation(data: bytes) -> int | None:
    """Parse EXIF tag 0x0112 (Orientation) from a TIFF header buffer."""
    if len(data) < 8:
        return None
    byte_order = data[:2]
    if byte_order == b"II":
        endian = "<"
    elif byte_order == b"MM":
        endian = ">"
    else:
        return None
    if struct.unpack_from(endian + "H", data, 2)[0] != 42:
        return None
    ifd_off = struct.unpack_from(endian + "I", data, 4)[0]
    if ifd_off < 8 or ifd_off + 2 > len(data):
        return None
    count = struct.unpack_from(endian + "H", data, ifd_off)[0]
    max_entries = (len(data) - ifd_off - 2) // 12
    for idx in range(min(count, max_entries)):
        entry_off = ifd_off + 2 + idx * 12
        tag, typ, val_count = struct.unpack_from(endian + "HHI", data, entry_off)
        if tag != 0x0112 or val_count < 1:
            continue
        if typ == 3:  # SHORT
            return int(struct.unpack_from(endian + "H", data, entry_off + 8)[0])
        if typ == 4:  # LONG
            return int(struct.unpack_from(endian + "I", data, entry_off + 8)[0])
        if typ == 1:  # BYTE
            return int(data[entry_off + 8])
    return None


def _is_exif_rotated_90(path: str) -> bool:
    """Pure-Python EXIF Orientation (tag 0x0112 in {5, 6, 7, 8}) probe reading <= 64 KB.

    Supports JPEG (APP1 ``Exif\\0\\0``), TIFF (``II``/``MM``), and WebP (``EXIF`` RIFF chunk).
    Safe to call from worker threads without touching Qt's ``QImageReader.transformation()`` enum.
    """
    try:
        with open(path, "rb") as fh:
            buf = fh.read(_EXIF_HEAD_BYTES)
    except OSError:
        return False
    n = len(buf)
    if n < 8:
        return False

    # JPEG: walk APP/SOF markers until SOS (0xDA) or EOI (0xD9)
    if buf[:2] == b"\xff\xd8":
        pos = 2
        while pos + 2 <= n:
            if buf[pos] != 0xFF:
                break
            while pos < n and buf[pos] == 0xFF:
                pos += 1
            if pos >= n:
                break
            marker = buf[pos]
            pos += 1
            if marker in (0xD9, 0xDA):
                break
            if marker == 0x01 or 0xD0 <= marker <= 0xD8:
                continue
            if pos + 2 > n:
                break
            seg_len = struct.unpack_from(">H", buf, pos)[0]
            if seg_len < 2:
                break
            seg_data = buf[pos + 2 : pos + seg_len]
            if marker == 0xE1 and seg_data.startswith(b"Exif\x00\x00"):
                orient = _parse_tiff_orientation(seg_data[6:])
                if orient is not None:
                    return orient in _EXIF_ROTATED_90_VALUES
            pos += seg_len
        return False

    # TIFF: little-endian (II\x2a\x00) or big-endian (MM\x00\x2a)
    if buf[:4] in (b"II\x2a\x00", b"MM\x00\x2a"):
        orient = _parse_tiff_orientation(buf)
        return orient in _EXIF_ROTATED_90_VALUES if orient is not None else False

    # WebP: RIFF....WEBP container with EXIF chunk
    if n >= 12 and buf[:4] == b"RIFF" and buf[8:12] == b"WEBP":
        pos = 12
        while pos + 8 <= n:
            fourcc = buf[pos : pos + 4]
            chunk_size = struct.unpack_from("<I", buf, pos + 4)[0]
            chunk_start = pos + 8
            if fourcc == b"EXIF":
                chunk_data = buf[chunk_start : chunk_start + chunk_size]
                tiff = chunk_data[6:] if chunk_data.startswith(b"Exif\x00\x00") else chunk_data
                orient = _parse_tiff_orientation(tiff)
                if orient is not None:
                    return orient in _EXIF_ROTATED_90_VALUES
            pos = chunk_start + chunk_size + (chunk_size & 1)
        return False

    return False


def read_image_fit(path: str, target: QSize) -> tuple[QImage | None, bool, QSize, str]:
    """Decode ``path`` to fit ``target`` (device px).  Returns ``(image or None, native, shown size, error)``:
    ``native`` = decoded at its own size (it fits), ``shown`` = its size as displayed (EXIF orientation applied).

    EXIF orientation is applied by the reader (``setAutoTransform``); a picture bigger than ``target`` is
    decoded straight at the fitting size (``setScaledSize`` - given in the file's own orientation, so a
    rotated portrait photo gets the transposed size), smooth scaling (``setQuality(100)``).  Formats whose
    decoder cannot pre-scale are scaled smoothly afterwards."""
    r = QImageReader(str(path))
    r.setAutoTransform(True)
    r.setQuality(100)
    size = r.size()
    rot = _is_exif_rotated_90(str(path))
    shown = size.transposed() if (rot and size.isValid()) else QSize(size)
    native = True
    if shown.isValid() and not shown.isEmpty() and target.isValid() and not target.isEmpty():
        fit = fit_size(shown, target)
        if fit != shown:
            native = False
            r.setScaledSize(fit.transposed() if rot else fit)
    img = r.read()
    if img.isNull():
        err = r.errorString() or "无法解码"
        return None, False, shown, ("图片太大或已损坏：" + err) if size.isValid() else ("无法读取图片：" + err)
    if not shown.isValid():
        shown = img.size()
        if target.isValid() and (img.width() > target.width() or img.height() > target.height()):
            img = img.scaled(fit_size(img.size(), target), Qt.KeepAspectRatio, Qt.SmoothTransformation)
            native = False
    return img, native, shown, ""


def read_image_full(path: str) -> QImage | None:
    """v0.13 原尺寸: ``path`` decoded at its own size, EXIF orientation applied (a 3072×4096 JPEG: about 150 ms and
    50 MB).  None when it cannot be decoded (also beyond Qt's allocation limit: the viewer goes back to fit and says
    so, ``ViewerDialog._full_done``)."""
    r = QImageReader(str(path))
    r.setAutoTransform(True)
    r.setQuality(100)
    img = r.read()
    return None if img.isNull() else img


_POSTER_SEQ = itertools.count(1)


def video_poster(path: str, long_side: int = VIDEO_FRAME_MAX, ffmpeg: str | None = None) -> QImage | None:
    """One frame of a video, at most ``long_side`` px, through ``thumbs.video_frame`` (the bundled ffmpeg; a
    run can be killed from another thread with ``thumbs.kill_ffmpeg``).  The temporary JPEG (in the thumbnail
    cache folder of the redirected app dir) is removed right away.  None when ffmpeg is missing or fails."""
    tmp = thumbs.cache_dir() / f"viewer.{os.getpid()}.{next(_POSTER_SEQ)}.part.jpg"
    try:
        if not thumbs.video_frame(path, tmp, max(64, int(long_side)), ffmpeg):
            return None
        img = QImage(str(tmp))
        return None if img.isNull() else img
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def fmt_ms(ms: int) -> str:
    s = max(0, int(ms or 0)) // 1000
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"