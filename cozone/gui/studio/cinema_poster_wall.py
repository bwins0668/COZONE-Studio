"""Virtualized 60fps Cinema Poster Wall model, HiDPI pre-scaled cache & custom card painter."""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
import logging
from pathlib import Path
import re
import struct
import time
import unicodedata

from PySide6.QtCore import (
    QAbstractListModel,
    QEvent,
    QModelIndex,
    QPersistentModelIndex,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QRadialGradient,
    QRegion,
)
from PySide6.QtWidgets import (
    QAbstractScrollArea,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListView,
    QMenu,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

from ...core.cinema_metadata import resolve_rating_badge
from ...core.cinema_models import (
    CinemaItem,
    PlayRoute,
    clean_cinema_title,
    detect_quality_badge,
    extract_season,
    extract_year,
    fold_trad_to_simp,
    make_item_key,
)
from .image_cache import BoundedImageDiskCache
from .qt_utils import wcag_contrast, wcag_ensure_contrast, wcag_rel_luminance
from .theme import (
    ACCENT_PRESETS,
    DARK_THEMES,
    TOKENS,
    ensure_wcag_contrast as _theme_ensure_wcag_contrast,
    mono_font,
    relative_luminance as _theme_relative_luminance,
    resolved_tokens,
    studio_theme,
    wcag_contrast_ratio as _theme_wcag_contrast_ratio,
)
from .widgets import _bind_theme_changed

try:
    import shiboken6 as _shiboken6
except ImportError:  # pragma: no cover - PySide6 bundles shiboken6
    _shiboken6 = None

_log = logging.getLogger("cozone.cinema_poster_wall")


def _qt_valid(obj: object) -> bool:
    """Return True when ``obj`` is a live Qt wrapper (or plain Python object)."""
    if obj is None:
        return False
    if _shiboken6 is not None:
        try:
            return bool(_shiboken6.isValid(obj))
        except TypeError:
            return True
    return True


try:
    from .motion import (
        bind_frame_clock as _bind_frame_clock,
        motion_enabled as _motion_enabled,
        paint_console_hover as _motion_paint_console_hover,
        window_frame_clock as _window_frame_clock,
    )
except (ImportError, AttributeError):
    _motion_paint_console_hover = None
    _bind_frame_clock = None
    _motion_enabled = None
    _window_frame_clock = None


def _alpha_composite(fg: QColor, bg: QColor) -> QColor:
    a = max(0.0, min(1.0, fg.alpha() / 255.0))
    return QColor(
        int(round(fg.red() * a + bg.red() * (1.0 - a))),
        int(round(fg.green() * a + bg.green() * (1.0 - a))),
        int(round(fg.blue() * a + bg.blue() * (1.0 - a))),
        255,
    )


def _relative_luminance(col: QColor | str) -> float:
    return wcag_rel_luminance(col, theme_fn=_theme_relative_luminance)


def _wcag_contrast_ratio(fg: QColor | str, bg: QColor | str) -> float:
    c_fg = fg if isinstance(fg, QColor) else QColor(fg)
    c_bg = bg if isinstance(bg, QColor) else QColor(bg)
    eff_bg = c_bg if c_bg.alpha() == 255 else _alpha_composite(c_bg, QColor(255, 255, 255))
    eff_fg = c_fg if c_fg.alpha() == 255 else _alpha_composite(c_fg, eff_bg)
    return wcag_contrast(eff_fg, eff_bg, theme_fn=_theme_wcag_contrast_ratio)


def _ensure_wcag_contrast(
    fg: QColor | str,
    backgrounds: tuple[QColor, ...] | QColor | str,
    *,
    min_ratio: float = 4.5,
) -> QColor:
    """Guarantee ``fg`` achieves >= ``min_ratio`` WCAG contrast against every background in ``backgrounds``."""
    base = QColor(fg)
    base.setAlpha(255)
    raw_bgs = backgrounds if isinstance(backgrounds, tuple) else (backgrounds,)
    bgs = tuple(b if isinstance(b, QColor) else QColor(b) for b in raw_bgs) if raw_bgs else (QColor(0, 0, 0),)
    res = wcag_ensure_contrast(
        base,
        bgs,
        min_ratio=min_ratio,
        want_qcolor=True,
        theme_fn=_theme_ensure_wcag_contrast,
        ratio_fn=_wcag_contrast_ratio,
    )
    out = res if isinstance(res, QColor) else QColor(str(res))
    out.setAlpha(255)
    return out


def _with_alpha(col: QColor, alpha: int) -> QColor:
    out = QColor(col)
    out.setAlpha(max(0, min(255, int(alpha))))
    return out


def _qss_rgba(col: QColor) -> str:
    return f"rgba({col.red()}, {col.green()}, {col.blue()}, {col.alpha()})"


def resolve_poster_wall_palette(theme_name: str | None = None) -> dict[str, QColor]:
    """Build a token-driven palette for poster cards & hero banner with WCAG >= 4.5:1 contrast guarantees."""
    th = str(theme_name or studio_theme.name or "obsidian")
    if th not in TOKENS:
        th = "obsidian"
    is_dark = th in DARK_THEMES
    toks = resolved_tokens(th, studio_theme.accent_key if th == studio_theme.name else "cobalt")
    dark_stage = TOKENS["obsidian"]

    bg = QColor(toks["bg"])
    surface = QColor(toks["surface"])
    card = QColor(toks["card"])
    card2 = QColor(toks["card2"])
    border = QColor(toks["border"])
    border_strong = QColor(toks["border_strong"])
    text = QColor(toks["text"])
    muted = QColor(toks["muted"])
    accent = QColor(toks["accent"])
    accent_fg = QColor(toks["accent_fg"])
    console_rim = QColor(toks["console_rim"])

    worst_poster_bgs = (QColor(0, 0, 0), QColor(255, 255, 255), bg, card2)
    title_fg = _ensure_wcag_contrast(text, (bg, surface, card))
    subtitle_fg = _ensure_wcag_contrast(muted, (bg, surface, card))
    placeholder_fg = _ensure_wcag_contrast(muted, (card2, surface))

    def _pill_fg(fg_col: QColor, pill_bg: QColor) -> QColor:
        return _ensure_wcag_contrast(fg_col, tuple(_alpha_composite(pill_bg, wb) for wb in worst_poster_bgs))

    if is_dark:
        pill_base = surface
        badge_bg = _with_alpha(pill_base, 232)
        badge_fg = _pill_fg(text, badge_bg)
        badge_border = _with_alpha(console_rim, 44)

        rating_bg = _with_alpha(pill_base, 236)
        rating_fg = _pill_fg(text, rating_bg)
        rating_bg_high = _with_alpha(pill_base, 238)
        amber_dark = QColor(ACCENT_PRESETS["amber"]["dark"]["accent"])
        rating_fg_high = _pill_fg(amber_dark, rating_bg_high)

        tag_bg = _with_alpha(pill_base, 228)
        tag_fg = _pill_fg(text, tag_bg)
        tag_border = _with_alpha(console_rim, 36)

        scrim_top = _with_alpha(bg, 0)
        scrim_bot = _with_alpha(bg, 220)
        hover_scrim = _with_alpha(bg, 76)
        play_fill = _with_alpha(surface, 222)
        play_ring = _with_alpha(console_rim, 185)
        play_glyph = _ensure_wcag_contrast(text, (_alpha_composite(play_fill, QColor(255, 255, 255)), play_fill))
        sheen_hi = console_rim
        sheen_mid = text
    else:
        pill_base = card
        badge_bg = _with_alpha(pill_base, 240)
        badge_fg = _pill_fg(text, badge_bg)
        badge_border = _with_alpha(border_strong, 210)

        rating_bg = _with_alpha(pill_base, 242)
        rating_fg = _pill_fg(text, rating_bg)

        warn_surface = QColor(toks["warn_bg"])
        rating_bg_high = _with_alpha(warn_surface, 244)
        amber_light = QColor(ACCENT_PRESETS["amber"]["light"]["accent_pressed"])
        rating_fg_high = _pill_fg(amber_light, rating_bg_high)

        tag_bg = _with_alpha(pill_base, 238)
        tag_fg = _pill_fg(text, tag_bg)
        tag_border = _with_alpha(border_strong, 195)

        scrim_top = _with_alpha(text, 0)
        scrim_bot = _with_alpha(text, 118)
        hover_scrim = _with_alpha(text, 44)
        play_fill = _with_alpha(card, 238)
        play_ring = _with_alpha(border_strong, 225)
        play_glyph = _ensure_wcag_contrast(text, (_alpha_composite(play_fill, QColor(0, 0, 0)), play_fill))
        sheen_hi = console_rim
        sheen_mid = border_strong

    watchlist_bg = _with_alpha(accent, 242)
    watchlist_fg = _pill_fg(accent_fg, watchlist_bg)

    resume_bg = _with_alpha(pill_base, 242 if is_dark else 248)
    resume_fg = _pill_fg(text, resume_bg)
    resume_border = badge_border

    progress_track_bg = QColor(18, 18, 22, 226)
    progress_fill = _pill_fg(QColor(248, 250, 252), progress_track_bg)

    # Panoramic Hero Stage keeps its dark cinema theater canvas across themes so editorial text & artwork pop.
    hero_bg = QColor(toks["surface0"] if is_dark else dark_stage["surface0"])
    hero_title_fg = _ensure_wcag_contrast(QColor(toks["text"] if is_dark else dark_stage["text"]), (hero_bg,))
    hero_desc_fg = _ensure_wcag_contrast(
        QColor(toks["muted"] if is_dark else dark_stage["accent_pressed"]),
        (hero_bg,),
    )
    hero_eyebrow_raw = QColor(toks["accent"] if is_dark else dark_stage["accent"])
    hero_eyebrow_fg = _ensure_wcag_contrast(hero_eyebrow_raw, (hero_bg,))
    hero_play_bg = QColor(dark_stage["accent_hover"])
    hero_play_fg = _ensure_wcag_contrast(QColor(dark_stage["accent_fg"]), (hero_play_bg,))
    hero_play_hover = QColor(dark_stage["ok"])
    hero_play_pressed = QColor(dark_stage["accent_pressed"])
    hero_wl_bg = _with_alpha(QColor(dark_stage["card2"]), 205)
    hero_wl_hover = _with_alpha(QColor(dark_stage["accent_hover"]), 36)
    hero_wl_fg = _ensure_wcag_contrast(QColor(dark_stage["text"]), (_alpha_composite(hero_wl_bg, hero_bg), hero_bg))
    hero_wl_border = _with_alpha(QColor(dark_stage["accent_hover"]), 64)
    hero_nav_bg = _with_alpha(QColor(dark_stage["card"]), 212)
    hero_nav_fg = _ensure_wcag_contrast(QColor(dark_stage["ok"]), (_alpha_composite(hero_nav_bg, hero_bg), hero_bg))
    hero_nav_border = _with_alpha(QColor(dark_stage["accent_hover"]), 54)
    hero_spot = QColor(dark_stage["accent_hover"])
    hero_dot_inactive = _with_alpha(QColor(dark_stage["accent_hover"]), 72)

    return {
        "bg": bg,
        "surface": surface,
        "card": card,
        "card2": card2,
        "border": border,
        "border_strong": border_strong,
        "console_rim": console_rim,
        "title_fg": title_fg,
        "subtitle_fg": subtitle_fg,
        "placeholder_fg": placeholder_fg,
        "badge_bg": badge_bg,
        "badge_fg": badge_fg,
        "badge_border": badge_border,
        "rating_bg": rating_bg,
        "rating_fg": rating_fg,
        "rating_bg_high": rating_bg_high,
        "rating_fg_high": rating_fg_high,
        "watchlist_bg": watchlist_bg,
        "watchlist_fg": watchlist_fg,
        "resume_bg": resume_bg,
        "resume_fg": resume_fg,
        "resume_border": resume_border,
        "progress_track_bg": progress_track_bg,
        "progress_fill": progress_fill,
        "tag_bg": tag_bg,
        "tag_fg": tag_fg,
        "tag_border": tag_border,
        "scrim_top": scrim_top,
        "scrim_bot": scrim_bot,
        "hover_scrim": hover_scrim,
        "play_fill": play_fill,
        "play_ring": play_ring,
        "play_glyph": play_glyph,
        "sheen_hi": sheen_hi,
        "sheen_mid": sheen_mid,
        "hero_bg": hero_bg,
        "hero_title_fg": hero_title_fg,
        "hero_desc_fg": hero_desc_fg,
        "hero_eyebrow_fg": hero_eyebrow_fg,
        "hero_play_bg": hero_play_bg,
        "hero_play_fg": hero_play_fg,
        "hero_play_hover": hero_play_hover,
        "hero_play_pressed": hero_play_pressed,
        "hero_wl_bg": hero_wl_bg,
        "hero_wl_hover": hero_wl_hover,
        "hero_wl_fg": hero_wl_fg,
        "hero_wl_border": hero_wl_border,
        "hero_nav_bg": hero_nav_bg,
        "hero_nav_fg": hero_nav_fg,
        "hero_nav_border": hero_nav_border,
        "hero_spot": hero_spot,
        "hero_dot_inactive": hero_dot_inactive,
    }


def _is_valid_png_bytes(data: bytes) -> bool:
    if len(data) < 33 or not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return False
    if data[12:16] != b"IHDR":
        return False
    ihdr_len = struct.unpack(">I", data[8:12])[0]
    if ihdr_len < 13 or 8 + 12 + ihdr_len > len(data):
        return False
    width, height = struct.unpack(">II", data[16:24])
    if not (1 <= width <= 32768 and 1 <= height <= 32768):
        return False
    pos = 8
    saw_iend = False
    while pos + 12 <= len(data):
        clen = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        next_pos = pos + 12 + clen
        if next_pos > len(data):
            return False
        if ctype == b"IEND":
            saw_iend = True
            break
        pos = next_pos
    return saw_iend


def _is_valid_jpeg_bytes(data: bytes) -> bool:
    if len(data) < 16 or not data.startswith(b"\xff\xd8\xff"):
        return False
    if not (0xC0 <= data[3] <= 0xFE):
        return False
    trimmed = data.rstrip(b"\x00 \t\r\n")
    return len(trimmed) >= 16 and trimmed.endswith(b"\xff\xd9")


def _is_valid_gif_bytes(data: bytes) -> bool:
    if len(data) < 14 or data[:6] not in (b"GIF87a", b"GIF89a"):
        return False
    width, height = struct.unpack("<HH", data[6:10])
    if width == 0 or height == 0:
        return False
    trimmed = data.rstrip(b"\x00")
    return len(trimmed) >= 14 and trimmed.endswith(b"\x3b")


def _is_valid_webp_bytes(data: bytes) -> bool:
    if len(data) < 20 or not data.startswith(b"RIFF") or data[8:12] != b"WEBP":
        return False
    riff_size = struct.unpack("<I", data[4:8])[0]
    if riff_size < 12 or len(data) < riff_size + 8:
        return False
    return data[12:16] in (b"VP8 ", b"VP8L", b"VP8X")


def _is_valid_bmp_bytes(data: bytes) -> bool:
    if len(data) < 26 or not data.startswith(b"BM"):
        return False
    bf_size = struct.unpack("<I", data[2:6])[0]
    if bf_size < 26 or len(data) < bf_size:
        return False
    dib_size = struct.unpack("<I", data[14:18])[0]
    if dib_size >= 40 and len(data) >= 26:
        width, height = struct.unpack("<ii", data[18:26])
        return width != 0 and height != 0
    return True


def _is_valid_isobmff_image_bytes(data: bytes) -> bool:
    if len(data) < 24 or data[4:8] != b"ftyp":
        return False
    box_size = struct.unpack(">I", data[0:4])[0]
    if box_size < 16 or box_size > len(data):
        return False
    brands_blob = data[8:box_size]
    valid_brands = (b"avif", b"avis", b"mif1", b"msf1", b"heic", b"heix")
    if not any(b in brands_blob for b in valid_brands):
        return False
    return b"mdat" in data[box_size:]


def is_valid_cover_image_bytes(raw_bytes: bytes) -> bool:
    """Validate magic bytes, structural headers & completeness so HTML errors or truncated payloads never cache."""
    if not raw_bytes or not isinstance(raw_bytes, (bytes, bytearray, memoryview)):
        return False
    data = bytes(raw_bytes)
    if len(data) < 12:
        return False
    head_stripped = data[:64].lstrip(b" \t\r\n\xef\xbb\xbf")
    if not head_stripped or head_stripped[:1] in (b"<", b"{", b"["):
        return False
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return _is_valid_png_bytes(data)
    if data.startswith(b"\xff\xd8\xff"):
        return _is_valid_jpeg_bytes(data)
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return _is_valid_gif_bytes(data)
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return _is_valid_webp_bytes(data)
    if data.startswith(b"BM"):
        return _is_valid_bmp_bytes(data)
    if data[4:8] == b"ftyp":
        return _is_valid_isobmff_image_bytes(data)
    return False


_PALETTE_MEMO: tuple[str, str, dict[str, QColor]] | None = None


def _cached_poster_wall_palette(theme_name: str | None = None) -> dict[str, QColor]:
    """O(1) memoized lookup for the active theme's poster-wall palette (zero WCAG loops in paint)."""
    global _PALETTE_MEMO
    th = str(theme_name or studio_theme.name or "obsidian")
    acc = studio_theme.accent_key if th == studio_theme.name else "cobalt"
    cached = _PALETTE_MEMO
    if cached is not None and cached[0] == th and cached[1] == acc:
        return cached[2]
    pal = resolve_poster_wall_palette(th)
    _PALETTE_MEMO = (th, acc, pal)
    return pal


def _paint_console_hover(
    painter: QPainter,
    rect: QRectF,
    hover_t: float,
    cursor_pos: QPointF | None = None,
    *,
    pressed: bool = False,
    focused: bool = False,
    radius: float = 12.0,
    palette: dict[str, QColor] | None = None,
) -> None:
    """Delegate to motion.paint_console_hover when available, else render matching 1.5px specular rim + 6% sheen."""
    fn = _motion_paint_console_hover
    if fn is None:
        try:
            from . import motion as _motion_mod
            fn = getattr(_motion_mod, "paint_console_hover", None)
        except (ImportError, AttributeError):
            fn = None
    if callable(fn):
        try:
            fn(painter, rect, hover_t, cursor_pos, pressed=pressed, focused=focused, radius=radius)
            return
        except (RuntimeError, TypeError, ValueError) as exc:
            _log.debug("paint_console_hover delegate fallback: %s", exc)

    t = max(0.0, min(1.0, float(hover_t)))
    if t <= 0.01 and not focused:
        return
    painter.save()
    painter.setRenderHints(
        QPainter.Antialiasing | QPainter.SmoothPixmapTransform | QPainter.TextAntialiasing,
        True,
    )
    path = QPainterPath()
    path.addRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)

    # 6% alpha cursor-tracking radial spotlight sheen inside card
    pal = palette if palette is not None else _cached_poster_wall_palette()
    if t > 0.01:
        painter.save()
        painter.setClipPath(path)
        cx = cursor_pos.x() if cursor_pos is not None else rect.center().x()
        cy = cursor_pos.y() if cursor_pos is not None else (rect.top() + rect.height() * 0.28)
        rad = max(rect.width(), rect.height()) * 0.72
        rg = QRadialGradient(QPointF(cx, cy), rad)
        rg.setColorAt(0.0, _with_alpha(pal["sheen_hi"], int(round(16 * t))))
        rg.setColorAt(0.55, _with_alpha(pal["sheen_mid"], int(round(10 * t))))
        rg.setColorAt(1.0, _with_alpha(pal["sheen_hi"], 0))
        painter.fillRect(rect, rg)
        painter.restore()

    # 1.0px crisp specular rim using neutral Studio console_rim token
    rim_base = studio_theme.color("console_rim")
    rim_grad = QLinearGradient(rect.topLeft(), rect.bottomLeft())
    rim_top = QColor(rim_base)
    rim_top.setAlpha(int(round(88 * max(t, 0.6 if focused else 0.0))))
    rim_mid = QColor(rim_base)
    rim_mid.setAlpha(int(round(46 * max(t, 0.75 if focused else 0.0))))
    rim_bot = QColor(rim_base)
    rim_bot.setAlpha(int(round(20 * t)))
    rim_grad.setColorAt(0.0, rim_top)
    rim_grad.setColorAt(0.5, rim_mid)
    rim_grad.setColorAt(1.0, rim_bot)
    painter.setBrush(Qt.NoBrush)
    painter.setPen(QPen(rim_grad, 1.0))
    painter.drawPath(path)

    if focused:
        focus_col = QColor(rim_base)
        focus_col.setAlpha(225 if studio_theme.is_dark else 210)
        painter.setPen(QPen(focus_col, 2.0))
        painter.drawPath(path)
    painter.restore()

