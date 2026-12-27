"""Command Palette overlay widget with multi-token fuzzy/alias search, MRU boost & OS shortcut badges."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import inspect
import logging
import re
import sys
import weakref

from PySide6.QtCore import QEasingCurve, QEvent, QObject, QRect, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QPainter
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .motion import animate_property, animate_spring, motion_enabled, spring_curve
from .theme import mono_font, studio_theme, wcag_contrast_ratio as _wcag_contrast

_log = logging.getLogger("cozone.studio.palette")

CommandCallback = Callable[[], object]
CommandEntry = tuple[str, str, CommandCallback]

UNIFIED_VIDEO_SHORTCUTS: tuple[tuple[str, str, str], ...] = (
    ("M", "静音", "视频静音 / 取消静音"),
    ("B", "书签", "添加进度书签"),
    ("X", "减速", "播放倍速减慢"),
    ("C", "加速", "播放倍速加快"),
    ("Z", "重置倍速", "恢复 1.0x 默认倍速"),
)
UNIFIED_VIDEO_SHORTCUT_HINT = "M 静音 · B 书签 · X/C/Z 倍速"

_FOOTER_TEMPLATE = "> 命令  @ 任务  # 作品  ! 设置  ? 平台   ·   ↑↓ 选择  Enter 执行  Ctrl+K 面板"
_MAX_VISIBLE_ENTRIES = 64
_MAX_RECENT_COMMANDS = 16
_DESTRUCTIVE_LABEL_TOKENS = ("清空", "删除全部", "重置全部")
_DESTRUCTIVE_QUERY_INTENTS = ("清空", "清除", "clear", "qk", "qingkong")


def _is_destructive_command_label(label: str) -> bool:
    txt = str(label or "").strip()
    if not txt or txt.startswith(("取消 · ", "确认清空 · ")):
        return False
    return any(tok in txt for tok in _DESTRUCTIVE_LABEL_TOKENS)


def _query_has_destructive_intent(query: str) -> bool:
    low = str(query or "").strip().lower()
    if not low:
        return False
    return any(tok in low for tok in _DESTRUCTIVE_QUERY_INTENTS)

_SHORTCUT_BADGE_RE = re.compile(
    r"^\s*(?:(?:Ctrl|Cmd|Command|Alt|Option|Shift|F(?:1[0-2]|[1-9])|Esc|Enter|Return)(?![A-Za-z])|[⌘⌥⇧])",
    re.IGNORECASE,
)
_SINGLE_KEY_BADGE_RE = re.compile(r"^\s*[A-Z](?:\s*/\s*[A-Z]){0,3}\s*$")
_WORD_SEP_CHARS = frozenset(" ·/+-_()[]|:·，、")
_WORKSPACE_EXACT_LABELS: frozenset[str] = frozenset({
    "影院",
    "直播",
    "音乐",
    "采集工作区",
    "电子书",
})
_SUBVIEW_EXACT_LABELS: frozenset[str] = frozenset({
    "采集",
    "全网搜源",
    "网页嗅探",
    "传输",
    "订阅追更",
    "作品库",
    "热映片库",
    "在线播放",
    "追剧与历史",
    "免登片源",
    "频道热播",
    "我的收藏",
    "源管理",
    "在线音乐",
    "音乐下载",
    "聚合书城",
    "离线书架",
    "正在阅读",
    "书源与导出",
})
_SUBVIEW_PREFIXES: tuple[str, ...] = (
    "影院 · ",
    "直播 · ",
    "音乐 · ",
    "采集 · ",
    "电子书 · ",
)
_WS_SHORTCUT_RE = re.compile(r"^\s*(?:Ctrl\+Shift\+|⌘⇧)[1-5]\s*$", re.IGNORECASE)
_SUBVIEW_SHORTCUT_RE = re.compile(r"^\s*(?:Ctrl\+|⌘)[1-6]\s*$", re.IGNORECASE)


def _pick_wcag_token(fg_role: str, bg_role: str, *, fallback_role: str = "text", min_ratio: float = 4.5) -> str:
    bg_col = QColor(studio_theme.token(bg_role))
    for role in (fg_role, fallback_role, "text"):
        tok = studio_theme.token(role)
        if _wcag_contrast(QColor(tok), bg_col) >= min_ratio:
            return tok
    return studio_theme.token("text")


def _safe_delete_later(obj: object | None) -> None:
    if obj is None:
        return
    if isinstance(obj, QObject):
        try:
            from shiboken6 import isValid

            if not isValid(obj):
                return
        except (ImportError, TypeError):
            _log.debug("shiboken6 有效性检查不可用，改用直接清理", exc_info=True)
    fn = getattr(obj, "deleteLater", None)
    if callable(fn):
        try:
            fn()
        except RuntimeError:
            _log.debug("命令面板子控件释放时对象已销毁", exc_info=True)


def sync_video_shortcut_hint(label: str, hint: str) -> str:
    """Normalize legacy video shortcut hints to unified v1.4.0 bindings (M=静音, B=书签, X/C/Z=倍速)."""
    lbl = str(label or "").strip()
    h = str(hint or "").strip()
    if not h:
        return h
    low_lbl = lbl.lower()
    low_h = h.lower()
    if ("书签" in lbl or "bookmark" in low_lbl) and (
        "(m)" in low_h or "ctrl+b" in low_h or "⌘b" in low_h or h.upper() == "M"
    ):
        return "B"
    if ("静音" in lbl or "mute" in low_lbl) and (
        "shift+m" in low_h or "⇧m" in low_h or "(m)" in low_h
    ):
        return "M"
    if ("倍速" in lbl or "speed" in low_lbl or "rate" in low_lbl) and (
        "c 切换" in h or "(c)" in low_h or "倍速（c" in low_h or "长按三倍速" in h
    ):
        return "X/C/Z"
    return h


def classify_command_entry(label: str, hint: str = "") -> tuple[str, str, str]:
    """Classify a command entry into ``(tier, group_label, badge_text)`` for two-tier palette display."""
    lbl = str(label or "").strip()
    h = str(hint or "").strip()
    if lbl.startswith(("取消 · ", "确认清空 · ")):
        return ("confirm", "确认操作", "")
    if lbl.startswith(("@ ", "# ", "! ", "? ")):
        return ("semantic", "快捷检索", "")
    if lbl in _WORKSPACE_EXACT_LABELS or _WS_SHORTCUT_RE.match(h):
        return ("workspace", "工作区", "工作区")
    if (
        lbl.startswith(_SUBVIEW_PREFIXES)
        or lbl in _SUBVIEW_EXACT_LABELS
        or _SUBVIEW_SHORTCUT_RE.match(h)
        or h.startswith(_SUBVIEW_PREFIXES)
    ):
        return ("subview", "子视图", "子视图")
    return ("utility", "工具与设置", "工具")

# Pure-stdlib lightweight keyword & pinyin/acronym alias table for core Chinese terms.
KEYWORD_ALIASES: Mapping[str, tuple[str, ...]] = {
    # Core workspace & power-action aliases
    "yy": ("影院",),
    "yingyuan": ("影院",),
    "cinema": ("影院",),
    "vod": ("影院",),
    "zb": ("直播",),
    "zhibo": ("直播",),
    "live": ("直播",),
    "iptv": ("直播",),
    "yyg": ("音乐",),
    "yinyue": ("音乐",),
    "music": ("音乐",),
    "cj": ("采集",),
    "caiji": ("采集",),
    "grab": ("采集",),
    "capture": ("采集",),
    "sz": ("控制中心", "设置"),
    "shezhi": ("控制中心", "设置"),
    "kzzx": ("控制中心",),
    "kz": ("控制中心",),
    "settings": ("控制中心", "设置"),
    "control": ("控制中心",),
    "zt": ("主题",),
    "zhuti": ("主题",),
    "qhzt": ("切换主题", "主题"),
    "theme": ("主题",),
    "bf": ("备份", "配置备份", "备份包"),
    "beifen": ("备份", "配置备份", "备份包"),
    "pzbf": ("配置备份", "备份"),
    "backup": ("备份", "配置备份", "备份包"),
    "zd": ("诊断", "健康检测", "探测"),
    "zhenduan": ("诊断", "健康检测"),
    "diag": ("诊断", "健康检测", "探测"),
    "diagnostics": ("诊断", "健康检测"),
    # Theme presets
    "ss": ("深色",),
    "shense": ("深色",),
    "dark": ("深色", "obsidian"),
    "obsidian": ("深色", "obsidian"),
    "wylh": ("午夜冷灰",),
    "wuye": ("午夜冷灰",),
    "lenghui": ("午夜冷灰",),
    "midnight": ("午夜冷灰", "midnight"),
    "qs": ("浅色",),
    "qianse": ("浅色",),
    "light": ("浅色", "alabaster"),
    "alabaster": ("浅色", "alabaster"),
    "nz": ("暖纸",),
    "nuanzhi": ("暖纸",),
    "paper": ("暖纸", "paper"),
    "warm": ("暖纸", "warm"),
    # Secondary pages & actions
    "hf": ("恢复",),
    "huifu": ("恢复",),
    "restore": ("恢复",),
    "import": ("恢复", "导入"),
    "dc": ("导出",),
    "daochu": ("导出",),
    "export": ("导出",),
    "jk": ("健康检测", "探测", "健康"),
    "jiankang": ("健康检测", "健康"),
    "health": ("健康检测", "探测", "健康"),
    "probe": ("探测", "健康检测"),
    "zh": ("账号",),
    "zhanghao": ("账号",),
    "account": ("账号",),
    "accounts": ("账号",),
    "login": ("账号", "登录"),
    "qwss": ("全网搜源",),
    "souyuan": ("搜源",),
    "discover": ("搜源",),
    "wyxt": ("网页嗅探",),
    "xiutan": ("嗅探",),
    "sniff": ("嗅探",),
    "cs": ("传输",),
    "chuanshu": ("传输",),
    "transfers": ("传输",),
    "dy": ("订阅",),
    "dyzg": ("订阅追更",),
    "dingyue": ("订阅",),
    "subscriptions": ("订阅",),
    "zpk": ("作品库",),
    "zuopinku": ("作品库",),
    "library": ("作品库",),
    "ql": ("清理",),
    "qingli": ("清理",),
    "clean": ("清理",),
    "dl": ("代理",),
    "daili": ("代理",),
    "proxy": ("代理",),
    "kjj": ("快捷键",),
    "shortcut": ("快捷键",),
    "tz": ("通知",),
    "tongzhi": ("通知",),
    "gx": ("更新",),
    "gengxin": ("更新",),
    "update": ("更新",),
    "ygl": ("源管理", "源"),
    "yuanguanli": ("源管理",),
    "source": ("源", "片源"),
    "sources": ("源", "片源"),
    # Deep-jump sections & live media transport aliases
    "zzbf": ("正在播放",),
    "bofang": ("正在播放", "播放"),
    "bdsc": ("本地与收藏",),
    "shoucang": ("收藏", "本地与收藏", "我的收藏"),
    "sc": ("收藏", "本地与收藏", "我的收藏"),
    "zj": ("追剧", "追剧与历史"),
    "zhuiju": ("追剧", "追剧与历史"),
    "lishi": ("历史", "追剧与历史"),
    "ls": ("历史", "追剧与历史"),
    "wdsc": ("我的收藏",),
    "pip": ("画中画", "小窗"),
    "hzh": ("画中画", "小窗"),
    "xc": ("小窗", "画中画"),
    "meiti": ("媒体",),
    "mt": ("媒体",),
    "ssls": ("搜索历史",),
    # Unified v1.4.0 video playback shortcut aliases (M=静音, B=书签, X/C/Z=倍速)
    "jy": ("静音",),
    "jingyin": ("静音",),
    "mute": ("静音",),
    "sq": ("书签",),
    "shuqian": ("书签",),
    "bookmark": ("书签",),
    "bs": ("倍速",),
    "beisu": ("倍速",),
    "speed": ("倍速", "减速", "加速"),
    "rate": ("倍速",),
    "jiansu": ("减速", "倍速"),
    "jiasu": ("加速", "倍速"),
    "xcz": ("倍速", "X/C/Z"),
}

# Short aliases whose meaning is explicitly disambiguated in KEYWORD_ALIASES (e.g. yy=影院 vs yyg=音乐).
_DISAMBIGUATED_SHORT_KEYS = frozenset({"yy", "yyg"})

# Compact pure-stdlib CJK initial consonant map for general Chinese command labels.
_CJK_INITIAL_MAP: Mapping[str, str] = {
    "影": "y", "院": "y", "直": "z", "播": "b", "音": "y", "乐": "y", "采": "c", "集": "j",
    "控": "k", "制": "z", "中": "z", "心": "x", "设": "s", "置": "z", "主": "z", "题": "t",
    "深": "s", "浅": "q", "色": "s", "午": "w", "夜": "y", "冷": "l", "灰": "h", "暖": "n",
    "纸": "z", "备": "b", "份": "f", "恢": "h", "复": "f", "导": "d", "出": "c", "入": "r",
    "配": "p", "包": "b", "诊": "z", "断": "d", "健": "j", "康": "k", "检": "j", "测": "c",
    "探": "t", "连": "l", "通": "t", "账": "z", "号": "h", "会": "h", "员": "y", "登": "d",
    "录": "l", "全": "q", "网": "w", "搜": "s", "源": "y", "管": "g", "理": "l", "免": "m",
    "片": "p", "页": "y", "嗅": "x", "传": "c", "输": "s", "订": "d", "阅": "y", "追": "z",
    "更": "g", "新": "x", "作": "z", "品": "p", "库": "k", "清": "q", "查": "c", "重": "c",
    "暂": "z", "停": "t", "继": "j", "续": "x", "下": "x", "载": "z", "浮": "f", "条": "t",
    "快": "k", "捷": "j", "键": "j", "切": "q", "换": "h", "打": "d", "开": "k", "关": "g",
    "闭": "b", "络": "l", "代": "d", "脱": "t", "敏": "m", "生": "s", "成": "c", "平": "p",
    "台": "t", "工": "g", "区": "q", "列": "l", "表": "b", "频": "p", "道": "d", "视": "s",
    "聚": "j", "合": "h", "迁": "q", "移": "y", "知": "z", "当": "d", "前": "q",
    "版": "b", "本": "b", "目": "m", "专": "z", "正": "z", "在": "z", "放": "f",
    "地": "d", "与": "y", "收": "s", "藏": "c", "剧": "j", "历": "l", "史": "s",
    "我": "w", "的": "d", "媒": "m", "体": "t", "画": "h", "小": "x", "窗": "c",
    "曲": "q", "母": "m", "带": "d", "一": "y", "上": "s", "静": "j",
    "书": "s", "签": "q", "倍": "b", "速": "s", "减": "j", "加": "j",
    "进": "j", "度": "d", "添": "t", "取": "q", "消": "x", "慢": "m",
    "快": "k", "总": "z", "览": "l",
}

_URL_OR_SHARE_HINTS: tuple[str, ...] = (
    "http://",
    "https://",
    "magnet:?",
    "ed2k://",
    "pan.baidu.com",
    "pan.quark.cn",
    "pan.uc.cn",
    "drive.uc.cn",
    "115.com",
    "115cdn.com",
    "123pan.com",
    "123pan.cn",
    "123684.com",
    "123865.com",
    "123912.com",
    "alipan.com",
    "aliyundrive.com",
    "pan.xunlei.com",
    "lanzou",
    "y.qq.com",
    "music.163.com",
    "pan点",
    "提取码",
    "解压码",
    "解压密码",
    ".m3u8",
    ".m3u",
)

_EPHEMERAL_RECENT_PREFIXES: tuple[str, ...] = (
    "@ ",
    "# ",
    "最近搜索 · ",
    "在影院搜影片",
    "在音乐搜",
    "全网三源齐搜",
    "在音乐下载器打开链接",
    "立即加入传输队列",
    "预览网盘目录并选文件下载",
    "提取网页内全部网盘",
    "通用采集下载",
    "在影院直接播放该流",
    "前往直播源管理",
)


def looks_like_url_or_share(text: str) -> bool:
    """Pure-stdlib fast check for pasted URLs or netdisk/music/stream share text."""
    low = str(text or "").strip().lower()
    if not low:
        return False
    return any(h in low for h in _URL_OR_SHARE_HINTS)


def format_shortcut_hint(hint: str, *, platform: str | None = None) -> str:
    """Format shortcut modifiers for display (⌘ / ⌥ / ⇧ on darwin; keep Ctrl / Alt / Shift on Windows)."""
    text = str(hint or "")
    if not text:
        return ""
    plat = sys.platform if platform is None else str(platform)
    if plat != "darwin":
        return text
    out = re.sub(r"(?<![A-Za-z])(?:Ctrl|Cmd|Command)\s*\+\s*", "⌘", text, flags=re.IGNORECASE)
    out = re.sub(r"(?<![A-Za-z])(?:Alt|Option)\s*\+\s*", "⌥", out, flags=re.IGNORECASE)
    out = re.sub(r"(?<![A-Za-z])Shift\s*\+\s*", "⇧", out, flags=re.IGNORECASE)
    out = re.sub(r"(?<![A-Za-z])(?:Ctrl|Cmd|Command)(?![A-Za-z])", "⌘", out, flags=re.IGNORECASE)
    out = re.sub(r"(?<![A-Za-z])(?:Alt|Option)(?![A-Za-z])", "⌥", out, flags=re.IGNORECASE)
    out = re.sub(r"(?<![A-Za-z])Shift(?![A-Za-z])", "⇧", out, flags=re.IGNORECASE)
    return out


def _is_shortcut_badge(hint: str) -> bool:
    return bool(hint and (_SHORTCUT_BADGE_RE.search(hint) or _SINGLE_KEY_BADGE_RE.match(hint)))


def _cjk_initials(text: str) -> str:
    out: list[str] = []
    for ch in text:
        mapped = _CJK_INITIAL_MAP.get(ch)
        if mapped:
            out.append(mapped)
        elif ch.isascii() and ch.isalnum():
            out.append(ch.lower())
    return "".join(out)


def _tightest_subsequence_gap(needle: str, hay: str) -> tuple[int, int] | None:
    """Return (start_index, skipped_chars) for the most compact subsequence match of needle in hay."""
    if len(needle) > len(hay) or not needle:
        return None
    first = needle[0]
    best: tuple[int, int] | None = None
    start = hay.find(first)
    while start != -1:
        pos = start
        matched = True
        for ch in needle[1:]:
            nxt = hay.find(ch, pos + 1)
            if nxt == -1:
                matched = False
                break
            pos = nxt
        if matched:
            gap = (pos - start + 1) - len(needle)
            if best is None or gap < best[1]:
                best = (start, gap)
                if gap == 0:
                    break
        start = hay.find(first, start + 1)
    return best


def _text_match_score(needle: str, hay: str, *, scale: float = 1.0, allow_subseq: bool = True) -> int:
    if not needle or not hay:
        return 0
    if needle == hay:
        return int(150 * scale)
    if hay.startswith(needle):
        return int(132 * scale)
    pos = hay.find(needle)
    if pos >= 0:
        if pos > 0 and hay[pos - 1] in _WORD_SEP_CHARS:
            return int(120 * scale)
        return int(max(86, 108 - min(20, pos)) * scale)
    if not allow_subseq or len(needle) < 2:
        return 0
    sub = _tightest_subsequence_gap(needle, hay)
    if sub is None:
        return 0
    start_idx, gap = sub
    has_cjk = any(ord(c) >= 0x4E00 for c in needle)
    max_gap = max(8, len(needle) * 4) if has_cjk else max(4, len(needle) * 2)
    if gap > max_gap:
        return 0
    raw = max(32, 74 - gap * 4 - min(14, start_idx * 2))
    return int(raw * scale)


def _score_token(
    token: str,
    label_low: str,
    hint_low: str,
    disp_hint_low: str,
    label_init: str,
    hint_init: str,
) -> int:
    best = max(
        _text_match_score(token, label_low, scale=1.0, allow_subseq=True),
        _text_match_score(token, hint_low, scale=0.82, allow_subseq=True),
        _text_match_score(token, disp_hint_low, scale=0.82, allow_subseq=True),
    )

    # Exact alias expansion (e.g. yy -> 影院, zb -> 直播, yyg -> 音乐, sz -> 控制中心, zt -> 主题, bf -> 备份, zd -> 诊断)
    direct_targets = KEYWORD_ALIASES.get(token)
    if direct_targets:
        for target in direct_targets:
            t_low = target.lower()
            best = max(
                best,
                _text_match_score(t_low, label_low, scale=0.96, allow_subseq=False),
                _text_match_score(t_low, hint_low, scale=0.78, allow_subseq=False),
            )

    # Prefix alias expansion for partially typed romanized pinyin/English terms (len >= 3)
    if len(token) >= 3 and token.isascii() and token.isalpha():
        for alias_key, targets in KEYWORD_ALIASES.items():
            if alias_key != token and alias_key.startswith(token):
                for target in targets:
                    t_low = target.lower()
                    best = max(
                        best,
                        _text_match_score(t_low, label_low, scale=0.84, allow_subseq=False),
                        _text_match_score(t_low, hint_low, scale=0.68, allow_subseq=False),
                    )

    # General CJK character initial acronym matching
    if len(token) >= 2 and token.isascii() and token.isalnum() and token not in _DISAMBIGUATED_SHORT_KEYS:
        if label_init:
            if token == label_init:
                best = max(best, 118)
            elif label_init.startswith(token):
                best = max(best, 102)
            elif token in label_init:
                best = max(best, 90)
        if hint_init and token in hint_init:
            best = max(best, 72)

    return best


def score_command_match(
    query: str,
    label: str,
    hint: str = "",
    *,
    platform: str | None = None,
) -> int:
    """Compute relevance score (>0 matches, 0 rejects) supporting multi-token, subsequence & CJK aliases."""
    q_norm = (query or "").strip().lower()
    if not q_norm:
        return 1
    tokens = [tok for tok in q_norm.split() if tok]
    if not tokens:
        return 1

    label_low = (label or "").lower()
    hint_low = (hint or "").lower()
    disp_hint_low = format_shortcut_hint(hint, platform=platform).lower()
    label_init = _cjk_initials(label or "")
    hint_init = _cjk_initials(hint or "")

    total = 0
    for tok in tokens:
        sc = _score_token(tok, label_low, hint_low, disp_hint_low, label_init, hint_init)
        if sc <= 0:
            return 0
        total += sc

    if len(tokens) > 1:
        joined = " ".join(tokens)
        if joined in label_low:
            total += 25
        elif joined in hint_low:
            total += 14
    return total


def _has_static_attr(obj: object, name: str) -> bool:
    if obj is None:
        return False
    try:
        return inspect.getattr_static(obj, name) is not None
    except (AttributeError, TypeError):
        return False


def _resolve_active_video_player(win: object) -> object | None:
    if win is None:
        return None
    inst_dict = getattr(win, "__dict__", {}) or {}
    ws = str(inst_dict.get("_current_workspace", "") or "")
    page_order = ("_page_live", "_page_cinema") if ws == "live" else ("_page_cinema", "_page_live")
    for attr in page_order:
        page = inst_dict.get(attr)
        if page is None:
            continue
        player = getattr(page, "player", None)
        if player is not None:
            return player
    direct_player = inst_dict.get("player")
    if direct_player is not None:
        return direct_player
    if _has_static_attr(win, "player"):
        return getattr(win, "player", None)
    return None


def _invoke_quick_help(win: object) -> None:
    if win is None:
        return
    toggle_fn = getattr(win, "_toggle_quick_help", None)
    if callable(toggle_fn):
        toggle_fn()
        return
    qh = getattr(win, "quick_help", None)
    popup_fn = getattr(qh, "popup", None) if qh is not None else None
    if callable(popup_fn):
        popup_fn()


def _invoke_video_shortcut(win: object, action: str) -> None:
    if action == "help":
        _invoke_quick_help(win)
        return
    player = _resolve_active_video_player(win)
    if player is not None:
        if action == "mute":
            fn = getattr(player, "toggle_mute", None)
            if callable(fn):
                fn()
                return
        elif action == "bookmark":
            fn = getattr(player, "add_bookmark", None)
            if callable(fn):
                fn()
                return
        elif action == "speed_down":
            fn = getattr(player, "_step_rate", None)
            if callable(fn):
                fn(-1)
                return
        elif action == "speed_up":
            fn = getattr(player, "_step_rate", None)
            if callable(fn):
                fn(1)
                return
        elif action == "speed_reset":
            reset_fn = getattr(player, "reset_rate", None)
            if callable(reset_fn):
                reset_fn()
                return
            rates = getattr(player, "_RATES", None)
            apply_fn = getattr(player, "_apply_current_rate", None)
            if isinstance(rates, (list, tuple)) and 1.0 in rates and callable(apply_fn):
                player._rate_idx = list(rates).index(1.0)
                apply_fn()
                return
    _invoke_quick_help(win)


def _call_switch_workspace(win: object, ws_id: str, *, target_page: str | None = None) -> None:
    fn = getattr(win, "switch_workspace", None)
    if not callable(fn):
        return
    if target_page is not None:
        try:
            fn(ws_id, target_page=target_page)
            return
        except TypeError:
            pass
    fn(ws_id)


def _jump_workspace_page(win: object, ws_id: str, page_key: str) -> None:
    sw_ws = getattr(win, "switch_workspace", None)
    if callable(sw_ws):
        try:
            sw_ws(ws_id, target_page=page_key)
            return
        except TypeError:
            sw_ws(ws_id)
    sw_pg = getattr(win, "switch_page", None)
    if callable(sw_pg):
        sw_pg(page_key)


def _invoke_health_check(win: object) -> None:
    for direct in ("run_health_check", "trigger_health_check", "health_check"):
        fn = getattr(win, direct, None)
        if callable(fn):
            fn()
            return
    sw_pg = getattr(win, "switch_page", None)
    if callable(sw_pg):
        sw_pg("control")
    pc = getattr(win, "page_control", None)
    if pc is not None:
        sel = getattr(pc, "select_tab", None)
        if callable(sel):
            sel("health")
        for p_attr in ("_run_health_probe", "run_health_probe", "refresh_health_and_updates"):
            p_fn = getattr(pc, p_attr, None)
            if callable(p_fn):
                p_fn()
                return
    host_obj = getattr(win, "host", None)
    probe_fn = getattr(host_obj, "start_health_probe", None)
    if callable(probe_fn):
        probe_fn()


def _invoke_diagnostics(win: object) -> None:
    for direct in ("build_diagnostics", "trigger_diagnostics"):
        fn = getattr(win, direct, None)
        if callable(fn):
            fn()
            return
    sw_pg = getattr(win, "switch_page", None)
    if callable(sw_pg):
        sw_pg("control")
    pc = getattr(win, "page_control", None)
    if pc is not None:
        sel = getattr(pc, "select_tab", None)
        if callable(sel):
            sel("health")
        for d_attr in ("_build_diagnostics", "build_diagnostics"):
            d_fn = getattr(pc, d_attr, None)
            if callable(d_fn):
                d_fn()
                return


def _invoke_config_backup(win: object) -> None:
    for direct in ("export_config_capsule", "export_config_backup", "backup_config"):
        fn = getattr(win, direct, None)
        if callable(fn):
            fn()
            return
    sw_pg = getattr(win, "switch_page", None)
    if callable(sw_pg):
        sw_pg("control")
    pc = getattr(win, "page_control", None)
    if pc is not None:
        sel = getattr(pc, "select_tab", None)
        if callable(sel):
            sel("health")
        for b_attr in ("export_config_capsule", "_export_config_backup", "export_config_backup"):
            b_fn = getattr(pc, b_attr, None)
            if callable(b_fn):
                b_fn()
                return


def _invoke_config_restore(win: object) -> None:
    for direct in ("import_config_capsule", "import_config_backup", "restore_config"):
        fn = getattr(win, direct, None)
        if callable(fn):
            fn()
            return
    sw_pg = getattr(win, "switch_page", None)
    if callable(sw_pg):
        sw_pg("control")
    pc = getattr(win, "page_control", None)
    if pc is not None:
        sel = getattr(pc, "select_tab", None)
        if callable(sel):
            sel("health")
        for r_attr in ("import_config_capsule", "_import_config_backup", "import_config_backup"):
            r_fn = getattr(pc, r_attr, None)
            if callable(r_fn):
                r_fn()
                return


def build_default_window_commands(win: object) -> list[tuple[str, str, Callable[[], None]]]:
    """Discover quick-jump commands on a host window using safe non-hydrating attribute checks."""
    if win is None:
        return []
    cmds: list[tuple[str, str, Callable[[], None]]] = []

    has_ws = callable(getattr(win, "switch_workspace", None))
    has_pg = callable(getattr(win, "switch_page", None))

    # 1. All 5 primary workspaces (影院 / 直播 / 音乐 / 采集 / 电子书)
    if has_ws:
        cmds.extend([
            ("影院", "Ctrl+Shift+1", lambda w=win: _call_switch_workspace(w, "cinema")),
            ("直播", "Ctrl+Shift+2", lambda w=win: _call_switch_workspace(w, "live")),
            ("音乐", "Ctrl+Shift+3", lambda w=win: _call_switch_workspace(w, "music", target_page="music_discover")),
            ("采集", "Ctrl+Shift+4", lambda w=win: _call_switch_workspace(w, "grab")),
            ("电子书", "Ctrl+Shift+5", lambda w=win: _call_switch_workspace(w, "ebook")),
        ])

    if has_ws or has_pg:
        cmds.extend([
            ("直播 · 源管理", "直播频道与源列表", lambda w=win: _jump_workspace_page(w, "live", "live_sources")),
            ("直播 · 我的收藏", "常看电视频道与电台收藏", lambda w=win: _jump_workspace_page(w, "live", "live_fav")),
            ("影院 · 免登片源", "影视聚合源管理", lambda w=win: _jump_workspace_page(w, "cinema", "cinema_sources")),
            ("影院 · 追剧与历史", "追剧单与观看进度续播", lambda w=win: _jump_workspace_page(w, "cinema", "cinema_watchlist")),
            ("音乐 · 音乐下载", "聚合多平台搜索与多档音质本地下载", lambda w=win: _jump_workspace_page(w, "music", "music_discover")),
        ])

    if has_pg:
        cmds.append(("控制中心", "Ctrl+7", lambda w=win: w.switch_page("control")))

    # 2. All 4 appearance themes (深色 / 午夜冷灰 / 浅色 / 暖纸)
    theme_fn = (
        getattr(win, "_apply_theme_pref", None)
        or getattr(win, "apply_theme", None)
        or getattr(win, "set_theme", None)
    )
    if callable(theme_fn):
        cmds.extend([
            ("主题 · 深色", "Obsidian", lambda fn=theme_fn: fn("obsidian")),
            ("主题 · 午夜冷灰", "Midnight", lambda fn=theme_fn: fn("midnight")),
            ("主题 · 浅色", "Alabaster", lambda fn=theme_fn: fn("alabaster")),
            ("主题 · 暖纸", "Warm Paper", lambda fn=theme_fn: fn("paper")),
        ])

    # 3. Accounts & membership dialog
    open_acc = getattr(win, "open_accounts", None)
    if callable(open_acc):
        cmds.append(("账号与会员", "登录和管理会员凭据", lambda fn=open_acc: fn()))

    # 4. Health check & diagnostics (checked via getattr_static so lazy page_control is not hydrated eagerly)
    has_health = any(
        _has_static_attr(win, attr)
        for attr in ("run_health_check", "trigger_health_check", "health_check", "page_control", "host")
    )
    if has_health:
        cmds.append(("健康检测 · 探测平台连通", "控制中心 · 诊断与可用性", lambda w=win: _invoke_health_check(w)))

    has_diag = any(
        _has_static_attr(win, attr)
        for attr in ("build_diagnostics", "trigger_diagnostics", "page_control")
    )
    if has_diag:
        cmds.append(("诊断 · 生成脱敏诊断包", "控制中心 · 清理与健康", lambda w=win: _invoke_diagnostics(w)))

    # 5. Config backup & restore
    has_backup = any(
        _has_static_attr(win, attr)
        for attr in ("export_config_capsule", "export_config_backup", "backup_config", "page_control")
    )
    if has_backup:
        cmds.append(("配置备份 · 导出备份包", "脱敏配置迁移与备份", lambda w=win: _invoke_config_backup(w)))

    has_restore = any(
        _has_static_attr(win, attr)
        for attr in ("import_config_capsule", "import_config_backup", "restore_config", "page_control")
    )
    if has_restore:
        cmds.append(("配置备份 · 恢复备份包", "从备份包导入恢复设置", lambda w=win: _invoke_config_restore(w)))

    # 6. Unified v1.4.0 video playback shortcuts (M=静音, B=书签, X/C/Z=倍速)
    has_video_shortcuts = has_ws or any(
        _has_static_attr(win, attr)
        for attr in ("quick_help", "_toggle_quick_help", "page_cinema", "page_live", "player")
    )
    if has_video_shortcuts:
        cmds.extend([
            ("视频 · 静音 / 取消静音", "M", lambda w=win: _invoke_video_shortcut(w, "mute")),
            ("视频 · 添加进度书签", "B", lambda w=win: _invoke_video_shortcut(w, "bookmark")),
            ("视频 · 倍速减速", "X", lambda w=win: _invoke_video_shortcut(w, "speed_down")),
            ("视频 · 倍速加速", "C", lambda w=win: _invoke_video_shortcut(w, "speed_up")),
            ("视频 · 倍速重置 1.0x", "Z", lambda w=win: _invoke_video_shortcut(w, "speed_reset")),
            ("视频 · 快捷键（M 静音 · B 书签 · X/C/Z 倍速）", "X/C/Z", lambda w=win: _invoke_video_shortcut(w, "help")),
        ])

    return cmds


def _looks_like_action_window(obj: object) -> bool:
    if obj is None:
        return False
    return any(
        _has_static_attr(obj, attr)
        for attr in (
            "switch_workspace",
            "_apply_theme_pref",
            "apply_theme",
            "set_theme",
            "open_accounts",
            "page_control",
            "run_health_check",
            "export_config_capsule",
            "export_config_backup",
            "import_config_capsule",
            "import_config_backup",
        )
    )


def _coerce_commands_provider(
    commands: Callable[[], Sequence[CommandEntry]] | Sequence[CommandEntry] | None,
) -> Callable[[], list[CommandEntry]]:
    if commands is None:
        return lambda: []
    if callable(commands):
        return lambda fn=commands: list(fn() or ())
    snapshot = list(commands)
    return lambda items=snapshot: list(items)


class _CommandListHost(QWidget):
    """Paints a Raycast-style smooth gliding highlight capsule behind the active command row."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._hi_rect = QRectF()

    def set_highlight_target(self, target: QRectF, *, animate: bool = True) -> None:
        if target.isEmpty():
            self._hi_rect = QRectF()
            self.update()
            return
        if not animate or self._hi_rect.isEmpty() or not motion_enabled(self):
            self._hi_rect = QRectF(target)
            self.update()
            return
        start = QRectF(self._hi_rect)

        def _tick(v) -> None:
            self._hi_rect = QRectF(v)
            self.update()

        animate_spring(self, "cmd_hi", start, QRectF(target), _tick, stiffness=460.0, damping=36.0)

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.fillRect(self.rect(), QColor(studio_theme.token("card")))
        if not self._hi_rect.isEmpty():
            sel = QColor(studio_theme.token("sel"))
            p.setBrush(sel)
            p.setPen(Qt.NoPen)
            p.drawRoundedRect(self._hi_rect, 8.0, 8.0)
        p.end()