_POSTER_H = 232
_CARD_W = 180
_CARD_H = 294
_POSTER_DRAW_W = _CARD_W - 12
_POSTER_DRAW_H = _POSTER_H
_MAX_POSTER_DISK_BYTES = 150 * 1024 * 1024

_EXTRA_T2S_TABLE = str.maketrans(
    "慶體盜間電際復聯紀傳說戰華粵臺萬歲漢點畫邊離錯難驚駭謎偵賊獄審醫護衛軍團艦槍彈島峽嶺塵霧陰陽晝舊歡淚願憶傷殘絕斷續環節獎賞買賣貧貴賢賭賽贏輸轉輪輕載遠運過還這連選遺鄉鄰釋鎮鎖鏡鐘關閣聞閱陸陳隨隱雖雜雞露靜響頁頂項順須預領頭頻題顏顛類顧顯飯飲飾飽養餘館馳驅駁駐駕駛騎騙騷驟驛髮鬧鬱魔魯鮮鯨鳳鳴鴉鴨鴻鵝鶴鷹鹽麗麥麵黎黨齊齒齡龜後發裏裡眾當盡儘幹乾與專業叢絲兩嚴喪個豐臨為舉麼義烏喬習書亂於虧亞產畝億僅從倉儀們價優會傘偉倫偽側僑傑備傢傭傾債儲兒兌蘭興茲獸內岡冊寫農馮沖決況凍淨淒涼淩減湊凜幾憑凱鑿劃劉則剛創刪別劑勸辦務勵勁勞勢勳勻匯區協單盧卻廠廳厲壓厭廁廂廈廚廣莊廢廟棄張彌彎歸徹徵徑應懷態懇惡惱悶慘懲懶懼戶執擴掃揚擾撫拋搶報擔擬擁擇擋擠揮損搖搜擺攤敵數斂斃晉暈暢暫曆曉朧術權條楊構標樹橋檢檔欄櫻歐毀畢氣湯溝溫滄漲漸漿潔潛潤澤濃濟濤濫濱災煙煩熱燈燒營爍爺爾牆牘牽犧狀猶獵獻現瑪瓊療癡皚盤監睜瞞矚矯礦碼磚確礙禮禍禎禪種稱穩窮竊競筆築簡籌簽籃籠糧約級純紙紛納紐組細經給統綁維綿緊編緩緯練縛縣縫縮縱績織繞繪繼羅罰罷翹聰職肅勝腳脫臉臘騰艱艷榮藥萊葉蓋蓮蒼蘇薩處虛蟲衝裝補複襲規覽覺觀觸計訂訊討訓託訛訪設許訴診註証評詞詢試詩話該詳誤誰課調談請論講謝證識譜警譯議讀讓讚貞負財貢貨貫責費貼貿賀資賈賓質賴賺贊贈趕趙趨跡躍軌軒軟軸較輔輛輩輝輯轟辭辯達違遙遜適邁鄧鄭針釣銅銘銳銷鋒錢錦錫鍋鍵鍾鏈鑒閃閉閑闊闡陣階隻",
    "庆体盗间电际复联纪传说战华粤台万岁汉点画边离错难惊骇谜侦贼狱审医护卫军团舰枪弹岛峡岭尘雾阴阳昼旧欢泪愿忆伤残绝断续环节奖赏买卖贫贵贤赌赛赢输转轮轻载远运过还这连选遗乡邻释镇锁镜钟关阁闻阅陆陈随隐虽杂鸡露静响页顶项顺须预领头频题颜颠类顾显饭饮饰饱养余馆驰驱驳驻驾驶骑骗骚骤驿发闹郁魔鲁鲜鲸凤鸣鸦鸭鸿鹅鹤鹰盐丽麦面黎党齐齿龄龟后发里里众当尽尽干干与专业丛丝两严丧个丰临为举么义乌乔习书乱于亏亚产亩亿仅从仓仪们价优会伞伟伦伪侧侨杰备家佣倾债储儿兑兰兴兹兽内冈册写农冯冲决况冻净凄凉凌减凑凛几凭凯凿划刘则刚创删别剂劝办务励劲劳势勋匀汇区协单卢却厂厅厉压厌厕厢厦厨广庄废庙弃张弥弯归彻征径应怀态恳恶恼闷惨惩懒惧户执扩扫扬扰抚抛抢报担拟拥择挡挤挥损摇搜摆摊敌数敛毙晋晕畅暂历晓胧术权条杨构标树桥检档栏樱欧毁毕气汤沟温沧涨渐浆洁潜润泽浓济涛滥滨灾烟烦热灯烧营烁爷尔墙牍牵牺状犹猎献现玛琼疗痴皑盘监睁瞒瞩矫矿码砖确碍礼祸祯禅种称稳穷窃竞笔筑简筹签篮笼粮约级纯纸纷纳纽组细经给统绑维绵紧编缓纬练缚县缝缩纵绩织绕绘继罗罚罢翘聪职肃胜脚脱脸腊腾艰艳荣药莱叶盖莲苍苏萨处虚虫冲装补复袭规览觉观触计订讯讨训托讹访设许诉诊注证评词询试诗话该详误谁课调谈请论讲谢证识谱警译议读让赞贞负财贡货贯责费贴贸贺资贾宾质赖赚赞赠赶赵趋迹跃轨轩软轴较辅辆辈辉辑轰辞辩达违遥逊适迈邓郑针钓铜铭锐销锋钱锦锡锅键钟链鉴闪闭闲阔阐阵阶只",
)
_SEARCH_SEASON_STRIP_RE = re.compile(
    r"(?:第\s*[一二三四五六七八九十\d]{1,2}\s*[季部]|season\s*\d{1,2}|\bs0?\d{1,2}\b)",
    re.I,
)
_SEARCH_STRIP_TAG_RE = re.compile(
    r"(?:[\(（\[【].*?[\)）\]】]|(?:2160|1080|720|480)[pi]|4k|uhd|hdr10?\+?|imax|"
    r"web[\s\-_.]?dl|webrip|blu[\s\-_.]?ray|bdrip|hdrip|remux|h\.?26[45]|hevc|x26[45]|"
    r"aac|atmos|hd|bd|tc|ts|cam|国语|粤语|中字|中英双字|双语|字幕|未删减版?|完整版|"
    r"加长版|导演剪辑版|修复版|高清|蓝光|超清|抢先版|正片|全集|独播)",
    re.I,
)
_SEARCH_TRAIL_YEAR_RE = re.compile(r"(?:^|\s)(?:19|20)\d{2}\s*$")
_SEARCH_NON_WORD_RE = re.compile(r"[^\w\u4e00-\u9fff]+")
_SERIES_REMARKS_RE = re.compile(r"(?:更新至第?\s*\d+\s*[集话話期]|全\s*\d+\s*[集话話期]|共\s*\d+\s*[集话話期])")

_MEDIA_TYPE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("short_drama", ("短剧", "爽剧", "微短剧", "女频", "男频")),
    ("anime", ("动漫", "动画", "番剧", "日漫", "国漫", "里番", "anime")),
    ("documentary", ("纪录片", "记录片", "纪录", "人文", "探索", "documentary")),
    ("variety", ("综艺", "真人秀", "脱口秀", "晚会", "演唱会", "variety")),
    ("sports", ("体育", "赛事", "足球", "篮球", "nba", "英超", "欧冠", "sports")),
    ("tv", ("连续剧", "电视剧", "剧集", "国产剧", "大陆剧", "欧美剧", "美剧", "日剧", "韩剧", "港剧", "台剧", "泰剧", "海外剧", "港台剧", "日韩剧", "剧", "series", "tv")),
    ("movie", ("电影", "动作片", "科幻片", "喜剧片", "剧情片", "爱情片", "恐怖片", "战争片", "悬疑片", "犯罪片", "奇幻片", "冒险片", "惊悚片", "灾难片", "武侠片", "古装片", "理论片", "伦理片", "movie", "film")),
)


def normalize_cinema_search_title(title: str) -> str:
    """Normalize a cinema title for cross-source deduplication (NFKC, T2S, tag-strip, season-preserving)."""
    raw = unicodedata.normalize("NFKC", str(title or "")).strip()
    if not raw:
        return ""
    folded = fold_trad_to_simp(raw).translate(_EXTRA_T2S_TABLE)
    season = extract_season(folded)
    cleaned = clean_cinema_title(folded)
    base = _SEARCH_SEASON_STRIP_RE.sub(" ", cleaned) if season > 0 else cleaned
    base = _SEARCH_STRIP_TAG_RE.sub(" ", base)
    base = _SEARCH_TRAIL_YEAR_RE.sub("", base).strip()
    norm = _SEARCH_NON_WORD_RE.sub("", base).lower().strip()
    if not norm:
        norm = _SEARCH_NON_WORD_RE.sub("", cleaned).lower().strip()
    if not norm:
        return ""
    return f"{norm}:s{season}" if season > 0 else norm


def normalize_cinema_media_type(item: CinemaItem) -> str:
    """Classify a CinemaItem into a canonical media bucket (movie/tv/anime/variety/documentary/sports/short_drama)."""
    cat = unicodedata.normalize("NFKC", str(getattr(item, "category", "") or "")).strip().lower()
    cat = fold_trad_to_simp(cat).translate(_EXTRA_T2S_TABLE)
    remarks = unicodedata.normalize("NFKC", str(getattr(item, "remarks", "") or "")).strip().lower()
    title = unicodedata.normalize("NFKC", str(getattr(item, "title", "") or "")).strip().lower()
    if cat:
        for bucket, kws in _MEDIA_TYPE_RULES:
            if any(k in cat for k in kws):
                return bucket
    if any(k in f"{title} {remarks}" for k in ("短剧", "爽剧", "微短剧")):
        return "short_drama"
    max_eps = max((len(rt.episodes) for rt in getattr(item, "routes", ()) or ()), default=0)
    if max_eps > 1 or _SERIES_REMARKS_RE.search(remarks):
        return "tv"
    if max_eps == 1:
        return "movie"
    return ""


def cinema_search_group_key(item: CinemaItem) -> tuple[str, str, str]:
    """Return canonical ``(norm_title, norm_year, norm_media_type)`` aggregation identity for ``item``."""
    norm_title = normalize_cinema_search_title(item.title)
    if not norm_title:
        norm_title = str(item.key or item.vod_id or "").strip().lower()
    norm_year = extract_year(item.year) or extract_year(item.title)
    norm_type = normalize_cinema_media_type(item)
    return (norm_title, norm_year, norm_type)


def _route_latency_sort_key(rt: PlayRoute, idx: int) -> tuple[int, int, int, int, int, int]:
    lat = int(getattr(rt, "latency_ms", 0) or 0)
    lat_tier = 0 if lat > 0 else 1
    sort_lat = lat if lat > 0 else 999_999
    has_m3u8 = 1 if any(".m3u8" in ep.url.lower() for ep in rt.episodes[:3]) else 0
    q_rank, _ = detect_quality_badge(f"{rt.quality} {rt.name} {rt.episodes[0].name if rt.episodes else ''}")
    return (lat_tier, sort_lat, -has_m3u8, -q_rank, -len(rt.episodes), idx)


def _sort_routes_fastest_first(routes: tuple[PlayRoute, ...]) -> tuple[PlayRoute, ...]:
    if len(routes) <= 1 or not any(int(getattr(rt, "latency_ms", 0) or 0) > 0 for rt in routes):
        return routes
    ranked = sorted(enumerate(routes), key=lambda pair: _route_latency_sort_key(pair[1], pair[0]))
    return tuple(rt for _i, rt in ranked)


def _choose_cleaner_display_title(cur_title: str, cand_title: str) -> str:
    a = str(cur_title or "").strip()
    b = str(cand_title or "").strip()
    if not a:
        return b
    if not b:
        return a

    def _noise_score(t: str) -> tuple[int, int, int, int]:
        cleaned = clean_cinema_title(t)
        stripped = _SEARCH_STRIP_TAG_RE.sub("", cleaned).strip()
        extra = abs(len(t) - len(stripped))
        has_brackets = 1 if any(ch in t for ch in "《》[]【】()") else 0
        has_non_nfkc = 1 if unicodedata.normalize("NFKC", t) != t else 0
        has_trad = 1 if fold_trad_to_simp(t).translate(_EXTRA_T2S_TABLE) != t else 0
        return (has_brackets, extra, has_non_nfkc, has_trad)

    return b if _noise_score(b) < _noise_score(a) else a


def _hydrate_route_latencies(
    item: CinemaItem,
    source_latencies: dict[str, int] | None = None,
) -> CinemaItem:
    if not source_latencies or not item.routes:
        return item
    changed = False
    new_routes: list[PlayRoute] = []
    for rt in item.routes:
        lat = int(getattr(rt, "latency_ms", 0) or 0)
        if lat <= 0 and rt.source_id in source_latencies:
            cand = int(source_latencies.get(rt.source_id) or 0)
            if cand > 0:
                rt = replace(rt, latency_ms=cand)
                changed = True
        new_routes.append(rt)
    return replace(item, routes=tuple(new_routes)) if changed else item


def _combine_item_routes(
    existing_routes: tuple[PlayRoute, ...],
    incoming_routes: tuple[PlayRoute, ...],
) -> tuple[tuple[PlayRoute, ...], bool]:
    """Attach all distinct alternate source lines and upgrade latency on duplicate URL sets."""
    out: list[PlayRoute] = [rt for rt in existing_routes if rt.episodes]
    changed = len(out) != len(existing_routes)
    url_sig_to_idx: dict[tuple[str, ...], int] = {}
    seen_urls: set[str] = set()
    for idx, rt in enumerate(out):
        sig = tuple(ep.url for ep in rt.episodes if ep.url)
        if sig and sig not in url_sig_to_idx:
            url_sig_to_idx[sig] = idx
        seen_urls.update(sig)

    for rt in incoming_routes:
        if not rt.episodes:
            continue
        sig = tuple(ep.url for ep in rt.episodes if ep.url)
        if not sig:
            continue
        dup_idx = url_sig_to_idx.get(sig)
        if dup_idx is not None:
            cur_rt = out[dup_idx]
            cur_lat = int(getattr(cur_rt, "latency_ms", 0) or 0)
            new_lat = int(getattr(rt, "latency_ms", 0) or 0)
            if new_lat > 0 and (cur_lat <= 0 or new_lat < cur_lat):
                out[dup_idx] = replace(
                    cur_rt,
                    latency_ms=new_lat,
                    quality=cur_rt.quality or rt.quality,
                )
                changed = True
            elif not cur_rt.quality and rt.quality:
                out[dup_idx] = replace(cur_rt, quality=rt.quality)
                changed = True
            continue
        has_new_url = any(u not in seen_urls for u in sig)
        if has_new_url or not any((r.source_id, r.name) == (rt.source_id, rt.name) for r in out):
            url_sig_to_idx[sig] = len(out)
            out.append(rt)
            seen_urls.update(sig)
            changed = True

    ordered = _sort_routes_fastest_first(tuple(out))
    if ordered != existing_routes:
        changed = True
    return ordered, changed


def aggregate_cinema_search_results(
    items: Sequence[CinemaItem],
    *,
    source_latencies: dict[str, int] | None = None,
) -> list[CinemaItem]:
    """Collapse duplicate cross-source search hits sharing normalized ``(title, year/media_type)``.

    Merges all alternate MacCMS source lines onto one primary poster card sorted fastest-latency-first,
    reconciling sources with omitted year/media_type when an unambiguous concrete group exists.
    """
    raw_entries: list[tuple[int, CinemaItem, tuple[str, str, str]]] = []
    for idx, raw_it in enumerate(items):
        if raw_it is None or raw_it.key == "__skeleton__":
            continue
        it = _hydrate_route_latencies(raw_it, source_latencies)
        if it.routes:
            sorted_rts = _sort_routes_fastest_first(it.routes)
            if sorted_rts != it.routes:
                it = replace(it, routes=sorted_rts)
        gkey = cinema_search_group_key(it)
        if not gkey[0]:
            continue
        raw_entries.append((idx, it, gkey))

    if not raw_entries:
        return []

    grouped: dict[tuple[str, str, str], tuple[int, CinemaItem]] = {}
    for order_idx, it, gkey in raw_entries:
        cur = grouped.get(gkey)
        if cur is None:
            canon_key = it.key or make_item_key(it.title, it.year, it.vod_id or it.detail_url)
            grouped[gkey] = (order_idx, replace(it, key=canon_key) if canon_key != it.key else it)
        else:
            prev_ord, prev_it = cur
            merged_it, _ = merge_poster_card_item(prev_it, it, prefer_clean_title=True)
            grouped[gkey] = (min(prev_ord, order_idx), merged_it)

    # Reconcile partial keys (missing year or media_type) into an unambiguous more-specific group with same title
    keys_by_specificity = sorted(
        grouped.keys(),
        key=lambda k: ((1 if k[1] else 0) + (1 if k[2] else 0)),
    )
    for gkey in keys_by_specificity:
        if gkey not in grouped:
            continue
        nt, ny, nm = gkey
        if ny and nm:
            continue
        spec = (1 if ny else 0) + (1 if nm else 0)
        candidates = [
            other
            for other in grouped
            if other != gkey
            and other[0] == nt
            and ((1 if other[1] else 0) + (1 if other[2] else 0)) > spec
            and (not ny or not other[1] or other[1] == ny)
            and (not nm or not other[2] or other[2] == nm)
        ]
        if len(candidates) == 1:
            target_key = candidates[0]
            src_ord, src_it = grouped.pop(gkey)
            dst_ord, dst_it = grouped[target_key]
            merged_it, _ = merge_poster_card_item(dst_it, src_it, prefer_clean_title=True)
            grouped[target_key] = (min(dst_ord, src_ord), merged_it)

    ordered_groups = sorted(grouped.items(), key=lambda pair: pair[1][0])
    used_keys: set[str] = set()
    result: list[CinemaItem] = []
    for gkey, (_ord, it) in ordered_groups:
        if it.routes:
            sorted_rts = _sort_routes_fastest_first(it.routes)
            if sorted_rts != it.routes:
                it = replace(it, routes=sorted_rts)
            fastest = it.routes[0]
            if int(getattr(fastest, "latency_ms", 0) or 0) > 0 and fastest.source_id:
                it = replace(
                    it,
                    source_id=fastest.source_id,
                    source_name=fastest.source_name or it.source_name,
                )
        if not it.key or it.key in used_keys:
            nt, ny, nm = gkey
            suffix = "|".join(part for part in (ny, nm) if part)
            disamb = f"{nt}|{suffix}" if suffix else nt
            if disamb in used_keys:
                disamb = f"{disamb}|{len(used_keys)}"
            it = replace(it, key=disamb)
        used_keys.add(it.key)
        result.append(it)
    return result


def format_poster_source_latency_badge(it: CinemaItem) -> str:
    """Format compact cross-source count & fastest-latency corner badge (e.g. ``5源 · 180ms``)."""
    playable_routes = [rt for rt in it.routes if rt.episodes]
    if not playable_routes:
        return ""
    source_ids = {
        (rt.source_id or rt.source_name or rt.name).strip()
        for rt in playable_routes
        if (rt.source_id or rt.source_name or rt.name).strip()
    }
    src_cnt = len(source_ids) or len(playable_routes)
    fastest_ms = min(
        (int(rt.latency_ms) for rt in playable_routes if int(getattr(rt, "latency_ms", 0) or 0) > 0),
        default=0,
    )
    if fastest_ms > 0:
        return f"{src_cnt}源 · {fastest_ms}ms"
    return f"{src_cnt}源"


def format_poster_route_badge(it: CinemaItem) -> str:
    """Format the top-left poster corner badge (``5源 · 180ms`` when latency-measured, else ``4K · 6条线路``)."""
    if it.playable and it.routes:
        playable_routes = [rt for rt in it.routes if rt.episodes]
        fastest_ms = min(
            (int(rt.latency_ms) for rt in playable_routes if int(getattr(rt, "latency_ms", 0) or 0) > 0),
            default=0,
        )
        if fastest_ms > 0:
            return format_poster_source_latency_badge(it)
        route_cnt = len(it.routes)
        route_txt = f"{route_cnt}条线路"
        best_rank = -1
        best_q = ""
        for rt in it.routes:
            q_cand = str(rt.quality or "").strip()
            if not q_cand:
                continue
            q_rank, q_norm = detect_quality_badge(q_cand)
            lbl = q_norm or q_cand
            if q_rank > best_rank:
                best_rank = q_rank
                best_q = lbl
        if best_q:
            return f"{best_q} · {route_txt}"
        return route_txt
    return (it.category or it.remarks or "影视")[:10]


def _norm_badge_token(text: str) -> str:
    return "".join(str(text or "").strip().lower().split())


def format_poster_bottom_tag(it: CinemaItem, top_badge_txt: str | None = None) -> str:
    """Format the bottom-right poster corner pill without repeating ``top_badge_txt`` (e.g. duplicate ``电影``)."""
    top_raw = format_poster_route_badge(it) if top_badge_txt is None else str(top_badge_txt or "")
    top_norm = _norm_badge_token(top_raw)
    top_parts = {
        tok
        for seg in re.split(r"[·/|]+", top_raw)
        if (tok := _norm_badge_token(seg))
    }
    _, top_qual = detect_quality_badge(top_raw)
    top_qual_norm = _norm_badge_token(top_qual)

    def _overlaps_top(val: str) -> bool:
        vn = _norm_badge_token(val)
        if not vn:
            return True
        if not top_norm:
            return False
        if vn == top_norm or vn in top_parts or vn in top_norm:
            return True
        if len(top_norm) >= 8 and vn.startswith(top_norm):
            return True
        return False

    year = str(getattr(it, "year", "") or "").strip()
    category = str(getattr(it, "category", "") or "").strip()
    remarks = str(getattr(it, "remarks", "") or "").strip()
    area_raw = str(getattr(it, "area", "") or "").strip()
    area = re.split(r"[/,，、|]+", area_raw, maxsplit=1)[0].strip() if area_raw else ""
    _, qual = detect_quality_badge(remarks)
    if top_qual_norm and _norm_badge_token(qual) == top_qual_norm:
        qual = ""

    cat_overlaps = bool(category) and _overlaps_top(category)

    parts: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        clean = str(val or "").strip()
        if not clean or len(parts) >= 2 or _overlaps_top(clean):
            return
        norm = _norm_badge_token(clean)
        if not norm or norm in seen:
            return
        seen.add(norm)
        parts.append(clean)

    if year:
        _add(year)
    if category and not cat_overlaps:
        _add(category)
    else:
        for alt in (qual, area):
            _add(alt)

    if not parts:
        for fallback in (qual, area):
            _add(fallback)

    tag_txt = " · ".join(parts)[:14].strip(" ·")
    if not tag_txt or _overlaps_top(tag_txt):
        return ""
    return tag_txt


def format_resume_badge(episode_name: str, position_ms: int, duration_ms: int) -> tuple[str, int]:
    """Format resume progress text & clamped percentage (e.g. ``('第03集 · 已看 64%', 64)``)."""
    pos = max(0, int(position_ms or 0))
    dur = max(0, int(duration_ms or 0))
    if pos <= 0 and dur <= 0:
        return "", 0
    if dur > 0 and pos > 0:
        pct = max(1, min(100, int(round(pos * 100.0 / dur))))
    elif pos > 0:
        pct = 1
    else:
        return "", 0
    ep = str(episode_name or "").strip()
    if ep:
        return f"{ep} · 已看 {pct}%", pct
    return f"已看 {pct}%", pct


def merge_poster_card_item(
    existing: CinemaItem,
    incoming: CinemaItem,
    *,
    prefer_clean_title: bool = False,
) -> tuple[CinemaItem, bool]:
    """Merge newly streamed routes & metadata into an existing poster card item without resetting identity."""
    all_routes, routes_changed = _combine_item_routes(existing.routes, incoming.routes)
    dl_links = tuple(dict.fromkeys((*existing.download_links, *incoming.download_links)))
    new_title = (
        _choose_cleaner_display_title(existing.title, incoming.title)
        if prefer_clean_title
        else existing.title
    )
    new_poster = existing.poster_url or incoming.poster_url
    new_year = existing.year or incoming.year
    new_area = existing.area or incoming.area
    new_cat = existing.category or incoming.category
    new_remarks = existing.remarks or incoming.remarks
    new_actor = existing.actor or incoming.actor
    new_director = existing.director or incoming.director
    new_summary = existing.summary if len(existing.summary) >= len(incoming.summary) else incoming.summary
    new_detail = existing.detail_url or incoming.detail_url
    new_source_id = existing.source_id
    new_source_name = existing.source_name
    if all_routes and int(getattr(all_routes[0], "latency_ms", 0) or 0) > 0 and all_routes[0].source_id:
        new_source_id = all_routes[0].source_id
        new_source_name = all_routes[0].source_name or existing.source_name

    changed = bool(
        routes_changed
        or new_title != existing.title
        or len(dl_links) != len(existing.download_links)
        or new_poster != existing.poster_url
        or new_year != existing.year
        or new_area != existing.area
        or new_cat != existing.category
        or new_remarks != existing.remarks
        or new_actor != existing.actor
        or new_director != existing.director
        or new_summary != existing.summary
        or new_detail != existing.detail_url
        or new_source_id != existing.source_id
        or new_source_name != existing.source_name
    )
    if not changed:
        return existing, False
    return (
        replace(
            existing,
            title=new_title,
            source_id=new_source_id,
            source_name=new_source_name,
            poster_url=new_poster,
            year=new_year,
            area=new_area,
            category=new_cat,
            remarks=new_remarks,
            actor=new_actor,
            director=new_director,
            summary=new_summary,
            detail_url=new_detail,
            routes=all_routes,
            download_links=dl_links,
        ),
        True,
    )