class GlobalCommandPalette(QFrame):
    """Keyboard-first Ctrl/⌘+K command & semantic jump palette with fuzzy/alias search and MRU boost."""

    def __init__(
        self,
        host: QWidget,
        commands: Callable[[], Sequence[CommandEntry]] | Sequence[CommandEntry] | None = None,
        *,
        semantic_provider: Callable[[str], Sequence[CommandEntry]] | None = None,
        platform: str | None = None,
        enrich_from_window: bool | None = None,
    ):
        super().__init__(host)
        self._raw_commands_arg = commands
        self._commands_omitted = commands is None
        self._commands_fn = _coerce_commands_provider(commands)
        self._extra_commands: list[CommandEntry] = []
        self._semantic_fn = semantic_provider
        self._platform = platform
        self._enrich_from_window = enrich_from_window
        self._recent_labels: list[str] = []

        from .widgets import _BackdropScrim, _bind_theme_changed, attach_elevation

        self._scrim = _BackdropScrim(host)
        self._scrim.clicked.connect(self.dismiss)
        self.setObjectName("studioModalCard")
        self.setAttribute(Qt.WA_StyledBackground, True)
        attach_elevation(self, blur=32, y_offset=10, alpha=125)

        self._entries: list[tuple[str, str, Callable[[], None]]] = []
        self._row_btns: list[QPushButton] = []
        self._hint_labels: list[QLabel] = []
        self._group_headers: list[QLabel] = []
        self._tier_badges: list[QLabel] = []
        self._row_pool: list[dict[str, object]] = []
        self._header_pool: list[QLabel] = []
        self._empty_lbl: QLabel | None = None
        self._default_hint_font = QFont(self.font())
        self._default_label_font = QFont(self.font())
        self._strong_label_font = QFont(self.font())
        self._strong_label_font.setWeight(QFont.DemiBold)
        self._selected_idx: int = 0
        self._pending_confirm: tuple[str, CommandCallback] | None = None
        self._prior_focus_ref: weakref.ReferenceType[QWidget] | None = None
        self._popup_gen: int = 0
        self._search_edit_pending: bool = False
        self._search_debounce_timer = QTimer(self)
        self._search_debounce_timer.setSingleShot(True)
        self._search_debounce_timer.setInterval(75)
        self._search_debounce_timer.timeout.connect(self._flush_debounced_search)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 12)
        root.setSpacing(8)

        search_row = QHBoxLayout()
        search_row.setSpacing(8)
        self._input = QLineEdit(self)
        self._input.setPlaceholderText("")
        self._input.setAccessibleName("搜索命令")
        self._search_action = self._input.addAction(studio_theme.icon("search", "muted", 14), QLineEdit.LeadingPosition)
        self._input.textEdited.connect(self._on_input_text_edited)
        self._input.textChanged.connect(self._on_input_text_changed)
        self._input.installEventFilter(self)
        close_btn = QPushButton("Esc", self)
        close_btn.setProperty("tier", "ghost")
        close_btn.clicked.connect(self.dismiss)
        search_row.addWidget(self._input, 1)
        search_row.addWidget(close_btn)
        root.addLayout(search_row)

        self._list_scroll = QScrollArea(self)
        self._list_scroll.setWidgetResizable(True)
        self._list_scroll.setFrameShape(QFrame.NoFrame)
        self._list_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self._list_scroll.viewport().setStyleSheet("background: transparent;")
        self._list_scroll.setMaximumHeight(340)
        self._list_wrap = _CommandListHost(self._list_scroll)
        self._list_lay = QVBoxLayout(self._list_wrap)
        self._list_lay.setContentsMargins(0, 0, 4, 0)
        self._list_lay.setSpacing(3)
        self._list_scroll.setWidget(self._list_wrap)
        root.addWidget(self._list_scroll, 1)

        foot_div = QFrame(self)
        foot_div.setObjectName("studioDialogDivider")
        foot_div.setFixedHeight(1)
        root.addWidget(foot_div)

        self._footer_lbl = QLabel(self._build_footer_text(), self)
        self._footer_lbl.setProperty("role", "subtle")
        self._footer_lbl.setContentsMargins(4, 2, 4, 0)
        root.addWidget(self._footer_lbl)
        _bind_theme_changed(self, "_on_theme_changed")
        self.hide()

    def _on_theme_changed(self) -> None:
        try:
            theme_sig = (studio_theme.name, studio_theme.accent_key)
            if getattr(self, "_search_action", None) is not None:
                self._search_action.setIcon(studio_theme.icon("search", "muted", 14))
            for ht in list(self._hint_labels):
                if ht.objectName() == "studioShortcutPill":
                    self._style_shortcut_pill(ht)
            for hdr in list(self._group_headers):
                self._style_group_header(hdr)
                hdr.setProperty("_hdr_theme_sig", theme_sig)
            for badge in list(self._tier_badges):
                self._style_tier_badge(badge, str(badge.property("palette_tier") or "utility"))
            for slot in self._row_pool:
                slot["badge_theme_sig"] = None
                slot["ht_theme_sig"] = None
            self._list_wrap.update()
            self.update()
        except RuntimeError:
            return

    def _on_input_text_edited(self, _text: str) -> None:
        self._search_edit_pending = True
        self._search_debounce_timer.start()

    def _on_input_text_changed(self, text: str) -> None:
        if self._search_edit_pending:
            self._search_edit_pending = False
            return
        if self._search_debounce_timer.isActive():
            self._search_debounce_timer.stop()
        self._rebuild(text)

    def _flush_debounced_search(self) -> None:
        if self._search_debounce_timer.isActive():
            self._search_debounce_timer.stop()
        self._search_edit_pending = False
        self._rebuild(self._input.text())

    def _refresh_results(self, query: str | None = None) -> None:
        if self._search_debounce_timer.isActive():
            self._search_debounce_timer.stop()
        self._search_edit_pending = False
        self._rebuild(self._input.text() if query is None else query)

    def _effective_platform(self) -> str:
        return sys.platform if self._platform is None else str(self._platform)

    def _build_footer_text(self) -> str:
        return format_shortcut_hint(_FOOTER_TEMPLATE, platform=self._effective_platform())

    def _resolve_host_window(self) -> object | None:
        parent = self.parentWidget()
        candidates: list[object | None] = []
        if parent is not None:
            candidates.extend([parent, parent.parentWidget(), parent.window()])
        for cand in candidates:
            if _looks_like_action_window(cand):
                return cand
        return None

    def _should_enrich_window(self, win: object | None) -> bool:
        if win is None:
            return False
        if self._enrich_from_window is not None:
            return bool(self._enrich_from_window)
        if self._commands_omitted:
            return True
        bound_owner = getattr(self._raw_commands_arg, "__self__", None)
        return bound_owner is not None and bound_owner is win

    def set_commands(
        self,
        commands: Callable[[], Sequence[CommandEntry]] | Sequence[CommandEntry] | None,
        *,
        enrich_from_window: bool | None = False,
    ) -> None:
        """Replace registered command provider while maintaining live list refresh."""
        self._raw_commands_arg = commands
        self._commands_omitted = commands is None
        self._commands_fn = _coerce_commands_provider(commands)
        self._extra_commands.clear()
        self._enrich_from_window = True if commands is None and enrich_from_window is False else enrich_from_window
        if self.isVisible() or self._entries:
            self._rebuild(self._input.text())

    def register(
        self,
        label: str,
        hint: str | CommandCallback = "",
        callback: CommandCallback | None = None,
        *,
        shortcut: str = "",
    ) -> None:
        """Register or update a single command entry (supports `(label, hint, cb)` or `(label, cb)`)."""
        if callable(hint) and callback is None:
            cb = hint
            hint_text = str(shortcut or "")
        else:
            cb = callback
            hint_text = str(hint or shortcut or "")
        if not callable(cb):
            raise TypeError("Command callback must be callable")
        norm_label = str(label or "").strip()
        if not norm_label:
            raise ValueError("Command label must not be empty")
        entry: CommandEntry = (norm_label, sync_video_shortcut_hint(norm_label, hint_text), cb)
        for idx, (existing_lbl, _h, _fn) in enumerate(self._extra_commands):
            if existing_lbl == norm_label:
                self._extra_commands[idx] = entry
                break
        else:
            self._extra_commands.append(entry)
        if self.isVisible() or self._entries:
            self._rebuild(self._input.text())

    @property
    def recent_commands(self) -> tuple[str, ...]:
        return tuple(self._recent_labels)

    def record_recent(self, label: str) -> None:
        norm = str(label or "").strip()
        if (
            not norm
            or norm.startswith(_EPHEMERAL_RECENT_PREFIXES)
            or norm.startswith(("取消 · ", "确认清空 · "))
            or _is_destructive_command_label(norm)
        ):
            return
        if norm in self._recent_labels:
            self._recent_labels.remove(norm)
        self._recent_labels.insert(0, norm)
        if len(self._recent_labels) > _MAX_RECENT_COMMANDS:
            del self._recent_labels[_MAX_RECENT_COMMANDS:]

    def clear_recent(self) -> None:
        self._recent_labels.clear()

    def _iter_all_commands(self) -> list[CommandEntry]:
        merged: list[CommandEntry] = []
        seen_labels: set[str] = set()
        for label, hint, fn in self._commands_fn():
            lbl = str(label or "")
            merged.append((lbl, sync_video_shortcut_hint(lbl, str(hint or "")), fn))
            seen_labels.add(lbl)
        for label, hint, fn in self._extra_commands:
            lbl = str(label or "")
            synced_hint = sync_video_shortcut_hint(lbl, str(hint or ""))
            if lbl in seen_labels:
                for i, (elbl, _eh, _efn) in enumerate(merged):
                    if elbl == lbl:
                        merged[i] = (lbl, synced_hint, fn)
                        break
            else:
                merged.append((lbl, synced_hint, fn))
                seen_labels.add(lbl)
        win = self._resolve_host_window()
        if self._should_enrich_window(win):
            for label, hint, fn in build_default_window_commands(win):
                if label not in seen_labels:
                    merged.append((label, sync_video_shortcut_hint(label, hint), fn))
                    seen_labels.add(label)
        return merged

    def popup(self) -> None:
        self._popup_gen += 1
        if self._search_debounce_timer.isActive():
            self._search_debounce_timer.stop()
        self._search_edit_pending = False
        fw = QApplication.focusWidget()
        if fw is not None and fw is not self and not self.isAncestorOf(fw) and fw.isVisible():
            self._prior_focus_ref = weakref.ref(fw)
        self._pending_confirm = None
        self._input.blockSignals(True)
        self._input.clear()
        self._input.blockSignals(False)
        self._rebuild("")
        self.place()
        self._scrim.fade_in()
        if motion_enabled(self.parentWidget()):
            end_r = self.geometry()
            start_r = QRect(end_r.x(), max(20, end_r.y() - 14), end_r.width(), end_r.height())
            self.setGeometry(start_r)
            self.show()
            self.raise_()
            animate_property(self, b"geometry", start_r, end_r, duration=190, curve=spring_curve(0.65))
        else:
            self.show()
            self.raise_()
        QTimer.singleShot(0, self, lambda: self._apply_selection_style(animate=False))
        self._input.setFocus(Qt.ShortcutFocusReason)

    def _restore_prior_focus(self) -> None:
        ref = self._prior_focus_ref
        self._prior_focus_ref = None
        if ref is None:
            return
        w = ref()
        try:
            if w is not None and w.isVisible() and w.isEnabled():
                w.setFocus(Qt.OtherFocusReason)
        except RuntimeError:
            return

    def _cleanup_child_popups(self) -> None:
        for popup_cls in (QMenu, QDialog):
            for child in self.findChildren(popup_cls):
                try:
                    child.close()
                except RuntimeError:
                    _log.debug("关闭命令面板子弹窗时对象已销毁", exc_info=True)
                _safe_delete_later(child)

    def exec_child_menu(self, menu: QMenu, global_pos) -> object:
        """Execute a child QMenu and guarantee WA_DeleteOnClose + deleteLater cleanup."""
        menu.setAttribute(Qt.WA_DeleteOnClose, True)
        try:
            return menu.exec(global_pos)
        finally:
            _safe_delete_later(menu)

    def exec_child_dialog(self, dialog: QDialog) -> int:
        """Execute a child QDialog and guarantee WA_DeleteOnClose + deleteLater cleanup."""
        dialog.setAttribute(Qt.WA_DeleteOnClose, True)
        try:
            return int(dialog.exec())
        finally:
            _safe_delete_later(dialog)

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._search_debounce_timer.isActive():
            self._search_debounce_timer.stop()
        self._search_edit_pending = False
        self._cleanup_child_popups()
        super().closeEvent(event)

    def dismiss(self, *, restore_focus: bool = True) -> None:
        self._popup_gen += 1
        gen = self._popup_gen
        if self._search_debounce_timer.isActive():
            self._search_debounce_timer.stop()
        self._search_edit_pending = False
        self._pending_confirm = None
        self._cleanup_child_popups()
        self._scrim.fade_out()
        if motion_enabled(self) and self.isVisible():
            cur = self.geometry()
            end_r = QRect(cur.x(), max(16, cur.y() - 10), cur.width(), cur.height())
            animate_property(
                self,
                b"geometry",
                cur,
                end_r,
                duration=110,
                curve=QEasingCurve.InCubic,
                on_finished=lambda g=gen: self.hide() if self._popup_gen == g else None,
            )
        else:
            self.hide()
        if restore_focus:
            self._restore_prior_focus()

    def place(self) -> None:
        p = self.parentWidget()
        if p is None:
            return
        store = getattr(self, "_og_prop_anims", None)
        if isinstance(store, dict):
            prev = store.pop(b"geometry", None)
            if prev is not None:
                try:
                    prev.stop()
                    prev.deleteLater()
                except (RuntimeError, AttributeError):
                    _log.debug("停止命令面板前序动画失败", exc_info=True)
        self._scrim.setGeometry(0, 0, p.width(), p.height())
        w = min(640, max(380, p.width() - 72))
        content_rows = max(1, len(self._entries))
        header_h = len(getattr(self, "_group_headers", ())) * 22
        est_list_h = min(340, content_rows * 38 + header_h + 12)
        h = max(220, min(470, est_list_h + 104))
        self.setGeometry((p.width() - w) // 2, 68, w, h)

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setBrush(QColor(studio_theme.token("card")))
        p.setPen(QColor(studio_theme.token("border_strong")))
        p.drawRoundedRect(r, 12.0, 12.0)
        p.end()
        super().paintEvent(event)

    def eventFilter(self, obj, ev) -> bool:  # noqa: N802
        if ev.type() == QEvent.Enter and isinstance(obj, QPushButton):
            ridx = obj.property("_cmd_idx")
            if ridx is not None:
                self._hover_row(int(ridx))
        if obj is self._input and ev.type() == QEvent.ShortcutOverride:
            if ev.key() in (Qt.Key_Down, Qt.Key_Up, Qt.Key_Return, Qt.Key_Enter, Qt.Key_Escape):
                ev.accept()
                return True
        if obj is self._input and ev.type() == QEvent.KeyPress:
            if self._handle_nav_key(ev.key()):
                ev.accept()
                return True
        return super().eventFilter(obj, ev)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if self._handle_nav_key(event.key()):
            event.accept()
            return
        super().keyPressEvent(event)

    def _handle_nav_key(self, key: int) -> bool:
        if key in (Qt.Key_Down, Qt.Key_Up, Qt.Key_Return, Qt.Key_Enter) and self._search_debounce_timer.isActive():
            self._flush_debounced_search()
        if key == Qt.Key_Down:
            self._move_selection(1)
            return True
        if key == Qt.Key_Up:
            self._move_selection(-1)
            return True
        if key in (Qt.Key_Return, Qt.Key_Enter):
            self.activate_selected()
            return True
        if key == Qt.Key_Escape:
            self.dismiss()
            return True
        return False

    def _move_selection(self, delta: int) -> None:
        if not self._entries:
            return
        self._selected_idx = (self._selected_idx + delta) % len(self._entries)
        self._apply_selection_style()

    def _cancel_confirmation(self) -> None:
        self._pending_confirm = None
        self.dismiss(restore_focus=True)

    def _confirm_destructive(self, fn: CommandCallback) -> None:
        self._pending_confirm = None
        self.dismiss(restore_focus=False)
        fn()

    def _enter_confirmation(self, label: str, fn: CommandCallback) -> None:
        self._pending_confirm = (label, fn)
        confirm_entries: list[tuple[str, str, Callable[[], None]]] = [
            (
                "取消 · 保留全部搜索记录",
                "默认取消（Enter / Esc 不删除任何数据）",
                self._cancel_confirmation,
            ),
            (
                "确认清空 · 仅清空各工作台搜索词（保留播放历史与收藏）",
                label,
                lambda cb=fn: self._confirm_destructive(cb),
            ),
        ]
        self._render_entry_rows(
            confirm_entries,
            footer_text=f"确认操作：{label}  ·  默认选中取消，按 ↓ 选择确认清空",
        )

    def _activate_entry(self, label: str, fn: CommandCallback) -> None:
        if self._pending_confirm is not None:
            fn()
            return
        if _is_destructive_command_label(label):
            self._enter_confirmation(label, fn)
            return
        self.record_recent(label)
        self.dismiss(restore_focus=False)
        fn()
        fw = QApplication.focusWidget()
        if fw is None or not fw.isVisible():
            self._restore_prior_focus()

    def activate_selected(self) -> bool:
        if self._search_debounce_timer.isActive():
            self._flush_debounced_search()
        if not self._entries or not (0 <= self._selected_idx < len(self._entries)):
            return False
        lbl, _hint, fn = self._entries[self._selected_idx]
        self._activate_entry(lbl, fn)
        return True

    def _apply_selection_style(self, *, animate: bool = True) -> None:
        try:
            if 0 <= self._selected_idx < len(self._row_btns):
                btn = self._row_btns[self._selected_idx]
                if hasattr(self, "_list_scroll"):
                    self._list_scroll.ensureWidgetVisible(btn, 0, 12)
                geo = QRectF(btn.geometry())
                if geo.width() > 2 and geo.height() > 2:
                    self._list_wrap.set_highlight_target(geo, animate=animate)
            else:
                self._list_wrap.set_highlight_target(QRectF(), animate=False)
        except RuntimeError:
            return

    def _hover_row(self, idx: int) -> None:
        if 0 <= idx < len(self._row_btns) and idx != self._selected_idx:
            self._selected_idx = idx
            self._apply_selection_style(animate=True)

    def _recency_boost(self, label: str) -> tuple[int, int]:
        """Return (score_bonus, mru_rank) where lower mru_rank means more recently used."""
        try:
            rank = self._recent_labels.index(label)
        except ValueError:
            return (0, _MAX_RECENT_COMMANDS + 1)
        return (max(8, 30 - rank * 3), rank)

    def _collect_entries(self, raw_query: str) -> list[tuple[str, str, Callable[[], None]]]:
        plat = self._effective_platform()
        raw = (raw_query or "").strip()
        prefix = raw[0] if raw[:1] in (">", "@", "#", "!", "?") else ""

        if prefix in ("@", "#", "!", "?") and callable(self._semantic_fn):
            direct_sem = list(self._semantic_fn(raw) or ())
            if not direct_sem and len(raw) > 1:
                sub_term = raw[1:].strip()
                pool = list(self._semantic_fn(prefix) or ())
                scored_sem: list[tuple[int, int, CommandEntry]] = []
                for idx, (lbl, hint, fn) in enumerate(pool):
                    sc = score_command_match(sub_term, lbl, hint, platform=plat)
                    if sc > 0:
                        scored_sem.append((sc, idx, (lbl, hint, fn)))
                scored_sem.sort(key=lambda item: (-item[0], item[1]))
                direct_sem = [item[2] for item in scored_sem]
            return [
                (str(lbl), format_shortcut_hint(str(hint or ""), platform=plat), fn)
                for lbl, hint, fn in direct_sem[:_MAX_VISIBLE_ENTRIES]
            ]

        cmd_term = (raw[1:] if prefix == ">" else raw).strip()
        all_cmds = self._iter_all_commands()
        items: list[tuple[str, str, Callable[[], None]]] = []

        if not cmd_term:
            # Empty query: promote recently executed non-destructive commands to top in MRU order.
            ordered = sorted(
                enumerate(all_cmds),
                key=lambda pair: (
                    1 if _is_destructive_command_label(pair[1][0]) else 0,
                    self._recency_boost(pair[1][0])[1],
                    pair[0],
                ),
            )
            for _idx, (label, hint, fn) in ordered:
                items.append((label, format_shortcut_hint(hint, platform=plat), fn))  # type: ignore[arg-type]
        else:
            explicit_clear = _query_has_destructive_intent(cmd_term)
            scored: list[tuple[int, int, int, CommandEntry]] = []
            for idx, (label, hint, fn) in enumerate(all_cmds):
                base_sc = score_command_match(cmd_term, label, hint, platform=plat)
                if base_sc <= 0:
                    continue
                is_dest = _is_destructive_command_label(label)
                bonus, mru_rank = (0, _MAX_RECENT_COMMANDS + 1) if is_dest else self._recency_boost(label)
                scored.append((base_sc + bonus, mru_rank, idx, (label, hint, fn)))
            if explicit_clear:
                scored.sort(key=lambda item: (-item[0], item[1], item[2]))
            else:
                scored.sort(
                    key=lambda item: (
                        1 if _is_destructive_command_label(item[3][0]) else 0,
                        -item[0],
                        item[1],
                        item[2],
                    )
                )
            for _sc, _rank, _idx, (label, hint, fn) in scored:
                items.append((label, format_shortcut_hint(hint, platform=plat), fn))  # type: ignore[arg-type]

        if not prefix and raw and callable(self._semantic_fn):
            sem_matches = [
                (str(lbl), format_shortcut_hint(str(hint or ""), platform=plat), fn)
                for lbl, hint, fn in list(self._semantic_fn(raw) or ())
            ]
            if looks_like_url_or_share(raw) and sem_matches:
                seen_lbls = {lbl for lbl, _h, _fn in sem_matches}
                items = list(sem_matches) + [it for it in items if it[0] not in seen_lbls]  # type: ignore[assignment]
            else:
                seen_lbls = {it[0] for it in items}
                for entry in sem_matches:
                    if entry[0] not in seen_lbls:
                        items.append(entry)  # type: ignore[arg-type]
                        seen_lbls.add(entry[0])

        return items[:_MAX_VISIBLE_ENTRIES]

    def _style_shortcut_pill(self, pill_lbl: QLabel) -> None:
        pill_lbl.setObjectName("studioShortcutPill")
        pill_lbl.setFont(mono_font(8.5))
        bg = studio_theme.token("card2")
        bd = studio_theme.token("qss_border")
        fg = _pick_wcag_token("muted", "card2", fallback_role="text")
        pill_lbl.setStyleSheet(
            f"QLabel#studioShortcutPill {{ background: {bg}; border: 1px solid {bd}; "
            f"color: {fg}; border-radius: 6px; padding: 1px 6px; }}"
        )

    def _style_group_header(self, hdr_lbl: QLabel) -> None:
        hdr_lbl.setObjectName("studioPaletteGroupHeader")
        f = QFont(hdr_lbl.font())
        f.setPointSizeF(8.2)
        f.setWeight(QFont.DemiBold)
        hdr_lbl.setFont(f)
        fg = _pick_wcag_token("muted", "card", fallback_role="text")
        hdr_lbl.setStyleSheet(
            f"QLabel#studioPaletteGroupHeader {{ background: transparent; color: {fg}; "
            f"padding: 4px 10px 1px 10px; }}"
        )

    def _style_tier_badge(self, badge_lbl: QLabel, tier: str) -> None:
        badge_lbl.setObjectName("studioPaletteTierBadge")
        f = QFont(badge_lbl.font())
        f.setPointSizeF(8.0)
        f.setWeight(QFont.DemiBold if tier == "workspace" else QFont.Normal)
        badge_lbl.setFont(f)
        if tier == "workspace":
            bg = studio_theme.token("accent_bg")
            fg = _pick_wcag_token("accent", "accent_bg", fallback_role="text")
            bd = studio_theme.token("border_strong")
        elif tier == "subview":
            bg = studio_theme.token("card2")
            fg = _pick_wcag_token("muted", "card2", fallback_role="text")
            bd = studio_theme.token("qss_border")
        else:
            bg = studio_theme.token("surface")
            fg = _pick_wcag_token("subtle", "surface", fallback_role="muted")
            bd = studio_theme.token("qss_border")
        badge_lbl.setStyleSheet(
            f"QLabel#studioPaletteTierBadge {{ background: {bg}; border: 1px solid {bd}; "
            f"color: {fg}; border-radius: 5px; padding: 1px 6px; }}"
        )

    def _on_pooled_row_clicked(self, btn: QPushButton) -> None:
        idx = btn.property("_cmd_idx")
        if idx is None:
            return
        row_idx = int(idx)
        if 0 <= row_idx < len(self._entries):
            lbl, _hint, fn = self._entries[row_idx]
            self._activate_entry(lbl, fn)

    def _acquire_header_widget(self, idx: int) -> QLabel:
        if idx < len(self._header_pool):
            return self._header_pool[idx]
        hdr = QLabel("", self._list_wrap)
        hdr.setFocusPolicy(Qt.NoFocus)
        self._header_pool.append(hdr)
        return hdr

    def _acquire_row_slot(self, idx: int) -> dict[str, object]:
        if idx < len(self._row_pool):
            return self._row_pool[idx]
        btn = QPushButton(self._list_wrap)
        btn.setProperty("tier", "ghost")
        btn.setStyleSheet("QPushButton { background: transparent; border: none; border-radius: 8px; }")
        btn.setCursor(Qt.PointingHandCursor)
        btn.setMinimumHeight(34)
        lay = QHBoxLayout(btn)
        lay.setContentsMargins(10, 5, 10, 5)
        lay.setSpacing(8)
        badge = QLabel("", btn)
        badge.hide()
        lay.addWidget(badge)
        lbl = QLabel("", btn)
        lbl.setProperty("role", "body")
        lay.addWidget(lbl)
        lay.addStretch(1)
        ht = QLabel("", btn)
        ht.setProperty("role", "muted")
        lay.addWidget(ht)
        btn.clicked.connect(lambda _c=False, b=btn: self._on_pooled_row_clicked(b))
        btn.installEventFilter(self)
        slot: dict[str, object] = {
            "btn": btn,
            "lay": lay,
            "badge": badge,
            "lbl": lbl,
            "ht": ht,
            "left_pad": 10,
            "badge_tier": "",
            "badge_theme_sig": None,
            "lbl_strong": False,
            "ht_pill": False,
            "ht_theme_sig": None,
        }
        self._row_pool.append(slot)
        return slot

    def _render_entry_rows(
        self,
        matched: Sequence[tuple[str, str, Callable[[], None]]],
        *,
        footer_text: str | None = None,
    ) -> None:
        self._footer_lbl.setText(footer_text if footer_text is not None else self._build_footer_text())
        theme_sig = (studio_theme.name, studio_theme.accent_key)
        self._list_wrap.setUpdatesEnabled(False)
        try:
            while self._list_lay.count():
                self._list_lay.takeAt(0)
            self._entries.clear()
            self._row_btns.clear()
            self._hint_labels.clear()
            self._group_headers.clear()
            self._tier_badges.clear()

            classified = [classify_command_entry(label, hint) for label, hint, _fn in matched]
            show_groups = self._pending_confirm is None and any(
                tier in ("workspace", "subview") for tier, _grp, _badge in classified
            )
            last_group = ""
            hdr_used = 0

            for row_idx, ((label, hint, fn), (tier, group_label, badge_text)) in enumerate(zip(matched, classified)):
                if show_groups and group_label and group_label != last_group:
                    hdr = self._acquire_header_widget(hdr_used)
                    hdr_used += 1
                    hdr.setText(group_label)
                    hdr.setProperty("palette_group", tier)
                    if hdr.property("_hdr_theme_sig") != theme_sig:
                        self._style_group_header(hdr)
                        hdr.setProperty("_hdr_theme_sig", theme_sig)
                    hdr.show()
                    self._list_lay.addWidget(hdr)
                    self._group_headers.append(hdr)
                    last_group = group_label

                self._entries.append((label, hint, fn))
                slot = self._acquire_row_slot(row_idx)
                btn = slot["btn"]
                lay = slot["lay"]
                badge = slot["badge"]
                lbl = slot["lbl"]
                ht = slot["ht"]

                left_pad = 18 if (show_groups and tier == "subview") else 10
                if slot["left_pad"] != left_pad:
                    lay.setContentsMargins(left_pad, 5, 10, 5)
                    slot["left_pad"] = left_pad

                if show_groups and badge_text:
                    badge.setText(badge_text)
                    badge.setProperty("palette_tier", tier)
                    if slot["badge_tier"] != tier or slot["badge_theme_sig"] != theme_sig:
                        self._style_tier_badge(badge, tier)
                        slot["badge_tier"] = tier
                        slot["badge_theme_sig"] = theme_sig
                    badge.show()
                    self._tier_badges.append(badge)
                else:
                    badge.hide()

                lbl.setText(label)
                want_strong = tier == "workspace"
                if slot["lbl_strong"] != want_strong:
                    lbl.setProperty("role", "strong" if want_strong else "body")
                    lbl.setFont(self._strong_label_font if want_strong else self._default_label_font)
                    slot["lbl_strong"] = want_strong

                ht.setText(hint)
                want_pill = _is_shortcut_badge(hint)
                if want_pill:
                    if not slot["ht_pill"] or slot["ht_theme_sig"] != theme_sig:
                        self._style_shortcut_pill(ht)
                        slot["ht_pill"] = True
                        slot["ht_theme_sig"] = theme_sig
                else:
                    if slot["ht_pill"]:
                        ht.setObjectName("")
                        ht.setStyleSheet("")
                        ht.setFont(self._default_hint_font)
                        ht.setProperty("role", "muted")
                        slot["ht_pill"] = False
                        slot["ht_theme_sig"] = None

                btn.setProperty("_cmd_idx", row_idx)
                btn.setProperty("_cmd_hint", hint)
                btn.setProperty("_cmd_tier", tier)
                btn.setProperty("_cmd_group", group_label)
                btn.show()
                self._list_lay.addWidget(btn)
                self._row_btns.append(btn)
                self._hint_labels.append(ht)

            for unused_slot in self._row_pool[len(matched):]:
                unused_slot["btn"].hide()
            for unused_hdr in self._header_pool[hdr_used:]:
                unused_hdr.hide()

            self._selected_idx = 0
            if not self._entries:
                if self._empty_lbl is None:
                    self._empty_lbl = QLabel("没有匹配的命令或检索项", self._list_wrap)
                    self._empty_lbl.setProperty("role", "muted")
                    self._empty_lbl.setContentsMargins(10, 10, 10, 10)
                self._empty_lbl.show()
                self._list_lay.addWidget(self._empty_lbl)
                self._list_lay.addStretch(1)
                self._list_wrap.set_highlight_target(QRectF(), animate=False)
            else:
                if self._empty_lbl is not None:
                    self._empty_lbl.hide()
                self._list_lay.addStretch(1)
                QTimer.singleShot(0, self, lambda: self._apply_selection_style(animate=False))
        finally:
            self._list_wrap.setUpdatesEnabled(True)
        self.place()

    def _rebuild(self, query: str) -> None:
        self._pending_confirm = None
        self._render_entry_rows(self._collect_entries(query))