def _fmt_relative_time(ts: float) -> str:
    if not ts or ts <= 0:
        return ""
    diff = max(0.0, time.time() - float(ts))
    if diff < 60:
        return "刚刚"
    if diff < 3600:
        return f"{int(diff // 60)} 分钟前"
    if diff < 86400:
        return f"{int(diff // 3600)} 小时前"
    days = int(diff // 86400)
    return "昨天" if days == 1 else f"{days} 天前"


def _scale_crop_qimage(img: QImage, target_w: int, target_h: int) -> QImage:
    """Center-crop and smoothly scale a QImage off the UI thread so paint() is a zero-cost blit."""
    if img.isNull() or target_w <= 0 or target_h <= 0:
        return img
    scaled = img.scaled(target_w, target_h, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
    sx = max(0, (scaled.width() - target_w) // 2)
    sy = max(0, (scaled.height() - target_h) // 2)
    return scaled.copy(sx, sy, min(target_w, scaled.width()), min(target_h, scaled.height()))


class _PosterCache(BoundedImageDiskCache):
    """Bounded in-memory + worker-safe disk LRU cache with pre-scaled HiDPI pixmaps & 10-min negative failure cache."""

    def __init__(self, disk_dir: Path | None = None, max_items: int = 240):
        super().__init__(
            disk_dir=disk_dir,
            max_items=max_items,
            max_disk_bytes=_MAX_POSTER_DISK_BYTES,
            prune_every_writes=25,
            failure_ttl_s=600.0,
            max_failed_entries=400,
            validate_bytes=is_valid_cover_image_bytes,
        )

    def decode_image_bytes(self, raw_bytes: bytes, *, dpr: float = 1.0) -> QImage | None:
        """Worker-safe decode and HiDPI crop-scaling from raw poster bytes."""
        if not raw_bytes:
            return None
        img = QImage.fromData(raw_bytes)
        if img.isNull():
            return None
        hi_dpr = max(1.0, min(2.0, float(dpr or 1.0)))
        tw = max(1, int(round(_POSTER_DRAW_W * hi_dpr)))
        th = max(1, int(round(_POSTER_DRAW_H * hi_dpr)))
        return _scale_crop_qimage(img, tw, th)


_REMARKS_RATING_RE = re.compile(
    r"(?:豆瓣|★|⭐|☆|评分|評分|BGM)\s*([1-9](?:\.\d{1,2})?|10(?:\.0{1,2})?)(?![\d.])",
    re.I,
)
_MAX_DELEGATE_META_CACHE = 4096
_MAX_TEXT_METRICS_CACHE = 4096


@dataclass(frozen=True, slots=True)
class _PosterPaintMeta:
    """Pre-resolved O(1) display metadata read directly by ``_CinemaPosterDelegate.paint()``."""

    rating: str = ""
    rating_text: str = ""
    is_high_rating: bool = False
    badge_text: str = ""
    badge_short: str = ""
    bottom_tag: str = ""
    subtitle: str = ""
    placeholder_title: str = ""
    title_key: str = ""
    playable_has_routes: bool = False


def _extract_remarks_rating_fast(remarks: str) -> str:
    raw = str(remarks or "").strip()
    if not raw:
        return ""
    m = _REMARKS_RATING_RE.search(raw)
    if not m:
        return ""
    try:
        val = float(m.group(1))
    except ValueError:
        return ""
    if not (0.0 < val <= 10.0):
        return ""
    return f"{val:.1f}"


def build_poster_paint_meta(
    it: CinemaItem,
    *,
    rating: str | None = None,
    rating_resolver: Callable[[CinemaItem], str] | None = None,
) -> _PosterPaintMeta:
    """Pre-resolve all badge, tag, subtitle, and rating display fields once at model ingestion time."""
    if rating is not None:
        rating_val = str(rating or "").strip()
    else:
        direct = str(getattr(it, "rating", "") or "").strip()
        if direct:
            rating_val = direct
        elif callable(rating_resolver):
            try:
                rating_val = str(rating_resolver(it) or "").strip()
            except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
                _log.debug("model rating_resolver failed for %s: %s", it.key, exc)
                rating_val = ""
        else:
            rating_val = _extract_remarks_rating_fast(it.remarks)

    is_high = False
    if rating_val:
        try:
            is_high = float(rating_val) >= 8.0
        except ValueError:
            is_high = False

    badge_txt = format_poster_route_badge(it)
    playable_routes = bool(it.playable and it.routes)
    if playable_routes:
        badge_short = badge_txt.split(" · ", 1)[0] if "源 · " in badge_txt else f"{len(it.routes)}条线路"
    else:
        badge_short = badge_txt

    bottom_tag = format_poster_bottom_tag(it, badge_txt)
    sub_bits = [b for b in (it.remarks, it.area) if b]
    sub_txt = " · ".join(sub_bits) or it.source_name
    title_key = make_item_key(it.title, "") if it.title else ""

    return _PosterPaintMeta(
        rating=rating_val,
        rating_text=f"★ {rating_val}" if rating_val else "",
        is_high_rating=is_high,
        badge_text=badge_txt,
        badge_short=badge_short,
        bottom_tag=bottom_tag,
        subtitle=sub_txt,
        placeholder_title=it.title[:28],
        title_key=title_key,
        playable_has_routes=playable_routes,
    )


class _CinemaGridModel(QAbstractListModel):
    """Virtualized list model backing the Cinema poster wall (supports skeleton, streaming & append)."""

    ITEM_ROLE = Qt.UserRole + 1
    META_ROLE = Qt.UserRole + 2

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        rating_resolver: Callable[[CinemaItem], str] | None = None,
        rating_cache: dict[str, str] | None = None,
    ):
        super().__init__(parent)
        self._items: list[CinemaItem] = []
        self._meta: list[_PosterPaintMeta | None] = []
        self._rating_resolver = rating_resolver
        self._rating_cache: dict[str, str] = rating_cache if isinstance(rating_cache, dict) else {}

    def _build_meta(self, it: CinemaItem) -> _PosterPaintMeta | None:
        if it.key == "__skeleton__":
            return None
        cached_r: str | None = None
        if self._rating_cache:
            hit = self._rating_cache.get(it.key)
            if hit:
                cached_r = hit
            elif it.title:
                hit_t = self._rating_cache.get(it.title)
                if hit_t:
                    cached_r = hit_t
        return build_poster_paint_meta(it, rating=cached_r, rating_resolver=self._rating_resolver)

    def set_rating_cache(self, rating_cache: dict[str, str] | None) -> None:
        """Bind or replace the O(1) pre-resolved rating dictionary for newly ingested items."""
        self._rating_cache = rating_cache if isinstance(rating_cache, dict) else {}

    def apply_resolved_ratings(self, ratings: dict[str, str]) -> list[QModelIndex]:
        """Patch pre-resolved ratings into model metadata in-place without resetting the model."""
        if not ratings or not self._items:
            return []
        self._rating_cache.update(ratings)
        changed: list[QModelIndex] = []
        for row, it in enumerate(self._items):
            if it.key == "__skeleton__":
                continue
            new_r = ratings.get(it.key) or (ratings.get(it.title) if it.title else None)
            if not new_r:
                continue
            r_clean = str(new_r).strip()
            cur_meta = self._meta[row] if row < len(self._meta) else None
            if cur_meta is not None and cur_meta.rating == r_clean:
                continue
            self._meta[row] = build_poster_paint_meta(it, rating=r_clean, rating_resolver=self._rating_resolver)
            idx = self.index(row, 0)
            self.dataChanged.emit(idx, idx, [self.META_ROLE])
            changed.append(idx)
        return changed

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._items)

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):  # noqa: N802
        if not index.isValid():
            return None
        row = index.row()
        if not (0 <= row < len(self._items)):
            return None
        if role == self.ITEM_ROLE:
            return self._items[row]
        if role == self.META_ROLE:
            return self._meta[row] if row < len(self._meta) else None
        if role == Qt.DisplayRole:
            return self._items[row].title
        return None

    def all_items(self) -> list[CinemaItem]:
        return [it for it in self._items if it.key != "__skeleton__"]

    def set_items(self, items: list[CinemaItem]) -> None:
        self.beginResetModel()
        new_items = list(items)
        self._items = new_items
        self._meta = [self._build_meta(it) for it in new_items]
        self.endResetModel()

    def skeleton_count(self) -> int:
        return sum(1 for it in self._items if it.key == "__skeleton__")

    def has_skeletons(self) -> bool:
        return any(it.key == "__skeleton__" for it in self._items)

    def set_skeletons(self, count: int = 12) -> None:
        n = int(count)
        if n <= 0:
            self.set_items([])
            return
        skels = [
            CinemaItem(key="__skeleton__", title="", source_id="__skeleton__", source_name="")
            for _ in range(n)
        ]
        self.beginResetModel()
        self._items = skels
        self._meta = [None] * n
        self.endResetModel()

    def append_item(self, item: CinemaItem) -> None:
        if item.key == "__skeleton__":
            return
        self.upsert_items((item,), trim_skeletons=False)

    def append_items(self, items: Sequence[CinemaItem]) -> None:
        self.upsert_items(items, trim_skeletons=False)

    def trim_skeletons(self) -> int:
        """Remove leftover trailing/inline ``__skeleton__`` placeholders without resetting displayed cards."""
        skel_rows = [row for row, cur in enumerate(self._items) if cur.key == "__skeleton__"]
        if not skel_rows:
            return 0
        ranges: list[tuple[int, int]] = []
        start = skel_rows[0]
        prev = skel_rows[0]
        for r in skel_rows[1:]:
            if r == prev + 1:
                prev = r
            else:
                ranges.append((start, prev))
                start = prev = r
        ranges.append((start, prev))
        for r0, r1 in reversed(ranges):
            self.beginRemoveRows(QModelIndex(), r0, r1)
            del self._items[r0 : r1 + 1]
            del self._meta[r0 : r1 + 1]
            self.endRemoveRows()
        return len(skel_rows)

    def upsert_items(
        self,
        items: Sequence[CinemaItem],
        *,
        trim_skeletons: bool = False,
        aggregate_by_identity: bool = False,
    ) -> tuple[int, int]:
        """In-place flicker-free multi-source card merge + incremental append.

        Existing cards with matching ``key`` (or compatible normalized ``(title, year, media_type)``
        when ``aggregate_by_identity`` is enabled) merge newly discovered routes in-place and emit
        targeted ``dataChanged`` signals (zero ``beginResetModel``, zero card teardown); genuinely
        new cards fill skeleton slots first and then append to the tail via ``beginInsertRows``.
        Returns ``(inserted_count, updated_count)``.
        """
        if not items:
            if trim_skeletons:
                self.trim_skeletons()
            return (0, 0)

        key_to_row: dict[str, int] = {
            cur.key: row for row, cur in enumerate(self._items) if cur.key != "__skeleton__"
        }
        group_to_row: dict[tuple[str, str, str], int] = {}
        title_to_rows: dict[str, list[tuple[tuple[str, str, str], int]]] = {}
        if aggregate_by_identity:
            for row, cur in enumerate(self._items):
                if cur.key == "__skeleton__":
                    continue
                gk = cinema_search_group_key(cur)
                if gk[0]:
                    group_to_row.setdefault(gk, row)
                    title_to_rows.setdefault(gk[0], []).append((gk, row))

        def _find_agg_row(gk: tuple[str, str, str]) -> int | None:
            exact = group_to_row.get(gk)
            if exact is not None:
                return exact
            nt, ny, nm = gk
            cands = [
                row
                for (ot, oy, om), row in title_to_rows.get(nt, ())
                if (not ny or not oy or ny == oy) and (not nm or not om or nm == om)
            ]
            return cands[0] if len(cands) == 1 else None

        updated_rows: set[int] = set()
        fresh: list[CinemaItem] = []
        fresh_by_key: dict[str, int] = {}
        fresh_by_group: dict[tuple[str, str, str], int] = {}

        for item in items:
            if item is None or item.key == "__skeleton__" or not item.key:
                continue
            existing_row = key_to_row.get(item.key)
            gkey = cinema_search_group_key(item) if aggregate_by_identity else ("", "", "")
            if existing_row is None and aggregate_by_identity and gkey[0]:
                existing_row = _find_agg_row(gkey)
            if existing_row is not None:
                merged, changed = merge_poster_card_item(
                    self._items[existing_row],
                    item,
                    prefer_clean_title=aggregate_by_identity,
                )
                if changed:
                    self._items[existing_row] = merged
                    self._meta[existing_row] = self._build_meta(merged)
                    updated_rows.add(existing_row)
                    if aggregate_by_identity:
                        new_gk = cinema_search_group_key(merged)
                        if new_gk[0]:
                            group_to_row[new_gk] = existing_row
                continue
            fresh_idx = fresh_by_key.get(item.key)
            if fresh_idx is None and aggregate_by_identity and gkey[0]:
                fresh_idx = fresh_by_group.get(gkey)
            if fresh_idx is not None:
                merged_fresh, _ = merge_poster_card_item(
                    fresh[fresh_idx],
                    item,
                    prefer_clean_title=aggregate_by_identity,
                )
                fresh[fresh_idx] = merged_fresh
                continue
            fresh_by_key[item.key] = len(fresh)
            if aggregate_by_identity and gkey[0]:
                fresh_by_group[gkey] = len(fresh)
            fresh.append(item)

        if updated_rows:
            ordered_upd = sorted(updated_rows)
            r_start = ordered_upd[0]
            r_prev = ordered_upd[0]
            for r in ordered_upd[1:]:
                if r == r_prev + 1:
                    r_prev = r
                else:
                    self.dataChanged.emit(self.index(r_start, 0), self.index(r_prev, 0))
                    r_start = r_prev = r
            self.dataChanged.emit(self.index(r_start, 0), self.index(r_prev, 0))

        first_replaced = -1
        last_replaced = -1
        it_idx = 0
        if fresh:
            for row, cur in enumerate(self._items):
                if it_idx >= len(fresh):
                    break
                if cur.key == "__skeleton__":
                    new_it = fresh[it_idx]
                    self._items[row] = new_it
                    self._meta[row] = self._build_meta(new_it)
                    if first_replaced < 0:
                        first_replaced = row
                    last_replaced = row
                    it_idx += 1
            if first_replaced >= 0:
                self.dataChanged.emit(self.index(first_replaced, 0), self.index(last_replaced, 0))

            tail = fresh[it_idx:]
            if tail:
                tail_meta = [self._build_meta(it) for it in tail]
                start = len(self._items)
                self.beginInsertRows(QModelIndex(), start, start + len(tail) - 1)
                self._items.extend(tail)
                self._meta.extend(tail_meta)
                self.endInsertRows()

        if trim_skeletons:
            self.trim_skeletons()

        return (len(fresh), len(updated_rows))

    def item_at(self, row: int) -> CinemaItem | None:
        if 0 <= row < len(self._items):
            it = self._items[row]
            return None if it.key == "__skeleton__" else it
        return None

    def notify_url_loaded(self, url: str) -> None:
        if url:
            self.notify_urls_loaded({url})

    def notify_urls_loaded(
        self,
        urls: set[str] | list[str],
        *,
        visible_rows: set[int] | None = None,
    ) -> list[QModelIndex]:
        url_set = urls if isinstance(urls, set) else set(urls)
        if not url_set:
            return []
        matched: list[QModelIndex] = []
        for row, it in enumerate(self._items):
            if visible_rows is not None and row not in visible_rows:
                continue
            if it.poster_url in url_set:
                idx = self.index(row, 0)
                self.dataChanged.emit(idx, idx, [Qt.DecorationRole])
                matched.append(idx)
        return matched

    def notify_item_keys_changed(
        self,
        keys: set[str] | list[str],
        *,
        visible_rows: set[int] | None = None,
    ) -> list[QModelIndex]:
        key_set = keys if isinstance(keys, set) else set(keys)
        if not key_set:
            return []
        matched: list[QModelIndex] = []
        for row, it in enumerate(self._items):
            if visible_rows is not None and row not in visible_rows:
                continue
            if it.key in key_set:
                idx = self.index(row, 0)
                self.dataChanged.emit(idx, idx)
                matched.append(idx)
        return matched


class _CinemaPosterDelegate(QStyledItemDelegate):
    """60fps zero-SQLite, zero-lock, zero-regex custom painter for Cinema poster cards."""

    def __init__(
        self,
        cache: _PosterCache,
        request_poster_fn,
        watchlist_keys_fn,
        parent: QWidget | None = None,
        *,
        rating_lookup_fn=None,
        progress_lookup_fn=None,
        rating_cache: dict[str, str] | None = None,
        meta_cache: dict[str, dict[str, object]] | None = None,
        progress_cache: dict[str, tuple[str, int]] | None = None,
    ):
        super().__init__(parent)
        self._cache = cache
        self._request_poster = request_poster_fn
        self._watchlist_keys = watchlist_keys_fn
        self._rating_lookup = rating_lookup_fn
        self._progress_lookup = progress_lookup_fn
        self._progress_owner = getattr(progress_lookup_fn, "__self__", None)
        self._rating_cache: dict[str, str] = rating_cache if isinstance(rating_cache, dict) else {}
        self._meta_cache: dict[str, dict[str, object]] = meta_cache if isinstance(meta_cache, dict) else {}
        self._progress_cache: dict[str, tuple[str, int]] | None = (
            progress_cache if isinstance(progress_cache, dict) else None
        )
        self._rating_fmt_cache: dict[str, tuple[str, bool]] = {}
        self._resume_fmt_cache: dict[tuple[str, int, int], tuple[str, int]] = {}
        self._fallback_meta_cache: dict[str, _PosterPaintMeta] = {}
        self._hover_pos: QPointF | None = None
        self._forced_hover_row: int = -1
        self._shimmer_phase: float = -0.35
        self._shimmer_enabled: bool = False
        self._palette_cache: tuple[str, str, dict[str, QColor], dict[str, QPen]] | None = None
        self._font_cache: tuple[
            str, float, QFont, QFont, QFont, QFont, QFontMetrics, QFontMetrics, QFontMetrics, int, int
        ] | None = None
        self._text_w_cache: dict[tuple[str, float, int, str], int] = {}
        self._elide_cache: dict[tuple[str, float, int, str, int, int], str] = {}
        _bind_theme_changed(self, "apply_theme")

    def set_rating_cache(self, cache: dict[str, str] | None) -> None:
        """Inject or replace an O(1) in-memory ``item_key/title -> rating`` dict read during ``paint()``."""
        self._rating_cache = cache if isinstance(cache, dict) else {}

    def set_meta_cache(self, cache: dict[str, dict[str, object]] | None) -> None:
        """Inject or replace an O(1) in-memory ``item_key/title -> meta dict`` read during ``paint()``."""
        self._meta_cache = cache if isinstance(cache, dict) else {}

    def set_progress_cache(self, cache: dict[str, tuple[str, int]] | None) -> None:
        """Inject or replace an O(1) in-memory ``item_key -> (label, pct)`` dict read during ``paint()``."""
        self._progress_cache = cache if isinstance(cache, dict) else None

    def put_rating(self, key: str, rating: str) -> None:
        """Store a single pre-resolved rating into the O(1) delegate cache."""
        k = str(key or "").strip()
        if k:
            self._rating_cache[k] = str(rating or "").strip()

    def prefetch_ratings(self, items: Sequence[CinemaItem]) -> int:
        """Optional off-paint batch pre-resolver that populates ``_rating_cache`` via ``rating_lookup_fn``."""
        fn = self._rating_lookup
        if not callable(fn) or not items:
            return 0
        populated = 0
        for it in items:
            if it is None or it.key == "__skeleton__" or not it.key:
                continue
            if it.key in self._rating_cache:
                continue
            try:
                got = str(fn(it) or "").strip()
            except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
                _log.debug("prefetch rating failed for %s: %s", it.key, exc)
                continue
            if got:
                self._rating_cache[it.key] = got
                populated += 1
        return populated

    def apply_theme(self) -> None:
        self._palette_cache = None
        self._font_cache = None
        self._text_w_cache.clear()
        self._elide_cache.clear()
        parent = self.parent()
        if parent is not None and hasattr(parent, "viewport"):
            try:
                vp = parent.viewport()
                if vp is not None:
                    vis_fn = getattr(parent, "visible_viewport_rect", None)
                    vis_rect = vis_fn() if callable(vis_fn) else QRect()
                    if vis_rect.isValid() and not vis_rect.isEmpty():
                        vp.update(vis_rect)
                    else:
                        vp.update()
            except RuntimeError:
                pass

    def _palette_and_pens(self) -> tuple[dict[str, QColor], dict[str, QPen]]:
        th = studio_theme.name
        acc = studio_theme.accent_key
        cached = self._palette_cache
        if cached is not None and cached[0] == th and cached[1] == acc:
            return cached[2], cached[3]
        pal = _cached_poster_wall_palette(th)
        is_dark = th in DARK_THEMES
        poster_rim_col = _with_alpha(
            pal["console_rim"] if is_dark else pal["border_strong"],
            30 if is_dark else 160,
        )
        pens = {
            "badge_border": QPen(pal["badge_border"], 0.8),
            "resume_border": QPen(pal["resume_border"], 0.8),
            "tag_border": QPen(pal["tag_border"], 0.8),
            "play_ring": QPen(pal["play_ring"], 1.5),
            "poster_rim": QPen(poster_rim_col, 1.0),
            "skel_edge": QPen(pal["border"], 1.0),
        }
        self._palette_cache = (th, acc, pal, pens)
        return pal, pens

    def _palette(self) -> dict[str, QColor]:
        return self._palette_and_pens()[0]

    def _fonts_and_metrics(
        self, base_font: QFont
    ) -> tuple[str, float, QFont, QFont, QFont, QFont, QFontMetrics, QFontMetrics, QFontMetrics, int, int]:
        fam = base_font.family()
        pts = float(base_font.pointSizeF())
        cached = self._font_cache
        if cached is not None and cached[0] == fam and cached[1] == pts:
            return cached
        f_ph = QFont(base_font)
        f_ph.setPointSizeF(9.5)
        f_ph.setBold(True)
        f_small = QFont(base_font)
        f_small.setPointSizeF(7.8)
        f_small.setBold(True)
        f_title = QFont(base_font)
        f_title.setPointSizeF(9.5)
        f_title.setWeight(QFont.Weight.DemiBold)
        f_sub = QFont(base_font)
        f_sub.setPointSizeF(8.2)
        f_sub.setBold(False)
        fm_small = QFontMetrics(f_small)
        fm_title = QFontMetrics(f_title)
        fm_sub = QFontMetrics(f_sub)
        pill_h = max(20, fm_small.height() + 4)
        res_h = max(18, fm_small.height() + 2)
        bundle = (fam, pts, f_ph, f_small, f_title, f_sub, fm_small, fm_title, fm_sub, pill_h, res_h)
        self._font_cache = bundle
        self._text_w_cache.clear()
        self._elide_cache.clear()
        return bundle

    def _measure_text_w(self, fam: str, pts: float, slot: int, fm: QFontMetrics, text: str) -> int:
        key = (fam, pts, slot, text)
        got = self._text_w_cache.get(key)
        if got is not None:
            return got
        if len(self._text_w_cache) >= _MAX_TEXT_METRICS_CACHE:
            self._text_w_cache.clear()
        w = fm.horizontalAdvance(text)
        self._text_w_cache[key] = w
        return w

    def _elide_cached(
        self,
        fam: str,
        pts: float,
        slot: int,
        fm: QFontMetrics,
        text: str,
        mode: Qt.TextElideMode,
        avail_w: int,
    ) -> str:
        key = (fam, pts, slot, text, int(mode.value) if hasattr(mode, "value") else int(mode), avail_w)
        got = self._elide_cache.get(key)
        if got is not None:
            return got
        if len(self._elide_cache) >= _MAX_TEXT_METRICS_CACHE:
            self._elide_cache.clear()
        elided = fm.elidedText(text, mode, avail_w)
        self._elide_cache[key] = elided
        return elided

    def set_hover_pos(self, pos: QPointF | None) -> None:
        self._hover_pos = pos

    def set_forced_hover_row(self, row: int) -> None:
        self._forced_hover_row = int(row)

    @property
    def shimmer_phase(self) -> float:
        return self._shimmer_phase

    @property
    def shimmer_enabled(self) -> bool:
        return self._shimmer_enabled

    def set_shimmer_phase(self, phase: float, *, animate: bool = True) -> None:
        self._shimmer_phase = float(phase)
        self._shimmer_enabled = bool(animate)

    def _resolve_rating(self, it: CinemaItem, meta: _PosterPaintMeta | None = None) -> str:
        """Pure <1us O(1) in-memory rating lookup (ZERO SQLite, ZERO locks, ZERO regex)."""
        rc = self._rating_cache
        if rc:
            hit = rc.get(it.key)
            if hit:
                return hit
            if it.title:
                hit_t = rc.get(it.title)
                if hit_t:
                    return hit_t
        mc = self._meta_cache
        if mc:
            entry = mc.get(it.key)
            if entry is None and it.title:
                entry = mc.get(it.title)
            if isinstance(entry, dict):
                r = entry.get("rating")
                if r:
                    return str(r).strip()
        if meta is not None and meta.rating:
            return meta.rating
        direct = getattr(it, "rating", "")
        if direct:
            return str(direct).strip()
        return ""

    def _format_rating_cached(self, rating_val: str) -> tuple[str, bool]:
        got = self._rating_fmt_cache.get(rating_val)
        if got is not None:
            return got
        try:
            is_high = float(rating_val) >= 8.0
        except ValueError:
            is_high = False
        pair = (f"★ {rating_val}", is_high)
        if len(self._rating_fmt_cache) >= 512:
            self._rating_fmt_cache.clear()
        self._rating_fmt_cache[rating_val] = pair
        return pair

    def _format_resume_cached(self, episode_name: str, position_ms: int, duration_ms: int) -> tuple[str, int]:
        rk = (episode_name, position_ms, duration_ms)
        got = self._resume_fmt_cache.get(rk)
        if got is not None:
            return got
        res = format_resume_badge(episode_name, position_ms, duration_ms)
        if len(self._resume_fmt_cache) >= 512:
            self._resume_fmt_cache.clear()
        self._resume_fmt_cache[rk] = res
        return res

    def _resolve_progress(self, it: CinemaItem, meta: _PosterPaintMeta | None = None) -> tuple[str, int]:
        """Pure O(1) in-memory resume progress lookup (zero regex, zero SQLite, zero locks)."""
        pc = self._progress_cache
        if pc is not None:
            hit = pc.get(it.key)
            if hit is not None:
                lbl = str(hit[0] or "").strip()
                pct = max(0, min(100, int(hit[1] or 0)))
                return (lbl, pct) if (lbl and pct > 0) else ("", 0)
            return "", 0

        owner = self._progress_owner
        if owner is not None:
            by_key = getattr(owner, "_history_by_key", None)
            if isinstance(by_key, dict):
                entry = by_key.get(it.key)
                if entry is None and meta is not None and meta.title_key:
                    by_title = getattr(owner, "_history_by_title_key", None)
                    if isinstance(by_title, dict) and by_title:
                        entry = by_title.get(meta.title_key)
                if entry is None:
                    return "", 0
                return self._format_resume_cached(
                    str(getattr(entry, "episode_name", "") or ""),
                    int(getattr(entry, "position_ms", 0) or 0),
                    int(getattr(entry, "duration_ms", 0) or 0),
                )

        if not callable(self._progress_lookup):
            return "", 0
        try:
            info = self._progress_lookup(it)
        except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
            _log.debug("progress lookup failed for %s: %s", it.key, exc)
            return "", 0
        if info is None:
            return "", 0
        if isinstance(info, tuple) and len(info) == 2:
            lbl = str(info[0] or "").strip()
            pct = max(0, min(100, int(info[1] or 0)))
            return (lbl, pct) if (lbl and pct > 0) else ("", 0)
        if isinstance(info, dict):
            return self._format_resume_cached(
                str(info.get("episode_name") or ""),
                int(info.get("position_ms") or 0),
                int(info.get("duration_ms") or 0),
            )
        return self._format_resume_cached(
            str(getattr(info, "episode_name", "") or ""),
            int(getattr(info, "position_ms", 0) or 0),
            int(getattr(info, "duration_ms", 0) or 0),
        )

    def _fallback_meta(self, it: CinemaItem) -> _PosterPaintMeta:
        """Pure O(1) fallback metadata builder for custom models lacking ``META_ROLE`` (zero regex/SQLite)."""
        cached = self._fallback_meta_cache.get(it.key)
        if cached is not None:
            return cached
        direct_r = str(getattr(it, "rating", "") or "").strip()
        r_txt, is_high = self._format_rating_cached(direct_r) if direct_r else ("", False)
        playable = bool(it.playable and it.routes)
        if playable:
            badge_txt = f"{len(it.routes)}条线路"
            badge_short = badge_txt
        else:
            badge_txt = (it.category or it.remarks or "影视")[:10]
            badge_short = badge_txt
        bottom_tag = it.year if it.year and it.year != badge_txt else ""
        sub_bits = [b for b in (it.remarks, it.area) if b]
        meta = _PosterPaintMeta(
            rating=direct_r,
            rating_text=r_txt,
            is_high_rating=is_high,
            badge_text=badge_txt,
            badge_short=badge_short,
            bottom_tag=bottom_tag,
            subtitle=" · ".join(sub_bits) or it.source_name,
            placeholder_title=it.title[:28],
            title_key="",
            playable_has_routes=playable,
        )
        if len(self._fallback_meta_cache) >= _MAX_DELEGATE_META_CACHE:
            self._fallback_meta_cache.clear()
        self._fallback_meta_cache[it.key] = meta
        return meta

    def sizeHint(self, option, index) -> QSize:  # noqa: N802
        return QSize(_CARD_W, _CARD_H)

    @staticmethod
    def _paint_dark_specular_top_rim(
        painter: QPainter,
        rf: QRectF,
        *,
        radius: float = 12.0,
        alpha: int = 44,
    ) -> None:
        """Render a crisp 1px neutral specular top rim matching StudioCard on dark surfaces."""
        if not studio_theme.is_dark or rf.width() <= radius * 2.0 + 4.0:
            return
        spec = studio_theme.color("console_rim")
        c_zero = QColor(spec)
        c_zero.setAlpha(0)
        c_hi = QColor(spec)
        c_hi.setAlpha(max(0, min(255, int(alpha))))
        x0 = rf.left() + radius
        x1 = rf.right() - radius
        y = rf.top()
        top_g = QLinearGradient(x0, y, x1, y)
        top_g.setColorAt(0.0, c_zero)
        top_g.setColorAt(0.22, c_hi)
        top_g.setColorAt(0.78, c_hi)
        top_g.setColorAt(1.0, c_zero)
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(top_g, 1.0))
        painter.drawLine(QPointF(x0, y), QPointF(x1, y))

    def _paint_skeleton(self, painter: QPainter, r: QRect) -> None:
        pal, pens = self._palette_and_pens()
        is_dark = studio_theme.is_dark
        poster_rect = QRectF(r.left(), r.top(), r.width(), _POSTER_H)
        inner_poster = poster_rect.adjusted(0.5, 0.5, -0.5, -0.5)
        base_col = pal["card2"]
        bar_col = pal["surface"] if is_dark else pal["card2"]
        chip_col = pal["surface"] if is_dark else pal["border"]

        painter.setPen(Qt.NoPen)
        painter.setBrush(base_col)
        painter.drawRoundedRect(inner_poster, 10.0, 10.0)

        painter.setBrush(chip_col)
        painter.drawRoundedRect(QRectF(poster_rect.left() + 8.0, poster_rect.top() + 8.0, 52.0, 18.0), 5.0, 5.0)

        bar1_r = QRectF(r.left() + 2, poster_rect.bottom() + 9, r.width() * 0.74, 12)
        bar2_r = QRectF(r.left() + 2, poster_rect.bottom() + 27, r.width() * 0.48, 10)
        painter.setBrush(bar_col)
        painter.drawRoundedRect(bar1_r, 4.0, 4.0)
        painter.drawRoundedRect(bar2_r, 4.0, 4.0)

        if self._shimmer_enabled:
            card_w = max(120.0, float(r.width()))
            cx = float(r.left()) + self._shimmer_phase * card_w
            span = max(56.0, card_w * 0.42)
            hi = QColor(255, 255, 255, 36 if is_dark else 165)
            trans = QColor(hi)
            trans.setAlpha(0)
            sweep = QLinearGradient(cx - span, poster_rect.top(), cx + span, poster_rect.top() + 44.0)
            sweep.setColorAt(0.0, trans)
            sweep.setColorAt(0.5, hi)
            sweep.setColorAt(1.0, trans)
            painter.setBrush(sweep)
            painter.drawRoundedRect(inner_poster, 10.0, 10.0)
            painter.drawRoundedRect(bar1_r, 4.0, 4.0)
            painter.drawRoundedRect(bar2_r, 4.0, 4.0)

        painter.setBrush(Qt.NoBrush)
        painter.setPen(pens["skel_edge"])
        painter.drawRoundedRect(inner_poster, 10.0, 10.0)

    def paint(self, painter: QPainter, option, index) -> None:  # noqa: N802
        it: CinemaItem | None = index.data(_CinemaGridModel.ITEM_ROLE)
        if it is None:
            return
        painter.save()
        painter.setRenderHints(
            QPainter.Antialiasing | QPainter.SmoothPixmapTransform | QPainter.TextAntialiasing,
            True,
        )
        r = option.rect.adjusted(6, 6, -6, -6)
        if it.key == "__skeleton__":
            self._paint_skeleton(painter, r)
            painter.restore()
            return

        meta = index.data(_CinemaGridModel.META_ROLE)
        if not isinstance(meta, _PosterPaintMeta):
            meta = self._fallback_meta(it)

        hovered = bool(option.state & QStyle.State_MouseOver) or (index.row() == self._forced_hover_row)
        selected = bool(option.state & QStyle.State_Selected)
        has_focus = bool(option.state & QStyle.State_HasFocus)
        if hovered or has_focus:
            r = r.translated(0, -2)

        poster_rect = QRect(r.left(), r.top(), r.width(), _POSTER_H)
        poster_rf = QRectF(poster_rect)
        p_path = QPainterPath()
        p_path.addRoundedRect(poster_rf, 10.0, 10.0)
        painter.save()
        painter.setClipPath(p_path)

        pal, pens = self._palette_and_pens()
        fam, pts, f_ph, f_small, f_title, f_sub, fm_small, fm_title, fm_sub, pill_h, res_h = (
            self._fonts_and_metrics(painter.font())
        )
        dev = painter.device()
        dpr = float(dev.devicePixelRatioF()) if dev is not None and hasattr(dev, "devicePixelRatioF") else 1.0
        pix = self._cache.get(it.poster_url, dpr=dpr) if it.poster_url else None
        if pix is not None and not pix.isNull():
            painter.drawPixmap(poster_rf, pix, QRectF(pix.rect()))
        else:
            grad = QLinearGradient(poster_rf.topLeft(), poster_rf.bottomRight())
            grad.setColorAt(0.0, pal["card2"])
            grad.setColorAt(1.0, pal["surface"])
            painter.fillRect(poster_rf, grad)
            painter.setPen(pal["placeholder_fg"])
            painter.setFont(f_ph)
            painter.drawText(
                poster_rf.adjusted(10.0, 12.0, -10.0, -12.0),
                Qt.AlignCenter | Qt.TextWordWrap,
                meta.placeholder_title,
            )
            if it.poster_url:
                self._request_poster(it.poster_url)

        scrim_h = 48
        scrim_rect = QRect(poster_rect.left(), poster_rect.bottom() - scrim_h + 1, poster_rect.width(), scrim_h)
        scrim = QLinearGradient(scrim_rect.topLeft(), scrim_rect.bottomLeft())
        scrim.setColorAt(0.0, pal["scrim_top"])
        scrim.setColorAt(1.0, pal["scrim_bot"])
        painter.fillRect(scrim_rect, scrim)

        if hovered:
            painter.fillRect(poster_rect, pal["hover_scrim"])
            cx = float(poster_rect.center().x())
            cy = float(poster_rect.center().y())
            rad = 21.0
            painter.setPen(pens["play_ring"])
            painter.setBrush(pal["play_fill"])
            painter.drawEllipse(QPointF(cx, cy), rad, rad)
            tri = QPolygonF([
                QPointF(cx - 5.0, cy - 8.0),
                QPointF(cx - 5.0, cy + 8.0),
                QPointF(cx + 8.8, cy),
            ])
            painter.setPen(Qt.NoPen)
            painter.setBrush(pal["play_glyph"])
            painter.drawPolygon(tri)

        rating_val = self._resolve_rating(it, meta)
        wl_keys = self._watchlist_keys()
        in_watchlist = bool(wl_keys and (it.key in wl_keys))
        badge_txt = meta.badge_text

        # High-contrast theme-aware corner badges (WCAG >= 4.5:1 in dark & light themes)
        painter.setFont(f_small)
        pill_pad_x = 7

        rw = 0
        rating_txt = ""
        is_high_score = False
        if rating_val:
            if rating_val == meta.rating and meta.rating_text:
                rating_txt = meta.rating_text
                is_high_score = meta.is_high_rating
            else:
                rating_txt, is_high_score = self._format_rating_cached(rating_val)
            rating_tw = self._measure_text_w(fam, pts, 0, fm_small, rating_txt)
            rw = max(46, rating_tw + pill_pad_x * 2)

        right_reserve = (rw + 18) if rating_val else (38 if in_watchlist else 14)
        max_left_bw = max(36, poster_rect.width() - right_reserve)
        badge_tw = self._measure_text_w(fam, pts, 0, fm_small, badge_txt)
        if meta.playable_has_routes and badge_tw + pill_pad_x * 2 > max_left_bw and meta.badge_short != badge_txt:
            badge_txt = meta.badge_short
            badge_tw = self._measure_text_w(fam, pts, 0, fm_small, badge_txt)
        bw = max(36, min(max_left_bw, badge_tw + pill_pad_x * 2))
        br_f = QRectF(poster_rect.left() + 7, poster_rect.top() + 7, bw, pill_h)
        painter.setBrush(pal["badge_bg"])
        painter.setPen(pens["badge_border"])
        painter.drawRoundedRect(br_f, 5.0, 5.0)
        painter.setPen(pal["badge_fg"])
        avail_badge_w = max(8, bw - pill_pad_x * 2)
        shown_badge = (
            badge_txt
            if badge_tw <= avail_badge_w
            else self._elide_cached(fam, pts, 0, fm_small, badge_txt, Qt.ElideRight, avail_badge_w)
        )
        painter.drawText(br_f, Qt.AlignHCenter | Qt.AlignVCenter | Qt.TextSingleLine, shown_badge)

        if rating_val:
            rr_f = QRectF(poster_rect.left() + poster_rect.width() - rw - 7, poster_rect.top() + 7, rw, pill_h)
            painter.setBrush(pal["rating_bg_high"] if is_high_score else pal["rating_bg"])
            painter.setPen(pens["badge_border"])
            painter.drawRoundedRect(rr_f, 5.0, 5.0)
            painter.setPen(pal["rating_fg_high"] if is_high_score else pal["rating_fg"])
            painter.drawText(rr_f, Qt.AlignHCenter | Qt.AlignVCenter | Qt.TextSingleLine, rating_txt)

        if in_watchlist:
            star_top = poster_rect.top() + (7 + pill_h + 5 if rating_val else 7)
            sr_f = QRectF(poster_rect.left() + poster_rect.width() - 27, star_top, 20, 20)
            painter.setPen(Qt.NoPen)
            painter.setBrush(pal["watchlist_bg"])
            painter.drawRoundedRect(sr_f, 5.0, 5.0)
            painter.setPen(pal["watchlist_fg"])
            painter.drawText(sr_f, Qt.AlignHCenter | Qt.AlignVCenter | Qt.TextSingleLine, "★")

        resume_txt, resume_pct = self._resolve_progress(it, meta)
        if resume_txt and resume_pct > 0:
            bar_rf = QRectF(
                poster_rect.left() + 6.0,
                poster_rect.bottom() - 6.0,
                max(20.0, poster_rect.width() - 12.0),
                4.0,
            )
            painter.setPen(Qt.NoPen)
            painter.setBrush(pal["progress_track_bg"])
            painter.drawRoundedRect(bar_rf, 2.0, 2.0)

            fill_w = max(4.0, min(bar_rf.width(), bar_rf.width() * (resume_pct / 100.0)))
            fill_rf = QRectF(bar_rf.left(), bar_rf.top(), fill_w, bar_rf.height())
            painter.setBrush(pal["progress_fill"])
            painter.drawRoundedRect(fill_rf, 2.0, 2.0)

            res_tw = self._measure_text_w(fam, pts, 0, fm_small, resume_txt)
            res_w = min(poster_rect.width() - 12, res_tw + pill_pad_x * 2)
            res_rf = QRectF(
                poster_rect.left() + 6.0,
                bar_rf.top() - res_h - 4.0,
                res_w,
                res_h,
            )
            painter.setBrush(pal["resume_bg"])
            painter.setPen(pens["resume_border"])
            painter.drawRoundedRect(res_rf, 4.5, 4.5)
            painter.setPen(pal["resume_fg"])
            avail_res_w = max(8, int(res_w) - pill_pad_x * 2)
            shown_res = (
                resume_txt
                if res_tw <= avail_res_w
                else self._elide_cached(fam, pts, 0, fm_small, resume_txt, Qt.ElideLeft, avail_res_w)
            )
            painter.drawText(res_rf, Qt.AlignHCenter | Qt.AlignVCenter | Qt.TextSingleLine, shown_res)
        elif meta.bottom_tag:
            tag_txt = meta.bottom_tag
            tag_tw = self._measure_text_w(fam, pts, 0, fm_small, tag_txt)
            tag_w = min(poster_rect.width() - 14, tag_tw + pill_pad_x * 2)
            tr_f = QRectF(
                poster_rect.right() - tag_w - 6,
                poster_rect.bottom() - res_h - 6,
                tag_w,
                res_h,
            )
            painter.setBrush(pal["tag_bg"])
            painter.setPen(pens["tag_border"])
            painter.drawRoundedRect(tr_f, 4.5, 4.5)
            painter.setPen(pal["tag_fg"])
            avail_tag_w = max(8, int(tag_w) - pill_pad_x * 2)
            shown_tag = (
                tag_txt
                if tag_tw <= avail_tag_w
                else self._elide_cached(fam, pts, 0, fm_small, tag_txt, Qt.ElideRight, avail_tag_w)
            )
            painter.drawText(tr_f, Qt.AlignHCenter | Qt.AlignVCenter | Qt.TextSingleLine, shown_tag)
        painter.restore()

        # Subtle 1px hairline seals rounded poster corners cleanly across 100%-200% DPI
        painter.setBrush(Qt.NoBrush)
        painter.setPen(pens["poster_rim"])
        painter.drawRoundedRect(poster_rf.adjusted(0.5, 0.5, -0.5, -0.5), 10.0, 10.0)

        # Hover / focus highlight hugs the full-bleed poster artwork directly
        if hovered or selected or has_focus:
            cpos = (
                self._hover_pos
                if (hovered and self._hover_pos is not None and poster_rf.contains(self._hover_pos))
                else None
            )
            _paint_console_hover(
                painter,
                poster_rf,
                1.0 if hovered else 0.72,
                cpos,
                pressed=False,
                focused=(selected or has_focus),
                radius=10.0,
                palette=pal,
            )

        title_rect = QRectF(r.left() + 2, poster_rect.bottom() + 8, r.width() - 4, 20)
        painter.setFont(f_title)
        painter.setPen(pal["title_fg"])
        title_w = int(title_rect.width())
        elided_title = self._elide_cached(fam, pts, 1, fm_title, it.title, Qt.ElideRight, title_w)
        painter.drawText(title_rect, Qt.AlignLeft | Qt.AlignVCenter | Qt.TextSingleLine, elided_title)

        sub_txt = resume_txt if (resume_txt and resume_pct > 0) else meta.subtitle
        sub_rect = QRectF(r.left() + 2, title_rect.bottom() + 2, r.width() - 4, 18)
        painter.setFont(f_sub)
        painter.setPen(pal["subtitle_fg"])
        sub_w = int(sub_rect.width())
        elided_sub = self._elide_cached(fam, pts, 2, fm_sub, sub_txt, Qt.ElideRight, sub_w)
        painter.drawText(sub_rect, Qt.AlignLeft | Qt.AlignVCenter | Qt.TextSingleLine, elided_sub)
        painter.restore()


class _CinemaHeroBanner(QFrame):
    """Design #02 Panoramic Cinematic Hero Stage — monochrome theater banner with Glacier-Cyan motion accents."""

    play_requested = Signal(object)       # CinemaItem
    watchlist_requested = Signal(object)  # CinemaItem
    search_4k_requested = Signal(object)  # CinemaItem

    def __init__(self, cache: _PosterCache, request_poster_fn, watchlist_keys_fn, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("cozoneHeroBanner")
        self.setFixedHeight(232)
        self._cache = cache
        self._request_poster = request_poster_fn
        self._watchlist_keys = watchlist_keys_fn
        self._items: list[CinemaItem] = []
        self._idx = 0
        self._scaled_backdrop_cache: OrderedDict[tuple[tuple[int, int], float, int], QPixmap] = OrderedDict()

        root = QHBoxLayout(self)
        root.setContentsMargins(28, 22, 24, 20)
        root.setSpacing(12)

        left = QVBoxLayout()
        left.setContentsMargins(0, 0, 0, 0)
        left.setSpacing(8)
        left.addStretch(1)

        self.eyebrow_lbl = QLabel(self)
        self.eyebrow_lbl.hide()
        self.eyebrow_lbl.setFont(mono_font(8.4, bold=True))
        self.eyebrow_lbl.setTextFormat(Qt.PlainText)
        left.addWidget(self.eyebrow_lbl)

        self.title_lbl = QLabel("影院", self)
        self.title_lbl.setTextFormat(Qt.PlainText)
        tf = QFont(self.title_lbl.font())
        tf.setPointSize(22)
        tf.setWeight(QFont.Bold)
        self.title_lbl.setFont(tf)
        left.addWidget(self.title_lbl)

        self.desc_lbl = QLabel("正在加载", self)
        self.desc_lbl.setWordWrap(True)
        self.desc_lbl.setMaximumWidth(560)
        self.desc_lbl.setTextFormat(Qt.PlainText)
        left.addWidget(self.desc_lbl)

        left.addSpacing(6)
        cta_row = QHBoxLayout()
        cta_row.setContentsMargins(0, 0, 0, 0)
        cta_row.setSpacing(12)

        self.play_btn = QPushButton("播放", self)
        self.play_btn.setFixedHeight(38)
        self.play_btn.setMinimumWidth(134)
        self.play_btn.setCursor(Qt.PointingHandCursor)
        self.play_btn.clicked.connect(self._on_play)
        cta_row.addWidget(self.play_btn)

        self.wl_btn = QPushButton("加入追剧", self)
        self.wl_btn.setFixedHeight(38)
        self.wl_btn.setMinimumWidth(118)
        self.wl_btn.setCursor(Qt.PointingHandCursor)
        self.wl_btn.clicked.connect(self._on_wl)
        cta_row.addWidget(self.wl_btn)

        self.search_4k_btn = QPushButton("搜 4K 原盘", self)
        self.search_4k_btn.setFixedHeight(38)
        self.search_4k_btn.setMinimumWidth(118)
        self.search_4k_btn.setCursor(Qt.PointingHandCursor)
        self.search_4k_btn.setToolTip("搜索本片 4K 原盘")
        self.search_4k_btn.clicked.connect(self._on_search_4k)
        cta_row.addWidget(self.search_4k_btn)
        cta_row.addStretch(1)
        left.addLayout(cta_row)
        left.addSpacing(4)
        root.addLayout(left, 1)

        right = QVBoxLayout()
        right.setContentsMargins(0, 0, 0, 0)
        right.addStretch(1)
        nav_row = QHBoxLayout()
        nav_row.setSpacing(6)
        self._prev_btn = QPushButton("‹", self)
        self._prev_btn.setFixedSize(30, 30)
        self._prev_btn.setCursor(Qt.PointingHandCursor)
        self._prev_btn.setToolTip("上一部影片")
        self._prev_btn.clicked.connect(lambda: self.step(-1))
        self._next_btn = QPushButton("›", self)
        self._next_btn.setFixedSize(30, 30)
        self._next_btn.setCursor(Qt.PointingHandCursor)
        self._next_btn.setToolTip("下一部影片")
        self._next_btn.clicked.connect(lambda: self.step(1))
        nav_row.addWidget(self._prev_btn)
        nav_row.addWidget(self._next_btn)
        right.addLayout(nav_row)
        root.addLayout(right)

        self._shut = False
        self._applied_theme_sig: tuple[str, str] | None = None
        self._watched_window: QWidget | None = None
        self._auto_timer = QTimer(self)
        self._auto_timer.setInterval(12_000)
        self._auto_timer.timeout.connect(self._auto_advance)

        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()

    def apply_theme(self, *_args, force: bool = False) -> None:
        if self._shut:
            return
        theme_sig = (str(studio_theme.name or "obsidian"), str(studio_theme.accent_key or "cobalt"))
        if not force and theme_sig == self._applied_theme_sig:
            return
        try:
            pal = resolve_poster_wall_palette()
            acc = pal["hero_eyebrow_fg"].name()
            self.eyebrow_lbl.setStyleSheet(f"color: {acc}; background: transparent; letter-spacing: 0.6px;")
            self.title_lbl.setStyleSheet(f"color: {pal['hero_title_fg'].name()}; background: transparent;")
            self.desc_lbl.setStyleSheet(
                f"color: {pal['hero_desc_fg'].name()}; background: transparent; font-size: 12.5px;"
            )
            self.play_btn.setStyleSheet(
                f"QPushButton {{ background: {pal['hero_play_bg'].name()}; color: {pal['hero_play_fg'].name()}; "
                f"border: 1px solid {pal['hero_play_bg'].name()}; "
                f"border-radius: 19px; padding: 0 22px; font-weight: 700; font-size: 13px; }} "
                f"QPushButton:hover {{ background: {pal['hero_play_hover'].name()}; border-color: {acc}; }} "
                f"QPushButton:pressed {{ background: {pal['hero_play_pressed'].name()}; }}"
            )
            sec_qss = (
                f"QPushButton {{ background: {_qss_rgba(pal['hero_wl_bg'])}; color: {pal['hero_wl_fg'].name()}; "
                f"border: 1px solid {_qss_rgba(pal['hero_wl_border'])}; border-radius: 19px; padding: 0 18px; "
                f"font-weight: 600; font-size: 12.5px; }} "
                f"QPushButton:hover {{ background: {_qss_rgba(pal['hero_wl_hover'])}; border-color: {acc}; }}"
            )
            self.wl_btn.setStyleSheet(sec_qss)
            self.search_4k_btn.setStyleSheet(sec_qss)
            nav_qss = (
                f"QPushButton {{ background: {_qss_rgba(pal['hero_nav_bg'])}; color: {pal['hero_nav_fg'].name()}; "
                f"border: 1px solid {_qss_rgba(pal['hero_nav_border'])}; border-radius: 15px; padding: 0px; font-size: 15px; }} "
                f"QPushButton:hover {{ border-color: {acc}; color: {pal['hero_title_fg'].name()}; }}"
            )
            self._prev_btn.setStyleSheet(nav_qss)
            self._next_btn.setStyleSheet(nav_qss)
            self._applied_theme_sig = theme_sig
            self.update()
        except RuntimeError:
            unbind = getattr(self, "_unbind_theme", None)
            if callable(unbind):
                unbind()

    def _apply_styles(self, *_args) -> None:
        self.apply_theme(*_args)

    def current_item(self) -> CinemaItem | None:
        if 0 <= self._idx < len(self._items):
            return self._items[self._idx]
        return None

    def set_items(self, items: list[CinemaItem]) -> None:
        picks = [it for it in items if it.key != "__skeleton__" and it.title][:5]
        if not picks:
            return
        cur = self.current_item()
        self._items = picks
        if cur is not None:
            for i, it in enumerate(picks):
                if it.key == cur.key:
                    self._idx = i
                    break
            else:
                self._idx = 0
        else:
            self._idx = 0
        self._sync_ui()

    def maybe_adopt_stream_item(self, item: CinemaItem) -> None:
        if item.key == "__skeleton__" or not item.title:
            return
        for i, existing in enumerate(self._items):
            if existing.key == item.key:
                merged, changed = merge_poster_card_item(existing, item)
                if changed:
                    self._items[i] = merged
                    if i == self._idx:
                        self._sync_ui()
                return
        if len(self._items) < 5:
            self._items.append(item)
            if len(self._items) == 1:
                self._idx = 0
                self._sync_ui()
            else:
                self._prev_btn.setVisible(len(self._items) > 1)
                self._next_btn.setVisible(len(self._items) > 1)
                self.update()

    def step(self, delta: int) -> None:
        if len(self._items) <= 1:
            return
        self._idx = (self._idx + int(delta)) % len(self._items)
        self._sync_ui()

    def _is_host_minimized_or_hidden(self) -> bool:
        try:
            win = self.window()
        except RuntimeError:
            return True
        if win is None or not _qt_valid(win):
            return False
        try:
            if bool(win.windowState() & Qt.WindowMinimized) or win.isMinimized():
                return True
            if win.isHidden() or not win.isVisible():
                return True
        except RuntimeError:
            return True
        return False

    def _bind_host_window_filter(self) -> None:
        if self._shut or not _qt_valid(self):
            return
        try:
            win = self.window()
        except RuntimeError:
            return
        if win is None or win is self or not _qt_valid(win):
            return
        prev = self._watched_window
        if prev is win:
            return
        if prev is not None and _qt_valid(prev):
            try:
                prev.removeEventFilter(self)
            except RuntimeError as exc:
                _log.debug("hero banner remove host filter failed: %s", exc)
        self._watched_window = win
        try:
            win.installEventFilter(self)
        except RuntimeError as exc:
            _log.debug("hero banner install host filter failed: %s", exc)
            self._watched_window = None

    def pause_auto_advance(self) -> None:
        tmr = getattr(self, "_auto_timer", None)
        if _qt_valid(tmr):
            try:
                if tmr.isActive():
                    tmr.stop()
            except RuntimeError as exc:
                _log.debug("hero banner timer pause failed: %s", exc)

    def resume_auto_advance(self) -> None:
        self._sync_auto_timer()

    def _sync_auto_timer(self) -> None:
        tmr = getattr(self, "_auto_timer", None)
        if not _qt_valid(tmr):
            return
        should_run = (
            not self._shut
            and self.isVisible()
            and not self._is_host_minimized_or_hidden()
        )
        try:
            if should_run:
                if not tmr.isActive():
                    tmr.start()
            elif tmr.isActive():
                tmr.stop()
        except RuntimeError as exc:
            _log.debug("hero banner timer sync failed: %s", exc)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if event is not None and watched is self._watched_window:
            et = event.type()
            if et in (QEvent.WindowStateChange, QEvent.Hide, QEvent.Show, QEvent.Close):
                self._sync_auto_timer()
        return super().eventFilter(watched, event)

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event is not None and event.type() == QEvent.WindowStateChange:
            self._sync_auto_timer()

    def _auto_advance(self) -> None:
        if (
            self.isVisible()
            and not self._is_host_minimized_or_hidden()
            and len(self._items) > 1
            and not self.underMouse()
        ):
            self.step(1)

    def shutdown(self) -> None:
        self._shut = True
        self._scaled_backdrop_cache.clear()
        prev = self._watched_window
        self._watched_window = None
        if prev is not None and _qt_valid(prev):
            try:
                prev.removeEventFilter(self)
            except RuntimeError as exc:
                _log.debug("hero banner remove host filter on shutdown failed: %s", exc)
        if _qt_valid(getattr(self, "_auto_timer", None)):
            try:
                self._auto_timer.stop()
            except RuntimeError as exc:
                _log.debug("hero banner timer stop failed on shutdown: %s", exc)
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            unbind()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._bind_host_window_filter()
        self._sync_auto_timer()

    def hideEvent(self, event) -> None:  # noqa: N802
        self.pause_auto_advance()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802
        self.pause_auto_advance()
        super().closeEvent(event)

    def refresh_watchlist(self) -> None:
        it = self.current_item()
        in_wl = bool(it is not None and it.key in self._watchlist_keys())
        self.wl_btn.setText("已在追剧" if in_wl else "加入追剧")

    def notify_poster_loaded(self, url: str) -> None:
        it = self.current_item()
        if it is not None and it.poster_url == url:
            self.update()

    def _sync_ui(self) -> None:
        it = self.current_item()
        has_multi = len(self._items) > 1
        self._prev_btn.setVisible(has_multi)
        self._next_btn.setVisible(has_multi)
        if it is None:
            self.play_btn.setEnabled(False)
            self.wl_btn.setEnabled(False)
            self.search_4k_btn.setEnabled(False)
            self.update()
            return
        self.play_btn.setEnabled(True)
        self.wl_btn.setEnabled(True)
        self.search_4k_btn.setEnabled(True)
        q_lbl = ""
        if it.playable and it.routes:
            q_lbl = it.routes[0].quality or detect_quality_badge(it.remarks)[1] or "1080P"
        bits = []
        hero_rating = resolve_rating_badge(it.title, remarks=it.remarks)
        if hero_rating:
            bits.append(f"★ {hero_rating}")
        if it.year:
            bits.append(it.year)
        if q_lbl:
            bits.append(q_lbl)
        if it.playable:
            bits.append(f"{len(it.routes)} 条线路")
        self.eyebrow_lbl.setText("  ·  ".join(bits))
        self.eyebrow_lbl.setVisible(bool(bits))
        self.title_lbl.setText(it.title if len(it.title) <= 26 else (it.title[:25] + "…"))

        summary_bits = [b for b in (it.category, it.area, it.remarks) if b]
        if it.playable and it.routes:
            episode_count = len(it.routes[0].episodes)
            summary_bits.append(f"共 {episode_count} 集" if episode_count > 1 else "正片直连")
        desc = (it.summary or "").strip()
        if desc:
            self.desc_lbl.setText(desc[:96] + ("…" if len(desc) > 96 else ""))
        else:
            self.desc_lbl.setText(" · ".join(summary_bits))
        self.desc_lbl.setVisible(bool(self.desc_lbl.text()))
        self.refresh_watchlist()
        if it.poster_url:
            self._request_poster(it.poster_url)
        self.update()

    def _on_play(self) -> None:
        it = self.current_item()
        if it is not None:
            self.play_requested.emit(it)

    def _on_wl(self) -> None:
        it = self.current_item()
        if it is not None:
            self.watchlist_requested.emit(it)
            self.refresh_watchlist()

    def _on_search_4k(self) -> None:
        it = self.current_item()
        if it is not None:
            self.search_4k_requested.emit(it)

    def _get_scaled_backdrop(self, pix: QPixmap, target_pw: int, target_ph: int, hi_dpr: float) -> QPixmap:
        key = ((target_pw, target_ph), round(hi_dpr, 2), int(pix.cacheKey()))
        cached = self._scaled_backdrop_cache.get(key)
        if cached is not None and not cached.isNull():
            self._scaled_backdrop_cache.move_to_end(key)
            return cached
        scaled = pix.scaled(target_pw, target_ph, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
        src_w = min(target_pw, scaled.width())
        src_h = min(target_ph, scaled.height())
        sx = max(0, int(round((scaled.width() - src_w) * 0.5)))
        sy = max(0, int(round((scaled.height() - src_h) * 0.25)))
        cropped = scaled.copy(sx, sy, max(1, src_w), max(1, src_h))
        cropped.setDevicePixelRatio(hi_dpr)
        self._scaled_backdrop_cache[key] = cropped
        self._scaled_backdrop_cache.move_to_end(key)
        while len(self._scaled_backdrop_cache) > 12:
            self._scaled_backdrop_cache.popitem(last=False)
        return cropped

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHints(
            QPainter.Antialiasing | QPainter.SmoothPixmapTransform | QPainter.TextAntialiasing,
            True,
        )
        rf = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        clip = QPainterPath()
        clip.addRoundedRect(rf, 16.0, 16.0)
        p.setClipPath(clip)

        # Pure obsidian cinema canvas driven by Studio theme tokens
        pal = _cached_poster_wall_palette()
        hero_bg = pal["hero_bg"]
        p.fillRect(rf, hero_bg)

        # Right-side atmospheric widescreen poster backdrop or noir eclipse art
        it = self.current_item()
        dpr = float(self.devicePixelRatioF() or 1.0)
        pix = self._cache.get(it.poster_url, dpr=dpr) if (it is not None and it.poster_url) else None
        if pix is not None and not pix.isNull():
            # Draw full-bleed HiDPI-scaled poster across the right 62% of the Hero (cached per size/dpr/key)
            art_w = max(360.0, rf.width() * 0.62)
            art_r = QRectF(rf.right() - art_w, rf.top(), art_w, rf.height())
            hi_dpr = max(1.0, min(2.0, dpr))
            target_pw = max(1, int(round(art_w * hi_dpr)))
            target_ph = max(1, int(round(rf.height() * hi_dpr)))
            cropped = self._get_scaled_backdrop(pix, target_pw, target_ph, hi_dpr)
            p.save()
            p.setOpacity(0.52)
            p.drawPixmap(art_r, cropped, QRectF(cropped.rect()))
            p.restore()
        else:
            # Signature monochrome celestial spotlight backdrop
            cx = rf.right() - rf.width() * 0.24
            cy = rf.top() + rf.height() * 0.36
            rad = min(rf.height() * 0.68, 170.0)
            rg = QRadialGradient(QPointF(cx, cy), rad * 1.45)
            rg.setColorAt(0.0, _with_alpha(pal["hero_spot"], 115))
            rg.setColorAt(0.55, _with_alpha(pal["hero_spot"], 28))
            rg.setColorAt(1.0, _with_alpha(hero_bg, 0))
            p.fillRect(rf, rg)

        # Seamless horizontal & bottom cinema vignette blending backdrop into left editorial text
        hg = QLinearGradient(rf.left(), 0.0, rf.right(), 0.0)
        hg.setColorAt(0.0, _with_alpha(hero_bg, 252))
        hg.setColorAt(0.42, _with_alpha(hero_bg, 232))
        hg.setColorAt(0.72, _with_alpha(hero_bg, 115))
        hg.setColorAt(1.0, _with_alpha(hero_bg, 165))
        p.fillRect(rf, hg)

        vg = QLinearGradient(0.0, rf.top(), 0.0, rf.bottom())
        vg.setColorAt(0.0, _with_alpha(hero_bg, 70))
        vg.setColorAt(0.65, _with_alpha(hero_bg, 10))
        vg.setColorAt(1.0, _with_alpha(hero_bg, 225))
        p.fillRect(rf, vg)

        # Subtle slide dots in bottom-right beside ‹ › buttons (always on dark obsidian hero canvas)
        acc = pal["hero_eyebrow_fg"]
        n = len(self._items)
        if n > 1:
            dot_x = rf.right() - 104.0 - n * 16.0
            dot_y = rf.bottom() - 36.0
            p.setPen(Qt.NoPen)
            for i in range(n):
                active = i == self._idx
                dw = 18.0 if active else 6.0
                p.setBrush(acc if active else pal["hero_dot_inactive"])
                p.drawRoundedRect(QRectF(dot_x, dot_y, dw, 5.0), 2.5, 2.5)
                dot_x += dw + 6.0

        # Hairline outer rim + dark specular top rim using neutral Studio tokens
        p.setClipping(False)
        outer_rim = QColor(studio_theme.color("border_strong" if studio_theme.is_dark else "border"))
        outer_rim.setAlpha(185 if studio_theme.is_dark else 210)
        p.setPen(QPen(outer_rim, 1.0))
        p.setBrush(Qt.NoBrush)
        p.drawPath(clip)
        if studio_theme.is_dark:
            _CinemaPosterDelegate._paint_dark_specular_top_rim(p, rf, radius=16.0, alpha=48)
        p.end()


class CinemaPosterWall(QListView):
    """Native virtualized ``QListView(IconMode)`` poster wall with uniform item sizes and O(1) viewport layout."""

    height_changed = Signal(int)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setViewMode(QListView.IconMode)
        self.setResizeMode(QListView.Adjust)
        self.setMovement(QListView.Static)
        self.setUniformItemSizes(True)
        self.setGridSize(QSize(_CARD_W + 6, _CARD_H + 6))
        self.setSpacing(4)
        self.setMouseTracking(True)
        self.setFrameShape(QFrame.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.setVerticalScrollMode(QListView.ScrollPerPixel)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMinimumHeight(240)
        self._last_height = 0
        self._last_hover_index = QPersistentModelIndex()
        self._shut = False
        self._shimmer_clock = None
        self._shimmer_active = False
        self._shimmer_phase = -0.35
        self._shimmer_model_conns: list[tuple[object, object]] = []
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()

    @property
    def shimmer_active(self) -> bool:
        clk = self._shimmer_clock
        return bool(self._shimmer_active and clk is not None and getattr(clk, "active", False))

    @property
    def shimmer_phase(self) -> float:
        return self._shimmer_phase

    def skeleton_count(self) -> int:
        m = self.model()
        if m is None:
            return 0
        fn = getattr(m, "skeleton_count", None)
        if callable(fn):
            try:
                return int(fn())
            except (RuntimeError, ValueError, TypeError) as exc:
                _log.debug("skeleton_count query failed: %s", exc)
                return 0
        cnt = 0
        for row in range(m.rowCount()):
            it = m.data(m.index(row, 0), _CinemaGridModel.ITEM_ROLE)
            if it is not None and getattr(it, "key", "") == "__skeleton__":
                cnt += 1
        return cnt

    def set_skeletons(self, count: int = 12) -> None:
        m = self.model()
        if m is not None and hasattr(m, "set_skeletons"):
            m.set_skeletons(count)
            self.sync_height()
        self._sync_shimmer_state()

    def _motion_allowed(self) -> bool:
        if callable(_motion_enabled):
            try:
                return bool(_motion_enabled(self))
            except (RuntimeError, TypeError, AttributeError) as exc:
                _log.debug("motion_enabled check failed: %s", exc)
                return False
        return False

    def _disconnect_shimmer_model(self) -> None:
        for sig, slot in self._shimmer_model_conns:
            try:
                sig.disconnect(slot)
            except (RuntimeError, TypeError, AttributeError) as exc:
                _log.debug("disconnect shimmer signal failed: %s", exc)
        self._shimmer_model_conns.clear()

    def setModel(self, model) -> None:  # noqa: N802
        self._disconnect_shimmer_model()
        super().setModel(model)
        if model is not None:
            cb = self._sync_shimmer_state
            for sig_name in ("modelReset", "dataChanged", "rowsInserted", "rowsRemoved", "layoutChanged"):
                sig = getattr(model, sig_name, None)
                if sig is not None:
                    try:
                        sig.connect(cb)
                        self._shimmer_model_conns.append((sig, cb))
                    except (RuntimeError, TypeError, AttributeError) as exc:
                        _log.debug("connect shimmer signal %s failed: %s", sig_name, exc)
        self._sync_shimmer_state()

    def setItemDelegate(self, delegate) -> None:  # noqa: N802
        super().setItemDelegate(delegate)
        self._push_delegate_shimmer()

    def _push_delegate_shimmer(self) -> None:
        dlg = self.itemDelegate()
        fn = getattr(dlg, "set_shimmer_phase", None)
        if callable(fn):
            fn(self._shimmer_phase, animate=self._shimmer_active)

    def _skeleton_rows(self) -> list[int]:
        m = self.model()
        if m is None:
            return []
        rows: list[int] = []
        for row in range(m.rowCount()):
            it = m.data(m.index(row, 0), _CinemaGridModel.ITEM_ROLE)
            if it is not None and getattr(it, "key", "") == "__skeleton__":
                rows.append(row)
        return rows

    def visible_viewport_rect(self) -> QRect:
        """Return the portion of ``viewport()`` currently visible (clipped by enclosing scroll areas)."""
        vp = self.viewport()
        if vp is None:
            return QRect()
        vp_rect = vp.rect()
        if not vp_rect.isValid() or vp_rect.isEmpty():
            return QRect()
        vis = QRect(vp_rect)
        parent = self.parentWidget()
        while parent is not None:
            if isinstance(parent, QAbstractScrollArea):
                p_vp = parent.viewport()
                if p_vp is not None and p_vp.rect().isValid() and not p_vp.rect().isEmpty():
                    tl = vp.mapFrom(p_vp, p_vp.rect().topLeft())
                    br = vp.mapFrom(p_vp, p_vp.rect().bottomRight())
                    vis = vis.intersected(QRect(tl, br))
            parent = parent.parentWidget()
        if self.isVisible():
            vr = vp.visibleRegion().boundingRect()
            if vr.isValid() and not vr.isEmpty():
                vis = vis.intersected(vr)
        return vis

    def _visible_candidate_range(self, total: int, vis_rect: QRect) -> range:
        """Compute O(1) candidate row slice intersecting ``vis_rect`` using uniform grid geometry."""
        if total <= 0:
            return range(0)
        gs = self.gridSize()
        cell_w = gs.width() if (gs.isValid() and gs.width() > 0) else (_CARD_W + 6)
        cell_h = gs.height() if (gs.isValid() and gs.height() > 0) else (_CARD_H + 6)
        vp = self.viewport()
        avail_w = max(cell_w, (vp.width() if vp is not None and vp.width() > 0 else self.width()) or cell_w)
        cols = max(1, avail_w // cell_w)
        scroll_y = self.verticalScrollBar().value() if self.verticalScrollBar() is not None else 0
        top_y = max(0, scroll_y + vis_rect.top())
        bot_y = max(top_y, scroll_y + vis_rect.bottom())
        first_grid_row = max(0, (top_y // cell_h) - 1)
        last_grid_row = (bot_y // cell_h) + 2
        start_idx = max(0, first_grid_row * cols)
        end_idx = min(total, (last_grid_row + 1) * cols)
        return range(start_idx, end_idx)

    def visible_row_indices(
        self,
        rows: Sequence[int] | Sequence[QModelIndex] | None = None,
    ) -> list[int]:
        """Return model row indices whose ``visualRect`` intersects the visible viewport (O(1) when ``rows`` is None)."""
        m = self.model()
        if m is None:
            return []
        vis_rect = self.visible_viewport_rect()
        if not vis_rect.isValid() or vis_rect.isEmpty():
            return []
        total = m.rowCount()
        if total <= 0:
            return []
        candidates = self._visible_candidate_range(total, vis_rect) if rows is None else rows
        seen: set[int] = set()
        visible: list[int] = []
        for entry in candidates:
            if isinstance(entry, QModelIndex):
                if not entry.isValid():
                    continue
                row = entry.row()
                idx = entry
            else:
                row = int(entry)
                if not (0 <= row < total):
                    continue
                idx = m.index(row, 0)
            if row in seen:
                continue
            seen.add(row)
            rect = self.visualRect(idx)
            if rect.isValid() and rect.intersects(vis_rect):
                visible.append(row)
        return visible

    def repaint_visible_rows(
        self,
        rows: Sequence[int] | Sequence[QModelIndex] | None = None,
        *,
        pad: int = 4,
    ) -> list[int]:
        """Repaint only model rows whose ``visualRect`` intersects the visible viewport."""
        vp = self.viewport()
        m = self.model()
        if vp is None or m is None:
            return []
        vis_rect = self.visible_viewport_rect()
        if not vis_rect.isValid() or vis_rect.isEmpty():
            return []
        total = m.rowCount()
        if total <= 0:
            return []
        candidates = self._visible_candidate_range(total, vis_rect) if rows is None else rows
        seen: set[int] = set()
        repainted: list[int] = []
        dirty_rects: list[QRect] = []
        for entry in candidates:
            if isinstance(entry, QModelIndex):
                if not entry.isValid():
                    continue
                row = entry.row()
                idx = entry
            else:
                row = int(entry)
                if not (0 <= row < total):
                    continue
                idx = m.index(row, 0)
            if row in seen:
                continue
            seen.add(row)
            rect = self.visualRect(idx)
            if rect.isValid() and rect.intersects(vis_rect):
                clipped = rect.adjusted(-pad, -pad, pad, pad).intersected(vis_rect)
                if clipped.isValid() and not clipped.isEmpty():
                    dirty_rects.append(clipped)
                    repainted.append(row)
        if not dirty_rects:
            return []
        if len(dirty_rects) == 1:
            vp.update(dirty_rects[0])
        else:
            region = QRegion()
            for dr in dirty_rects:
                region = region.united(dr)
            vp.update(region)
        return repainted

    def dataChanged(self, topLeft: QModelIndex, bottomRight: QModelIndex, roles=()) -> None:  # noqa: N802
        """Skip off-viewport repaints for fixed-size poster cells whose ``visualRect`` does not intersect viewport."""
        m = self.model()
        if m is None or not topLeft.isValid() or not bottomRight.isValid():
            super().dataChanged(topLeft, bottomRight, roles)
            return
        if not self.uniformItemSizes() and roles and Qt.SizeHintRole in roles:
            super().dataChanged(topLeft, bottomRight, roles)
            return
        r0 = max(0, min(topLeft.row(), bottomRight.row()))
        r1 = min(m.rowCount() - 1, max(topLeft.row(), bottomRight.row()))
        if r0 <= r1:
            self.repaint_visible_rows(range(r0, r1 + 1), pad=4)

    def _stop_shimmer(self) -> None:
        was_active = self._shimmer_active
        self._shimmer_active = False
        clk = self._shimmer_clock
        if clk is not None and _qt_valid(clk):
            try:
                clk.set_active(False)
            except (RuntimeError, AttributeError) as exc:
                _log.debug("shimmer clock deactivate failed: %s", exc)
        self._push_delegate_shimmer()
        if was_active:
            try:
                vp = self.viewport()
                if vp is not None:
                    vis_rect = self.visible_viewport_rect()
                    if vis_rect.isValid() and not vis_rect.isEmpty():
                        vp.update(vis_rect)
                    else:
                        vp.update()
            except RuntimeError:
                pass

    def _sync_shimmer_state(self, *_args) -> None:
        if self._shut:
            self._stop_shimmer()
            return
        should_run = (
            self.isVisible()
            and self.skeleton_count() > 0
            and self._motion_allowed()
            and callable(_bind_frame_clock)
        )
        if not should_run:
            self._stop_shimmer()
            return
        # Re-resolve window_frame_clock if widget was recently mounted into a window.
        if self._shimmer_clock is None:
            self._shimmer_clock = _bind_frame_clock(self, self._on_shimmer_frame)
        elif callable(_window_frame_clock):
            win_clk = _window_frame_clock(self)
            cur_clk = getattr(self._shimmer_clock, "_clock", None)
            if win_clk is not None and win_clk is not cur_clk:
                self._shimmer_clock.close()
                self._shimmer_clock = _bind_frame_clock(self, self._on_shimmer_frame)
        self._shimmer_active = True
        self._push_delegate_shimmer()
        self._shimmer_clock.set_active(True)

    def _on_shimmer_frame(self, now: float) -> None:
        if self._shut or not self.isVisible() or not self._motion_allowed():
            self._stop_shimmer()
            return
        skel_rows = self._skeleton_rows()
        if not skel_rows:
            self._stop_shimmer()
            return
        self._shimmer_phase = -0.35 + ((float(now) / 1.35) % 1.0) * 1.70
        self._push_delegate_shimmer()
        try:
            self.repaint_visible_rows(skel_rows, pad=2)
        except RuntimeError:
            self._stop_shimmer()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._sync_shimmer_state()

    def hideEvent(self, event) -> None:  # noqa: N802
        self._stop_shimmer()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._stop_shimmer()
        super().closeEvent(event)

    def shutdown(self) -> None:
        self._shut = True
        self._stop_shimmer()
        clk = self._shimmer_clock
        self._shimmer_clock = None
        if clk is not None and _qt_valid(clk):
            try:
                clk.close()
            except (RuntimeError, AttributeError) as exc:
                _log.debug("shimmer clock close failed: %s", exc)
        self._disconnect_shimmer_model()
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            try:
                unbind()
            except (RuntimeError, TypeError) as exc:
                _log.debug("poster wall theme unbind failed: %s", exc)

    def apply_theme(self) -> None:
        if getattr(self, "_shut", False):
            return
        try:
            dlg = self.itemDelegate()
            if dlg is not None and hasattr(dlg, "apply_theme"):
                dlg.apply_theme()
            self._sync_shimmer_state()
            vp = self.viewport()
            if vp is not None:
                vis_rect = self.visible_viewport_rect()
                if vis_rect.isValid() and not vis_rect.isEmpty():
                    vp.update(vis_rect)
                else:
                    vp.update()
            self.update()
        except RuntimeError:
            unbind = getattr(self, "_unbind_theme", None)
            if callable(unbind):
                unbind()

    def exec_context_menu(
        self,
        global_pos: QPoint,
        actions: Sequence[tuple[str, Callable[[], object] | None]],
    ) -> None:
        """Display a transient context menu on ``self`` and deterministically dispose it via ``deleteLater()``."""
        if not actions:
            return
        menu = QMenu(self)
        try:
            for label, callback in actions:
                if label == "---":
                    menu.addSeparator()
                    continue
                act = menu.addAction(str(label))
                if callable(callback):
                    act.triggered.connect(lambda _checked=False, cb=callback: cb())
            menu.exec(global_pos)
        finally:
            menu.hide()
            menu.deleteLater()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        super().mouseMoveEvent(event)
        dlg = self.itemDelegate()
        if hasattr(dlg, "set_hover_pos"):
            pos = event.position()
            dlg.set_hover_pos(pos)
            idx = self.indexAt(pos.toPoint())
            dirty: list[QModelIndex] = []
            if self._last_hover_index.isValid():
                prev_idx = QModelIndex(self._last_hover_index)
                if prev_idx != idx:
                    dirty.append(prev_idx)
            if idx.isValid():
                dirty.append(idx)
            if dirty:
                self.repaint_visible_rows(dirty, pad=4)
            self._last_hover_index = QPersistentModelIndex(idx) if idx.isValid() else QPersistentModelIndex()

    def leaveEvent(self, event) -> None:  # noqa: N802
        super().leaveEvent(event)
        dlg = self.itemDelegate()
        if hasattr(dlg, "set_hover_pos"):
            dlg.set_hover_pos(None)
            if self._last_hover_index.isValid():
                prev_idx = QModelIndex(self._last_hover_index)
                self._last_hover_index = QPersistentModelIndex()
                self.repaint_visible_rows((prev_idx,), pad=4)
                return
            vp = self.viewport()
            if vp is not None:
                vis_rect = self.visible_viewport_rect()
                if vis_rect.isValid() and not vis_rect.isEmpty():
                    vp.update(vis_rect)

    def sync_height(self) -> int:
        """Report a bounded viewport height without ever locking full-content widget expansion.

        Native ``QListView`` viewport virtualization scrolls 2,000+ posters internally via
        ``verticalScrollBar()`` with O(1) uniform-grid layout cost.
        """
        m = self.model()
        cnt = m.rowCount() if m is not None else 0
        gs = self.gridSize()
        cell_w = max(120, gs.width() if gs.isValid() and gs.width() > 0 else (_CARD_W + 6))
        cell_h = max(160, gs.height() if gs.isValid() and gs.height() > 0 else (_CARD_H + 6))
        vp = self.viewport()
        avail_w = max(cell_w, (vp.width() if vp is not None and vp.width() > 0 else self.width()) or (cell_w * 5))
        cols = max(1, avail_w // cell_w)
        rows = max(1, (cnt + cols - 1) // cols) if cnt > 0 else 1
        natural = max(320, rows * cell_h + 16)
        vp_h = vp.height() if vp is not None else 0
        cap_h = max(cell_h * 2 + 24, vp_h)
        bounded = min(natural, cap_h)
        if bounded != self._last_height:
            self._last_height = bounded
            self.height_changed.emit(bounded)
        return bounded

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)


_AutoHeightPosterListView = CinemaPosterWall
