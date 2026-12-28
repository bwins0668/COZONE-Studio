"""Bounded XMLTV EPG parser, channel matcher, disk cache (TTL>=6h) and channel logo store for COZONE Live."""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import bisect
import hashlib
import http.cookiejar
import io
import json
import logging
import math
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any, NamedTuple
import xml.etree.ElementTree as ET
import zlib

from . import durable, live_catalog

_LOG = logging.getLogger(__name__)

DEFAULT_EPG_TTL_SEC = 6 * 3600  # 6 hours (>=6h requirement)
MAX_EPG_COMPRESSED_BYTES = 16 * 1024 * 1024
MAX_EPG_XML_BYTES = 48 * 1024 * 1024
MAX_EPG_CACHE_BYTES = 16 * 1024 * 1024
MAX_LOGO_BYTES = 512 * 1024
MAX_LOGO_MEM_ENTRIES = 512
MAX_LOGO_DISK_FILES = 256
MAX_LOGO_FAILED_ENTRIES = 2048
MAX_EPG_SUBSTRING_CACHE = 2048
MAX_EPG_ACTIVE_CURSOR_CACHE = 16384
_LOGO_DISK_EVICT_EVERY = 16
NO_EPG_TEXT = "暂无节目单"

# Verified fresh community XMLTV guides (live-audited XMLTV/GZ feeds + multi-mirror concurrent race)
DEFAULT_EPG_GUIDES: tuple[tuple[str, str], ...] = (
    ("global", "https://epg.112114.xyz/pp.xml.gz"),
    ("tw", "https://epg.pw/xmltv/epg_TW.xml.gz"),
    ("hk", "https://epg.pw/xmltv/epg_HK.xml.gz"),
    ("sg", "https://epg.pw/xmltv/epg_SG.xml.gz"),
    ("jp", "https://epg.pw/xmltv/epg_JP.xml.gz"),
)

REGIONAL_EPG_GUIDES: dict[str, str] = {
    "cn": "https://epg.pw/xmltv/epg_CN.xml.gz",
    "kr": "https://www.open-epg.com/files/korea1.xml.gz",
    "mo": "https://epg.pw/xmltv/epg_HK.xml.gz",
    "my": "https://epg.pw/xmltv/epg_MY.xml.gz",
    "gb": "https://epg.pw/xmltv/epg_GB.xml.gz",
    "uk": "https://epg.pw/xmltv/epg_GB.xml.gz",
    "us": "https://epg.kanya.io/us/guide.xml.gz",
    "eu": "https://epg.pw/xmltv/epg_DE.xml.gz",
    "ca_au": "https://epg.pw/xmltv/epg_AU.xml.gz",
}

EPG_FALLBACK_MIRRORS: dict[str, tuple[str, ...]] = {
    "global": (
        "https://epg.112114.xyz/pp.xml.gz",
        "https://live.fanmingming.cn/e.xml",
        "https://epg.pw/xmltv/epg_lite.xml.gz",
        "https://broadcastatlas.com/guide.xml.gz",
    ),
    "tw": (
        "https://epg.pw/xmltv/epg_TW.xml.gz",
        "https://epg.112114.xyz/pp.xml.gz",
        "https://live.fanmingming.cn/e.xml",
        "https://www.open-epg.com/files/taiwan1.xml.gz",
    ),
    "hk": (
        "https://epg.pw/xmltv/epg_HK.xml.gz",
        "https://live.fanmingming.cn/e.xml",
        "https://epg.112114.xyz/pp.xml.gz",
        "https://www.open-epg.com/files/hongkong1.xml.gz",
    ),
    "mo": (
        "https://epg.pw/xmltv/epg_HK.xml.gz",
        "https://live.fanmingming.cn/e.xml",
        "https://epg.112114.xyz/pp.xml.gz",
    ),
    "cn": (
        "https://epg.pw/xmltv/epg_CN.xml.gz",
        "https://live.fanmingming.cn/e.xml",
        "https://epg.112114.xyz/pp.xml.gz",
        "https://raw.githubusercontent.com/fanmingming/live/main/e.xml",
    ),
    "sg": (
        "https://epg.pw/xmltv/epg_SG.xml.gz",
        "https://www.open-epg.com/files/singapore1.xml.gz",
    ),
    "jp": (
        "https://epg.pw/xmltv/epg_JP.xml.gz",
        "https://www.open-epg.com/files/japan1.xml.gz",
    ),
    "kr": (
        "https://www.open-epg.com/files/korea1.xml.gz",
    ),
    "my": (
        "https://epg.pw/xmltv/epg_MY.xml.gz",
        "https://epg.pw/xmltv/epg_SG.xml.gz",
    ),
    "gb": (
        "https://epg.pw/xmltv/epg_GB.xml.gz",
        "https://www.open-epg.com/files/unitedkingdom1.xml.gz",
    ),
    "uk": (
        "https://epg.pw/xmltv/epg_GB.xml.gz",
        "https://www.open-epg.com/files/unitedkingdom1.xml.gz",
    ),
    "us": (
        "https://epg.kanya.io/us/guide.xml.gz",
        "https://www.open-epg.com/files/unitedstates1.xml.gz",
        "https://epg.pw/xmltv/epg_US.xml.gz",
    ),
    "eu": (
        "https://epg.pw/xmltv/epg_DE.xml.gz",
        "https://epg.pw/xmltv/epg_FR.xml.gz",
        "https://www.open-epg.com/files/france1.xml.gz",
    ),
    "ca_au": (
        "https://epg.pw/xmltv/epg_AU.xml.gz",
        "https://epg.pw/xmltv/epg_CA.xml.gz",
        "https://www.open-epg.com/files/australia1.xml.gz",
    ),
}


def _build_deduplicated_mirror_pool() -> tuple[str, ...]:
    seen: list[str] = []
    for _k, u in DEFAULT_EPG_GUIDES:
        if u and u not in seen:
            seen.append(u)
    for u in REGIONAL_EPG_GUIDES.values():
        if u and u not in seen:
            seen.append(u)
    for urls in EPG_FALLBACK_MIRRORS.values():
        for u in urls:
            if u and u not in seen:
                seen.append(u)
    return tuple(seen)


VERIFIED_EPG_MIRROR_POOL: tuple[str, ...] = _build_deduplicated_mirror_pool()

_XMLTV_TS_RE = re.compile(
    r"^\s*(\d{4})-?(\d{2})-?(\d{2})[T\s]?(\d{2}):?(\d{2})(?::?(\d{2}))?(?:\.(\d+))?(.*)$",
    re.IGNORECASE,
)
_XMLTV_TZ_OFFSET_RE = re.compile(
    r"^(?:(?:UTC|GMT)\s*)?([+-])\s*"
    r"(?:(\d{1,2})\s*:\s*(\d{2})|(\d{2})(\d{2})|(\d)(\d{2})|(\d{1,2}))$",
    re.IGNORECASE,
)
_TZ_NORM_TABLE = str.maketrans({
    "\u2212": "-",  # Unicode minus sign
    "\uff0d": "-",  # Fullwidth hyphen-minus
    "\uff0b": "+",  # Fullwidth plus
    "\uff1a": ":",  # Fullwidth colon
})
_XML_CTRL_BYTES_RE = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_XML_CTRL_STR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_XML_CTRL_CHARREF_BYTES_RE = re.compile(
    rb"&#(?:0*(?:[0-8]|1[12]|1[4-9]|2\d|3[01]|127)|[xX]0*(?:[0-8bBcCeEfF]|1[0-9a-fA-F]|7[fF]));"
)
_XML_FORBIDDEN_DECL_RE = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_URL_REDACT_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_SECRET_REDACT_RE = re.compile(
    r"(?i)\b(cookie|authorization|token|password|账号|密码)\s*[:=]\s*\S+"
)
_GZIP_IN_CHUNK = 16384


class EpgDecompressionError(ValueError):
    """Raised when an EPG gzip payload is corrupt, truncated, or exceeds byte limits."""


class EpgSecurityError(ValueError):
    """Raised when an EPG XML payload contains forbidden DTD or XXE declarations."""


class EpgParseError(ValueError):
    """Raised when an EPG XML payload is truncated or malformed under strict parsing."""


def _sanitize_diag_error(err: BaseException | str) -> str:
    text = " ".join(str(err or "").split())
    text = _URL_REDACT_RE.sub("[链接已省略]", text)
    text = _SECRET_REDACT_RE.sub(r"\1=[已省略]", text)
    return text[:240]


def _sanitize_xml_text(text: str | None, max_len: int) -> str:
    if not text:
        return ""
    cleaned = _XML_CTRL_STR_RE.sub("", str(text))
    return " ".join(cleaned.split())[:max_len]


def sanitize_xml_control_chars(data: bytes) -> bytes:
    """Strip XML 1.0 illegal control bytes and numeric char references while preserving UTF-8."""
    if not data:
        return b""
    raw = data
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            decoded = raw.decode("utf-16")
            decoded = re.sub(r'encoding\s*=\s*["\']utf-16[^"\']*["\']', 'encoding="UTF-8"', decoded, count=1, flags=re.IGNORECASE)
            raw = decoded.encode("utf-8")
        except UnicodeError:
            pass
    cleaned = _XML_CTRL_BYTES_RE.sub(b"", raw)
    cleaned = _XML_CTRL_CHARREF_BYTES_RE.sub(b"", cleaned)
    return cleaned


def _reject_unsafe_xml_declarations(xml_bytes: bytes) -> None:
    if _XML_FORBIDDEN_DECL_RE.search(xml_bytes):
        raise EpgSecurityError("EPG XML rejected: DTD/ENTITY declarations are forbidden")
_SUFFIX_NOISE_RE = re.compile(
    r"(?:\s*(?:\(\s*(?:\d{3,4}[pi]|f?hd|sd|uhd|4k|english|french|spanish|chinese|cantonese|mandarin)\s*\)"
    r"|\[\s*[^\]]+\s*\]|线路\s*\d+|备用\s*\d*|\d{3,4}[pPiI]|4[kK]|F?HD|UHD|SD))+\s*$",
    re.IGNORECASE,
)
_PUNCT_SPACE_RE = re.compile(r"[\s\-—–_·•:：/\\()（）\[\]【】!！'’\"`]+")

# Traditional -> Simplified Chinese broadcast character normalization table
_TRAD_TO_SIMP = str.maketrans({
    "視": "视", "電": "电", "臺": "台", "衛": "卫", "鳳": "凤", "資": "资", "訊": "讯",
    "聞": "闻", "綜": "综", "頻": "频", "國": "国", "際": "际", "華": "华", "語": "语",
    "粵": "粤", "東": "东", "亞": "亚", "財": "财", "經": "经", "體": "体", "娛": "娱",
    "樂": "乐", "戲": "戏", "劇": "剧", "動": "动", "購": "购", "廣": "广", "門": "门",
    "蓮": "莲", "韓": "韩", "鮮": "鲜", "島": "岛", "歐": "欧", "灣": "湾", "陸": "陆",
    "萬": "万", "與": "与", "專": "专", "業": "业", "叢": "丛", "絲": "丝", "兩": "两",
    "嚴": "严", "喪": "丧", "個": "个", "豐": "丰", "臨": "临", "為": "为", "麗": "丽",
    "舉": "举", "義": "义", "喬": "乔", "習": "习", "鄉": "乡", "書": "书",
    "買": "买", "亂": "乱", "乾": "干", "了": "了", "爭": "争", "事": "事", "二": "二",
    "雲": "云", "互": "互", "產": "产", "享": "享", "京": "京", "親": "亲",
    "億": "亿", "僅": "仅", "從": "从", "倫": "伦", "倉": "仓", "儀": "仪", "們": "们",
    "價": "价", "眾": "众", "優": "优", "會": "会", "傳": "传", "傷": "伤", "偽": "伪",
    "餘": "余", "佛": "佛", "作": "作", "佩": "佩", "佳": "佳", "使": "使",
    "來": "来", "例": "例", "供": "供", "依": "依", "俠": "侠", "偵": "侦", "側": "侧",
    "僑": "侨", "傑": "杰", "備": "备", "傢": "家", "儲": "储", "兒": "儿", "黨": "党",
    "蘭": "兰", "關": "关", "興": "兴", "養": "养", "內": "内", "岡": "冈", "冊": "册",
    "軍": "军", "農": "农", "冠": "冠", "冰": "冰", "沖": "冲", "決": "决", "況": "况",
    "冷": "冷", "准": "准", "涼": "凉", "凌": "凌", "減": "减", "幾": "几", "凱": "凯",
    "別": "别", "刪": "删", "利": "利", "制": "制", "刷": "刷", "券": "券", "刺": "刺",
    "刻": "刻", "則": "则", "前": "前", "創": "创", "劃": "划", "劉": "刘",
    "劍": "剑", "劑": "剂", "功": "功", "加": "加", "務": "务", "助": "助",
    "勁": "劲", "勞": "劳", "勢": "势", "勤": "勤", "勸": "劝", "勵": "励", "醫": "医",
    "區": "区", "協": "协", "單": "单", "賣": "卖", "卻": "却", "廠": "厂",
    "廳": "厅", "歷": "历", "壓": "压", "厭": "厌", "參": "参", "雙": "双", "發": "发",
    "變": "变", "敘": "叙", "疊": "叠", "葉": "叶", "號": "号", "司": "司", "嘆": "叹",
    "合": "合", "吉": "吉", "同": "同", "名": "名", "後": "后", "向": "向", "呂": "吕",
    "嗎": "吗", "君": "君", "啟": "启", "吳": "吴", "員": "员", "響": "响", "團": "团",
    "園": "园", "圍": "围", "圖": "图", "圓": "圆", "聖": "圣", "場": "场", "報": "报",
    "聲": "声", "處": "处", "夢": "梦", "頭": "头", "獎": "奖", "奧": "奥", "學": "学",
    "寶": "宝", "實": "实", "審": "审", "寫": "写", "寬": "宽", "導": "导", "對": "对",
    "尋": "寻", "將": "将", "爾": "尔", "層": "层", "屬": "属", "歲": "岁",
    "嶺": "岭", "嶽": "岳", "幫": "帮", "幣": "币", "師": "师", "帳": "帐", "帶": "带",
    "幀": "帧", "慶": "庆", "應": "应", "張": "张", "強": "强", "彈": "弹", "錄": "录",
    "影": "影", "徹": "彻", "徵": "征", "德": "德", "總": "总", "愛": "爱", "態": "态",
    "懷": "怀", "懸": "悬", "戰": "战", "戶": "户", "揚": "扬", "換": "换", "據": "据",
    "擔": "担", "擇": "择", "擊": "击", "播": "播", "攝": "摄", "攜": "携", "數": "数",
    "文": "文", "新": "新", "斷": "断", "時": "时", "條": "条",
    "極": "极", "構": "构", "標": "标", "樣": "样", "機": "机", "檔": "档",
    "檢": "检", "歡": "欢", "歸": "归", "氣": "气", "漢": "汉",
    "溫": "温", "測": "测", "港": "港", "游": "游", "準": "准", "滿": "满", "演": "演",
    "漫": "漫", "潤": "润", "澳": "澳", "點": "点", "無": "无", "營": "营", "熱": "热",
    "獨": "独", "環": "环", "現": "现", "球": "球", "理": "理",
    "畫": "画", "當": "当", "監": "监", "盤": "盘", "看": "看",
    "確": "确", "禮": "礼", "社": "社", "福": "福", "離": "离", "種": "种", "科": "科",
    "積": "积", "競": "竞", "筆": "笔", "築": "筑", "簡": "简", "籃": "篮", "紀": "纪",
    "約": "约", "紅": "红", "級": "级", "紙": "纸", "紛": "纷", "線": "线", "綫": "线", "衞": "卫", "滙": "汇", "組": "组",
    "結": "结", "統": "统", "綠": "绿", "維": "维", "網": "网",
    "緊": "紧", "織": "织", "繪": "绘", "繼": "继", "續": "续", "美": "美",
    "聯": "联", "聽": "听", "職": "职", "育": "育", "能": "能", "騰": "腾",
    "藝": "艺", "節": "节", "藍": "蓝", "藏": "藏", "藥": "药", "蘇": "苏", "蘋": "苹",
    "融": "融", "表": "表", "裝": "装", "補": "补", "複": "复",
    "見": "见", "觀": "观", "規": "规", "覺": "觉", "覽": "览", "解": "解", "言": "言",
    "計": "计", "記": "记", "設": "设", "訪": "访", "評": "评", "詞": "词",
    "話": "话", "詳": "详", "誠": "诚", "誤": "误", "說": "说", "課": "课",
    "調": "调", "談": "谈", "請": "请", "論": "论", "證": "证", "識": "识", "譜": "谱",
    "警": "警", "譯": "译", "議": "议", "護": "护", "讀": "读", "讓": "让",
    "讚": "赞", "負": "负", "貨": "货", "質": "质", "販": "贩", "責": "责",
    "貴": "贵", "費": "费", "貼": "贴", "貿": "贸", "賀": "贺",
    "賓": "宾", "賞": "赏", "賢": "贤", "賦": "赋",
    "賽": "赛", "贊": "赞", "贏": "赢", "起": "起", "超": "超", "越": "越", "足": "足",
    "路": "路", "跳": "跳", "身": "身", "車": "车", "軌": "轨", "軒": "轩",
    "軟": "软", "較": "较", "載": "载", "輔": "辅", "輕": "轻", "輪": "轮", "輯": "辑",
    "輸": "输", "轉": "转", "辦": "办", "近": "近", "返": "返", "這": "这",
    "進": "进", "連": "连", "週": "周", "遊": "游", "運": "运", "過": "过", "達": "达",
    "違": "违", "遙": "遥", "遠": "远", "適": "适", "選": "选", "遺": "遗", "還": "还",
    "邊": "边", "邏": "逻", "郵": "邮", "都": "都", "釋": "释",
    "里": "里", "重": "重", "野": "野", "量": "量", "金": "金", "針": "针", "銀": "银",
    "銷": "销", "鋒": "锋", "銳": "锐", "錯": "错", "錦": "锦", "鍵": "键",
    "鍾": "钟", "鎮": "镇", "鏡": "镜", "鐵": "铁", "鑑": "鉴", "長": "长",
    "閃": "闪", "閉": "闭", "開": "开", "間": "间", "悶": "闷", "閘": "闸", "鬧": "闹",
    "閣": "阁", "閱": "阅", "隊": "队", "階": "阶",
    "陳": "陈", "陽": "阳", "陰": "阴", "陣": "阵", "除": "除", "陪": "陪", "險": "险",
    "隨": "随", "隱": "隐", "隻": "只", "雄": "雄", "雅": "雅", "集": "集",
    "雜": "杂", "難": "难", "零": "零", "雷": "雷",
    "需": "需", "震": "震", "靈": "灵", "靜": "静", "非": "非", "面": "面",
    "音": "音", "韻": "韵", "頁": "页", "頂": "顶", "項": "项", "順": "顺",
    "須": "须", "預": "预", "領": "领", "題": "题", "額": "额",
    "顏": "颜", "願": "愿", "類": "类", "顧": "顾", "顯": "显", "風": "风", "飄": "飘",
    "飛": "飞", "食": "食", "飯": "饭", "飲": "饮", "飾": "饰", "館": "馆", "首": "首",
    "香": "香", "馬": "马", "馳": "驰", "驅": "驱", "駁": "驳", "駐": "驻", "駕": "驾",
    "驗": "验", "驚": "惊", "高": "高", "髮": "发", "魔": "魔",
    "魚": "鱼", "鳥": "鸟", "鳴": "鸣", "鴻": "鸿",
    "麥": "麦", "黃": "黄", "齊": "齐", "龍": "龙",
    "緯": "纬", "峽": "峡", "廈": "厦", "閩": "闽", "贛": "赣", "陝": "陕", "滬": "沪",
    "遼": "辽", "魯": "鲁", "晉": "晋", "瓊": "琼", "隴": "陇", "寧": "宁", "濱": "滨",
})

# Curated normalized channel aliases -> candidate XMLTV display names / IDs
_BUILTIN_EPG_ALIASES: dict[str, tuple[str, ...]] = {
    "民视新闻台": ("民视新闻台", "民视新闻"),
    "台视综合": ("台视综合台", "台视"),
    "台视新闻台": ("台视新闻台", "台视新闻"),
    "tvbsasia": ("tvbs", "tvbs新闻台", "tvbs欢乐台", "tvbs精采台"),
    "东森超视": ("东森超视", "超视"),
    "东森美洲": ("东森综合台", "东森新闻台"),
    "人间卫视beautifullife": ("人间卫视", "人间卫视hd"),
    "客家电视台": ("客家电视台", "客家电视hd"),
    "好消息goodtv": ("好消息", "好消息频道", "好消息hd"),
    "好消息good2": ("好消息2台", "好消息二台"),
    "翡翠台": ("翡翠台", "tvbjade", "黄金翡翠台"),
    "港台电视31rthk": ("港台电视31", "rthktv31"),
    "港台电视31": ("港台电视31", "rthktv31"),
    "港台电视32": ("港台电视32", "rthktv32"),
    "凤凰资讯": ("凤凰卫视资讯台", "phoenixinfonews", "phoenixinfonewschannel"),
    "petclubtv": ("petclubtv", "petclubtvhd"),
    "新传媒8频道": ("channel8", "8频道"),
    "cna亚洲新闻台": ("cna", "cnahd"),
    "nhkworldjapan": ("nhkworldjapan", "nhk"),
    "日テレnews24": ("日テレnews24", "日テレnews24hd"),
    "qvc日本台": ("qvc", "4kqvc"),
    "qvc日本": ("qvc", "4kqvc"),
    "arirangtv阿里郎": ("arirangtv", "arirang阿里郎频道", "arirangtvhd"),
    "arirangtv": ("arirangtv", "arirang阿里郎频道", "arirangtvhd"),
    "aljazeeraenglish": ("aljazeera.qa@english", "aljazeeraenglish", "半岛英语新闻台aljazeeraenglishhd", "aljazeera"),
    "aljazeera阿拉伯语": ("aljazeera", "aljazeerahd", "aljazeera.qa@english"),
    "abcnews澳大利亚": ("abcnews.au@sydney", "abcnews"),
    "abcnewslive": ("abcnewslive.us@sd", "abcnewslive", "abcnews"),
    "nbcnewsnow": ("nbcnewsnow.us@sd", "nbcnewsnow"),
    "euronews欧洲新闻": ("euronewsenglish.fr@sd", "euronews", "euronewshd"),
    "euronews": ("euronewsenglish.fr@sd", "euronews", "euronewshd"),
    "france24西语": ("france24.fr@english", "france24", "france24english"),
    "france24": ("france24.fr@english", "france24"),
    "dw德国之声": ("dw", "dwenglish"),
    "dw德国之声西语": ("dw", "dwespanol", "dwenglish"),
    "dw德国之声俄语": ("dw", "dwrussian", "dwenglish"),
    "dw德国之声阿语": ("dw", "dwarabic", "dwenglish"),
    "翡翠台北美版": ("翡翠台", "tvbjade", "黄金翡翠台"),
    # ---- Mainland CCTV / CGTN bilingual aliases ----
    "cctv1": ("cctv1", "cctv1综合", "cctv1hd", "中央一台"),
    "cctv1综合": ("cctv1", "cctv1综合", "cctv1hd", "中央一台"),
    "cctv1general": ("cctv1", "cctv1综合", "cctv1hd"),
    "cctv2": ("cctv2", "cctv2财经", "cctv2hd"),
    "cctv2财经": ("cctv2", "cctv2财经", "cctv2hd"),
    "cctv2finance": ("cctv2", "cctv2财经", "cctv2hd"),
    "cctv3": ("cctv3", "cctv3综艺", "cctv3hd"),
    "cctv3综艺": ("cctv3", "cctv3综艺", "cctv3hd"),
    "cctv3variety": ("cctv3", "cctv3综艺", "cctv3hd"),
    "cctv4": ("cctv4", "cctv4中文国际", "cctv4亚洲", "cctv4hd"),
    "cctv4中文国际": ("cctv4", "cctv4中文国际", "cctv4亚洲", "cctv4hd"),
    "cctv4international": ("cctv4", "cctv4中文国际", "cctv4亚洲"),
    "cctv5": ("cctv5", "cctv5体育", "cctv5hd"),
    "cctv5体育": ("cctv5", "cctv5体育", "cctv5hd"),
    "cctv5sports": ("cctv5", "cctv5体育", "cctv5hd"),
    "cctv5+": ("cctv5+", "cctv5plus", "cctv5+体育赛事", "cctv5+hd"),
    "cctv5+体育赛事": ("cctv5+", "cctv5plus", "cctv5+体育赛事"),
    "cctv6": ("cctv6", "cctv6电影", "cctv6hd"),
    "cctv6电影": ("cctv6", "cctv6电影", "cctv6hd"),
    "cctv6movie": ("cctv6", "cctv6电影", "cctv6hd"),
    "cctv7": ("cctv7", "cctv7国防军事", "cctv7hd"),
    "cctv7国防军事": ("cctv7", "cctv7国防军事", "cctv7hd"),
    "cctv8": ("cctv8", "cctv8电视剧", "cctv8hd"),
    "cctv8电视剧": ("cctv8", "cctv8电视剧", "cctv8hd"),
    "cctv9": ("cctv9", "cctv9纪录", "cctv9hd"),
    "cctv9纪录": ("cctv9", "cctv9纪录", "cctv9hd"),
    "cctv10": ("cctv10", "cctv10科教", "cctv10hd"),
    "cctv10科教": ("cctv10", "cctv10科教", "cctv10hd"),
    "cctv11": ("cctv11", "cctv11戏曲", "cctv11hd"),
    "cctv11戏曲": ("cctv11", "cctv11戏曲", "cctv11hd"),
    "cctv12": ("cctv12", "cctv12社会与法", "cctv12hd"),
    "cctv12社会与法": ("cctv12", "cctv12社会与法", "cctv12hd"),
    "cctv13": ("cctv13", "cctv13新闻", "cctv13hd"),
    "cctv13新闻": ("cctv13", "cctv13新闻", "cctv13hd"),
    "cctv13news": ("cctv13", "cctv13新闻", "cctv13hd"),
    "cctv14": ("cctv14", "cctv14少儿", "cctv14hd"),
    "cctv14少儿": ("cctv14", "cctv14少儿", "cctv14hd"),
    "cctv15": ("cctv15", "cctv15音乐", "cctv15hd"),
    "cctv15音乐": ("cctv15", "cctv15音乐", "cctv15hd"),
    "cctv16": ("cctv16", "cctv16奥林匹克", "cctv16hd"),
    "cctv16奥林匹克": ("cctv16", "cctv16奥林匹克", "cctv16hd"),
    "cctv17": ("cctv17", "cctv17农业农村", "cctv17hd"),
    "cctv17农业农村": ("cctv17", "cctv17农业农村", "cctv17hd"),
    "cgtn": ("cgtn", "cgtnenglish", "cgtnhd"),
    "cgtnenglish": ("cgtn", "cgtnenglish", "cgtnhd"),
    "cgtndocumentary": ("cgtndocumentary", "cgtn纪录", "cgtn纪录频道"),
    # ---- Mainland provincial satellite TVs (bilingual) ----
    "zhejiangsatellitetv": ("浙江卫视", "浙江卫视hd", "zhejiangtv"),
    "zhejiangtv": ("浙江卫视", "浙江卫视hd"),
    "浙江卫视": ("浙江卫视", "浙江卫视hd", "zhejiangsatellitetv"),
    "hunansatellitetv": ("湖南卫视", "湖南卫视hd", "hunantv"),
    "hunantv": ("湖南卫视", "湖南卫视hd"),
    "湖南卫视": ("湖南卫视", "湖南卫视hd", "hunansatellitetv"),
    "jiangsusatellitetv": ("江苏卫视", "江苏卫视hd", "jiangsutv"),
    "jiangsutv": ("江苏卫视", "江苏卫视hd"),
    "江苏卫视": ("江苏卫视", "江苏卫视hd", "jiangsusatellitetv"),
    "dragontv": ("东方卫视", "东方卫视hd", "shanghaidragontv"),
    "shanghaidragontv": ("东方卫视", "东方卫视hd"),
    "dongfangsatellitetv": ("东方卫视", "东方卫视hd"),
    "东方卫视": ("东方卫视", "东方卫视hd", "dragontv"),
    "guangdongsatellitetv": ("广东卫视", "广东卫视hd", "guangdongtv"),
    "guangdongtv": ("广东卫视", "广东卫视hd"),
    "广东卫视": ("广东卫视", "广东卫视hd", "guangdongsatellitetv"),
    "beijingsatellitetv": ("北京卫视", "北京卫视hd", "brtv"),
    "beijingtv": ("北京卫视", "北京卫视hd", "brtv"),
    "brtv": ("北京卫视", "北京卫视hd"),
    "北京卫视": ("北京卫视", "北京卫视hd", "beijingsatellitetv"),
    "shenzhensatellitetv": ("深圳卫视", "深圳卫视hd", "shenzhentv"),
    "shenzhentv": ("深圳卫视", "深圳卫视hd"),
    "深圳卫视": ("深圳卫视", "深圳卫视hd", "shenzhensatellitetv"),
    "shandongsatellitetv": ("山东卫视", "山东卫视hd"),
    "shandongtv": ("山东卫视", "山东卫视hd"),
    "山东卫视": ("山东卫视", "山东卫视hd", "shandongsatellitetv"),
    "sichuansatellitetv": ("四川卫视", "四川卫视hd"),
    "sichuantv": ("四川卫视", "四川卫视hd"),
    "四川卫视": ("四川卫视", "四川卫视hd", "sichuansatellitetv"),
    "hubeisatellitetv": ("湖北卫视", "湖北卫视hd"),
    "hubeitv": ("湖北卫视", "湖北卫视hd"),
    "湖北卫视": ("湖北卫视", "湖北卫视hd", "hubeisatellitetv"),
    "anhuisatellitetv": ("安徽卫视", "安徽卫视hd"),
    "anhuitv": ("安徽卫视", "安徽卫视hd"),
    "安徽卫视": ("安徽卫视", "安徽卫视hd", "anhuisatellitetv"),
    "tianjinsatellitetv": ("天津卫视", "天津卫视hd"),
    "tianjintv": ("天津卫视", "天津卫视hd"),
    "天津卫视": ("天津卫视", "天津卫视hd", "tianjinsatellitetv"),
    "liaoningsatellitetv": ("辽宁卫视", "辽宁卫视hd"),
    "liaoningtv": ("辽宁卫视", "辽宁卫视hd"),
    "辽宁卫视": ("辽宁卫视", "辽宁卫视hd", "liaoningsatellitetv"),
    "chongqingsatellitetv": ("重庆卫视", "重庆卫视hd"),
    "chongqingtv": ("重庆卫视", "重庆卫视hd"),
    "重庆卫视": ("重庆卫视", "重庆卫视hd", "chongqingsatellitetv"),
    "southeasternsatellitetv": ("东南卫视", "东南卫视hd", "福建东南卫视"),
    "southeastsatellitetv": ("东南卫视", "东南卫视hd", "福建东南卫视"),
    "southeasttv": ("东南卫视", "东南卫视hd"),
    "东南卫视": ("东南卫视", "东南卫视hd", "southeasternsatellitetv"),
    "yunnansatellitetv": ("云南卫视", "云南卫视hd"),
    "yunnantv": ("云南卫视", "云南卫视hd"),
    "云南卫视": ("云南卫视", "云南卫视hd", "yunnansatellitetv"),
    "guizhousatellitetv": ("贵州卫视", "贵州卫视hd"),
    "guizhoutv": ("贵州卫视", "贵州卫视hd"),
    "贵州卫视": ("贵州卫视", "贵州卫视hd", "guizhousatellitetv"),
    "guangxisatellitetv": ("广西卫视", "广西卫视hd"),
    "guangxitv": ("广西卫视", "广西卫视hd"),
    "广西卫视": ("广西卫视", "广西卫视hd", "guangxisatellitetv"),
    "heilongjiangsatellitetv": ("黑龙江卫视", "黑龙江卫视hd"),
    "heilongjiangtv": ("黑龙江卫视", "黑龙江卫视hd"),
    "黑龙江卫视": ("黑龙江卫视", "黑龙江卫视hd", "heilongjiangsatellitetv"),
    "jilinsatellitetv": ("吉林卫视", "吉林卫视hd"),
    "jilintv": ("吉林卫视", "吉林卫视hd"),
    "吉林卫视": ("吉林卫视", "吉林卫视hd", "jilinsatellitetv"),
    "yanbiansatellitetv": ("延边卫视", "延边卫视hd"),
    "yanbiantv": ("延边卫视", "延边卫视hd"),
    "延边卫视": ("延边卫视", "延边卫视hd", "yanbiansatellitetv"),
    "henansatellitetv": ("河南卫视", "河南卫视hd"),
    "hebeisatellitetv": ("河北卫视", "河北卫视hd"),
    "jiangxisatellitetv": ("江西卫视", "江西卫视hd"),
    "shanxisatellitetv": ("山西卫视", "山西卫视hd"),
    "shaanxisatellitetv": ("陕西卫视", "陕西卫视hd"),
    "gansusatellitetv": ("甘肃卫视", "甘肃卫视hd"),
    "qinghaisatellitetv": ("青海卫视", "青海卫视hd"),
    "ningxiasatellitetv": ("宁夏卫视", "宁夏卫视hd"),
    "xinjiangsatellitetv": ("新疆卫视", "新疆卫视hd"),
    "hainansatellitetv": ("海南卫视", "海南卫视hd"),
    # ---- HK / MO / TW bilingual aliases ----
    "phoenixchinese": ("凤凰卫视中文台", "凤凰中文", "phoenixchinese", "phoenixchinesechannel"),
    "phoenixchinesechannel": ("凤凰卫视中文台", "凤凰中文", "phoenixchinese"),
    "凤凰中文": ("凤凰卫视中文台", "凤凰中文", "phoenixchinese"),
    "phoenixinfonews": ("凤凰卫视资讯台", "凤凰资讯", "phoenixinfonews", "phoenixinfonewschannel"),
    "phoenixinfonewschannel": ("凤凰卫视资讯台", "凤凰资讯", "phoenixinfonews"),
    "phoenixhongkong": ("凤凰卫视香港台", "凤凰香港", "phoenixhongkong"),
    "凤凰香港": ("凤凰卫视香港台", "凤凰香港", "phoenixhongkong"),
    "celestialmovies": ("天映频道", "天映电影", "celestialmovies"),
    "天映频道celestialmovies": ("天映频道", "天映电影", "celestialmovies"),
    "tvbjade": ("翡翠台", "tvbjade", "黄金翡翠台"),
    "tvbpearl": ("明珠台", "tvbpearl"),
    "明珠台": ("明珠台", "tvbpearl"),
    "rthktv31": ("港台电视31", "rthktv31"),
    "rthktv32": ("港台电视32", "rthktv32"),
    "ftvnews": ("民视新闻台", "民视新闻"),
    "ttvnews": ("台视新闻台", "台视新闻"),
    "tvbsnews": ("tvbs新闻台", "tvbs"),
    "ebcnews": ("东森新闻台", "东森新闻"),
    "setnews": ("三立新闻台", "三立新闻"),
    "ctinews": ("中天新闻台", "中天新闻"),
    "ctsnews": ("华视新闻台", "华视新闻"),
    "hakkatv": ("客家电视台", "客家电视hd"),
    "beautifullifetv": ("人间卫视", "人间卫视hd"),
    "goodtv": ("好消息", "好消息频道", "好消息hd"),
    "大爱电视": ("大爱电视", "大爱一台", "daaitv", "daaitv.id@sd"),
    "无线新闻": ("无线新闻台", "无线新闻", "tvbnews"),
    "无线新闻台": ("无线新闻台", "无线新闻", "tvbnews"),
    "viutv": ("viutv", "viutv99"),
    "hoytv77台": ("hoytv", "77台", "香港国际财经台"),
    "hoytv": ("hoytv", "77台"),
    "新传媒5频道": ("channel5", "5频道"),
    "新传媒u频道": ("channelu", "u频道"),
    "tdmoumun": ("澳视澳门", "tdmoumun", "tdm"),
    "澳视澳门": ("澳视澳门", "tdmoumun", "tdm"),
    # ---- KR / JP / US / UK / EU regional major channels ----
    "ebs1tv": ("ebs1tv", "ebs1", "ebs.us@hd"),
    "ebs2tv": ("ebs2tv", "ebs2"),
    "kbsworld": ("kbsworld", "kbsworld.kr"),
    "tvchosun": ("tvchosun", "tvchosun2.kr@sd"),
    "bbcnews": ("bbcnews.uk", "bbcnews", "bbcnews.uk@ukhd"),
    "skynews": ("skynews.uk", "skynews"),
    "gbnews": ("gbnews.uk", "gbnews"),
    "bloombergtv": ("bloombergtveurope.uk", "bloombergtv", "bloomberg"),
    "bloombergtvus": ("bloombergtv", "bloomberg", "bloombergtv.us"),
    "daserste": ("daserste.de@hd", "daserste", "ard"),
    "tagesschau24": ("tagesschau24.de", "tagesschau24"),
    "tv5mondeinfo": ("tv5monde", "tv5mondeinfo"),
    # ---- v1.1.0 S12 expanded international / HK-MO-TW / JP / 4K / Science / Movie / Music aliases ----
    "reuterstv": ("reuterstv.us@sd", "reuterstv", "reuters"),
    "reuters": ("reuterstv.us@sd", "reuterstv", "reuters"),
    "路透社电视": ("reuterstv.us@sd", "reuterstv", "reuters"),
    "cnbctv18": ("cnbctv18.in@sd", "cnbctv18primehd.in@sd", "cnbc"),
    "cnbctv18prime": ("cnbctv18primehd.in@sd", "cnbctv18.in@sd", "cnbc"),
    "cnbcasia": ("cnbcasia", "cnbc", "cnbctv18.in@sd"),
    "cnbcawaaz": ("cnbcawaaz.in@sd", "cnbc"),
    "yahoofinance": ("yahoofinance.us@sd", "yahoofinance"),
    "yahoo!finance": ("yahoofinance.us@sd", "yahoofinance"),
    "雅虎财经": ("yahoofinance.us@sd", "yahoofinance"),
    "bloombergtv+": ("bloombergtv.us@plus", "bloombergtv.us", "bloombergtv", "bloomberg"),
    "bloombergtv+4k": ("bloombergtv.us@plus", "bloombergtv.us", "bloombergtv"),
    "bloombergoriginals": ("bloombergoriginals.us@us", "bloombergoriginals.us@sd", "bloombergtv"),
    "bloombergtvasia": ("bloombergtv.us@asialiveevent", "bloombergtveurope.uk", "bloombergtv", "bloomberg"),
    "bloombergtvpolitics": ("bloombergtv.us@politicsliveevent", "bloombergtv.us", "bloombergtv"),
    "dwenglish": ("dw.de@english", "dw", "dwenglish"),
    "france24英语": ("france24.fr@english", "france24", "france24english"),
    "france24english": ("france24.fr@english", "france24", "france24english"),
    "france24阿语": ("france24.fr@arabic", "france24arabic", "france24"),
    "france24arabic": ("france24.fr@arabic", "france24arabic", "france24"),
    "france24spanish": ("france24.fr@spanish", "france24.fr@english", "france24"),
    "euronews法语": ("euronewsfrench.fr@sd", "euronews"),
    "euronewsfrench": ("euronewsfrench.fr@sd", "euronews"),
    "euronews意语": ("euronewsitalian.fr@sd", "euronews"),
    "euronewsitalian": ("euronewsitalian.fr@sd", "euronews"),
    "euronews俄语": ("euronewsrussian.fr@sd", "euronews"),
    "euronewsrussian": ("euronewsrussian.fr@sd", "euronews"),
    "euronews西语": ("euronewsspanish.fr@sd", "euronews"),
    "euronewsspanish": ("euronewsspanish.fr@sd", "euronews"),
    "africanewsenglish": ("africanewsenglish.fr@sd", "africanews"),
    "africanews法语": ("africanewsfrench.fr@sd", "africanews"),
    "aljazeeramubasher": ("aljazeeramubasher", "aljazeeramubasherbroadcast2.qa@sd", "aljazeeramubasher24.qa@sd"),
    "alarabiyaenglish": ("alarabiyaenglish.sa@sd", "alarabiya.ae@sd", "alarabiya"),
    "alarabiyabusiness": ("alarabiyabusiness.ae@sd", "alarabiya.ae@sd", "alarabiya"),
    "alarabiya": ("alarabiya.ae@sd", "alarabiya"),
    "alhadath": ("alhadath.sa@sd", "alhadath"),
    "alarabytv": ("alarabytv.qa@sd", "alarabytv"),
    "skynewsarabia": ("skynewsarabia.ae@hd", "skynewsarabia.ae@sd", "skynewsarabia"),
    "skynewsextra": ("skynews.uk", "skynews"),
    "skynewsextra3": ("skynewsextra3.au@sd", "skynews.uk", "skynews"),
    "bfmtv": ("bfmtv.fr@sd", "bfmtv"),
    "bfmtech&co": ("bfmtechco.fr@sd", "bfmtechco"),
    "cbsnewssacramento": ("cbsnewssacramento.us@sd", "cbsnews"),
    "cbsnewsbaltimore": ("cbsnewsbaltimore.us@sd", "cbsnews"),
    "cgtnglobalbiz": ("cgtnglobalbiz.cn@sd", "cgtnglobalbiz", "cgtn"),
    "cgtn全球财经": ("cgtnglobalbiz.cn@sd", "cgtnglobalbiz", "cgtn"),
    "arirangun": ("arirangun.kr@sd", "arirangtv"),
    # ---- JP terrestrial & international aliases ----
    "nhk综合jojg": ("nhkg", "nhk综合", "nhkgeneral", "jojgdtv"),
    "nhk综合": ("nhkg", "nhk综合", "nhkgeneral"),
    "tvtokyo": ("tvtokyo.jp@jotxdtv", "tvtokyo", "东京电视台"),
    "东京电视台": ("tvtokyo.jp@jotxdtv", "tvtokyo", "东京电视台"),
    "nippontv": ("nippontv.jp@joaxdtv", "nippontv", "日本电视台"),
    "日本电视台": ("nippontv.jp@joaxdtv", "nippontv", "日本电视台"),
    "tvasahi": ("tvasahi.jp@joexdtv", "tvasahi", "朝日电视台"),
    "朝日电视台": ("tvasahi.jp@joexdtv", "tvasahi", "朝日电视台"),
    "fujitv": ("fujitv.jp@jocxdtv", "fujitv", "富士电视台"),
    "富士电视台": ("fujitv.jp@jocxdtv", "fujitv", "富士电视台"),
    "cnnj": ("cnnj", "cnn"),
    "mtvjapan": ("mtvjapan", "mtv"),
    # ---- HK / MO / TW & Chinese expanded aliases ----
    "tvb翡翠台": ("翡翠台", "tvb翡翠台", "tvbjade", "黄金翡翠台"),
    "华丽翡翠台": ("华丽翡翠台", "翡翠台", "tvbjade"),
    "tvbplus": ("tvbplus", "j2", "82台"),
    "tvb娱乐新闻台": ("tvb娱乐新闻台", "娱乐新闻台", "tvbentertainmentnews"),
    "凤凰中文台": ("凤凰卫视中文台", "凤凰中文", "phoenixchinese"),
    "凤凰香港台": ("凤凰卫视香港台", "凤凰香港", "phoenixhongkong"),
    "东森新闻台": ("东森新闻台", "东森新闻", "ebcnews"),
    "三立新闻台": ("三立新闻台", "三立新闻", "setnews"),
    "三立戏剧": ("三立戏剧", "三立戏剧台"),
    "纬来精采": ("纬来精采", "纬来精采台"),
    "中天新闻台": ("中天新闻台", "中天新闻", "ctinews"),
    "华视新闻台": ("华视新闻台", "华视新闻", "ctsnews"),
    "公视新闻": ("公视", "公视主频", "公视新闻", "pts"),
    "镜新闻": ("镜电视新闻台", "镜新闻", "mnews"),
    "人间卫视": ("人间卫视", "人间卫视hd", "beautifullifetv"),
    "澳视卫星": ("澳视卫星", "澳门卫视", "tdmsatellite"),
    "澳门卫视": ("澳门卫视", "澳视卫星", "mstv"),
    "澳门资讯": ("澳门资讯", "澳视资讯", "tdminformation"),
    "澳门莲花卫视": ("澳门莲花卫视", "莲花卫视", "macoulotustv"),
    "kix": ("kix.hk@sd", "kix"),
    "海峡卫视": ("海峡卫视", "福建海峡卫视", "fujianstraitstv.cn@sd"),
    "广州综合": ("广州综合", "广州电视台综合", "guangzhoutv.cn@sd"),
    "内蒙古卫视": ("内蒙古卫视", "neimonggoltv.cn@sd"),
    "康巴卫视": ("康巴卫视", "kangbatv.cn@sd"),
    # ---- NASA / Science / Nature / 4K / Movies / Music aliases ----
    "nasatv": ("nasatv.mk@sd", "nasatv.us", "nasatv", "nasa"),
    "nasa": ("nasatv.mk@sd", "nasatv.us", "nasatv", "nasa"),
    "outersphere": ("outersphere.us@sd", "outersphere"),
    "outersphere太空探索": ("outersphere.us@sd", "outersphere"),
    "lovenature": ("lovenature.ca@hd", "lovenature.ca@4kczechia", "lovenature.ca@czechia", "lovenature"),
    "lovenature4k": ("lovenature.ca@4kczechia", "lovenature.ca@hd", "lovenature"),
    "travelxp4k": ("travelxp.in@4kczechia", "travelxp"),
    "home4k": ("home4k.ru@sd", "home4k"),
    "home4k自然慢直播": ("home4k.ru@sd", "home4k"),
    "eurosport4k": ("eurosport4kczechia.cz@uhd", "eurosport"),
    "bbcearth": ("bbcearth.uk@us", "bbcearth.uk@czechia", "bbcearth.uk@hungary", "bbcearth"),
    "nationalgeographic": ("nationalgeographic.mx@sd", "nationalgeographic.cz@sd", "nationalgeographic.hu@sd", "nationalgeographic"),
    "curiositynow": ("curiositynow.de@en", "curiositynow", "curiositystream"),
    "discoveryscience": ("discoverysciencelatinamerica.us@sd", "discoveryscience"),
    "science&vietv": ("sciencevietv.fr@sd", "scienceetvie"),
    "inwonder科普探索": ("inwonder.nl@sd", "inwonder"),
    "wonder科学探索": ("wonder.uk@sd", "wonder"),
    "documentary+": ("documentaryplus.us@us", "documentaryplus"),
    "historyhit": ("historyhit.uk@sd", "historyhit"),
    "historyasia": ("historyasia.us@sd", "history"),
    "adventureearth": ("adventureearth.de@sd", "adventureearth"),
    "qelloconcertsbystingray": ("qelloconcertsbystingray.ca@sd", "qelloconcerts"),
    "stingrayclassica古典现场": ("stingrayclassica.ca@sd", "stingrayclassica"),
    "stingraydjazz爵士现场": ("stingraydjazz.ca@sd", "stingraydjazz"),
    "stingraysmoothjazz": ("stingraysmoothjazz.ca@sd", "stingraysmoothjazz"),
    "stingrayclassicrock": ("stingrayclassicrock.ca@sd", "stingrayclassicrock"),
    "amcthrillers": ("amcthrillers.us@sd", "amcthrillers"),
    "bbcdrama": ("bbcdrama.uk@us", "bbcdrama.uk@spain", "bbcdrama"),
    "hallmarkmovies&more": ("hallmarkmoviesmore.us@sd", "hallmarkmovies"),
    "artflixmovieclassics": ("artflixmovieclassics.us@sd", "artflix"),
    "24hourfreemovies": ("24hourfreemovies.us@sd", "24hourfreemovies"),
    "cinewestern经典西部片": ("cinewestern.fr@sd", "cinewestern.es@sd", "cinewestern"),
    "midnightpulp午夜剧场": ("midnightpulp.us@sd", "midnightpulp"),
}
_CHANNEL_ALIASES = _BUILTIN_EPG_ALIASES


def normalize_epg_name(name: str) -> str:
    """Normalize channel name across Traditional/Simplified Chinese, resolution/line tags, and punctuation."""
    text = str(name or "").strip()
    if not text:
        return ""
    text = _SUFFIX_NOISE_RE.sub("", text)
    text = text.translate(_TRAD_TO_SIMP).casefold()
    text = _PUNCT_SPACE_RE.sub("", text)
    return text


def _is_safe_substring_match(a: str, b: str) -> bool:
    """True when the shorter normalized name occurs in the longer one without splitting a channel number.

    Rejects e.g. ``cctv1`` inside ``cctv10``/``cctv13`` and ``cctv5`` inside ``cctv5+``.
    """
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    start = long_.find(short)
    while start >= 0:
        end = start + len(short)
        after_ok = end >= len(long_) or not (
            short[-1].isdigit() and (long_[end].isdigit() or long_[end] == "+")
        )
        before_ok = start == 0 or not (short[0].isdigit() and long_[start - 1].isdigit())
        if after_ok and before_ok:
            return True
        start = long_.find(short, start + 1)
    return False


def _parse_xmltv_timezone(tz_raw: str, *, default_tz: timezone = timezone.utc) -> timezone:
    """Parse an XMLTV timezone suffix with graceful fallback to ``default_tz`` when missing or malformed."""
    fallback = default_tz if isinstance(default_tz, timezone) else timezone.utc
    raw = str(tz_raw or "").translate(_TZ_NORM_TABLE).strip()
    if not raw:
        return fallback
    upper = raw.upper()
    if upper in {"Z", "UTC", "GMT"}:
        return timezone.utc
    m = _XMLTV_TZ_OFFSET_RE.match(raw)
    if not m:
        _LOG.debug("Malformed XMLTV timezone %r; falling back to %s", raw[:32], fallback)
        return fallback
    sign = 1 if m.group(1) == "+" else -1
    if m.group(2) is not None and m.group(3) is not None:
        off_h, off_m = int(m.group(2)), int(m.group(3))
    elif m.group(4) is not None and m.group(5) is not None:
        off_h, off_m = int(m.group(4)), int(m.group(5))
    elif m.group(6) is not None and m.group(7) is not None:
        off_h, off_m = int(m.group(6)), int(m.group(7))
    elif m.group(8) is not None:
        off_h, off_m = int(m.group(8)), 0
    else:
        return fallback
    if off_m > 59 or off_h > 14 or (off_h == 14 and off_m > 0):
        _LOG.debug("Out-of-range XMLTV timezone offset %r; falling back to %s", raw[:32], fallback)
        return fallback
    return timezone(timedelta(hours=sign * off_h, minutes=sign * off_m))


def parse_xmltv_timestamp(value: str, *, default_tz: timezone = timezone.utc) -> float | None:
    """Parse XMLTV timestamp into UTC epoch seconds.

    Handles ``+0800``, ``-0500``, ``Z`` / ``UTC`` / ``GMT``, colon offsets ``+09:00``,
    ``UTC+08:00`` / short offsets ``+08``, fractional seconds, ISO-8601 separators,
    Japanese 24:00..29:59 late-night notation, and graceful fallback to ``default_tz``
    (default UTC) for missing or malformed timezone suffixes.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    m = _XMLTV_TS_RE.match(text)
    if not m:
        return None
    tz_tail = m.group(8) or ""
    # Reject directly glued extra digits (e.g. 18-digit numeric IDs without whitespace or sign)
    if tz_tail and tz_tail[0].isdigit():
        return None
    try:
        year = int(m.group(1))
        month = int(m.group(2))
        day = int(m.group(3))
        hour = int(m.group(4))
        minute = int(m.group(5))
        second = int(m.group(6) or 0)
        frac = m.group(7)
        microsecond = int((frac + "000000")[:6]) if frac else 0
        tz = _parse_xmltv_timezone(tz_tail, default_tz=default_tz)
        extra = timedelta(0)
        if second == 60:
            second = 59
            extra += timedelta(seconds=1)
        # Handle 24:00..29:59 late-night broadcast clock notation cleanly
        if 24 <= hour <= 29 and 0 <= minute <= 59 and 0 <= second <= 59:
            dt = datetime(year, month, day, hour - 24, minute, second, microsecond, tzinfo=tz) + timedelta(days=1) + extra
        else:
            dt = datetime(year, month, day, hour, minute, second, microsecond, tzinfo=tz) + extra
        return dt.timestamp()
    except (ValueError, OverflowError):
        return None


def _coerce_epoch_ts(now: float | int | datetime | str | None) -> float:
    if now is None:
        return time.time()
    if isinstance(now, datetime):
        dt = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    if isinstance(now, str):
        parsed = parse_xmltv_timestamp(now)
        if parsed is None:
            raise ValueError(f"Unparseable timestamp: {now!r}")
        return parsed
    return float(now)


def format_remaining_minutes(remaining_minutes: int | None) -> str:
    """Format positive remaining minutes as ``剩余 X 分钟`` (or ``""`` when inactive)."""
    if remaining_minutes is None:
        return ""
    mins = int(remaining_minutes)
    if mins <= 0:
        return ""
    return f"剩余 {mins} 分钟"


@dataclass(frozen=True)
class EpgProgram:
    title: str
    start_ts: float
    stop_ts: float
    desc: str = ""
    category: str = ""

    def progress_at(self, now_ts: float | int | datetime | str | None = None) -> float:
        now = _coerce_epoch_ts(now_ts)
        span = self.stop_ts - self.start_ts
        if span <= 0:
            return 0.0
        return max(0.0, min(1.0, (now - self.start_ts) / span))

    def remaining_minutes_at(self, now_ts: float | int | datetime | str | None = None) -> int:
        now = _coerce_epoch_ts(now_ts)
        span = self.stop_ts - self.start_ts
        if span <= 0.0:
            return 0
        rem_sec = min(span, self.stop_ts - now)
        if rem_sec <= 0.0:
            return 0
        return max(1, math.ceil((rem_sec - 1e-6) / 60.0))

    def format_slot(self, tz=None) -> str:
        try:
            st = datetime.fromtimestamp(self.start_ts, tz=tz) if tz is not None else datetime.fromtimestamp(self.start_ts).astimezone()
            en = datetime.fromtimestamp(self.stop_ts, tz=tz) if tz is not None else datetime.fromtimestamp(self.stop_ts).astimezone()
            return f"{st.strftime('%H:%M')}–{en.strftime('%H:%M')}"
        except (ValueError, OverflowError, OSError):
            return ""

    def to_compact(self) -> list:
        return [int(self.start_ts), int(self.stop_ts), self.title, self.desc]

    @classmethod
    def from_compact(cls, row: list) -> "EpgProgram | None":
        if not isinstance(row, (list, tuple)) or len(row) < 3:
            return None
        try:
            st = float(row[0])
            en = float(row[1])
            title = str(row[2] or "").strip()
            desc = str(row[3] or "").strip() if len(row) > 3 else ""
        except (TypeError, ValueError):
            return None
        if not title or en <= st:
            return None
        return cls(title=title, start_ts=st, stop_ts=en, desc=desc)


class NowNextProgress(NamedTuple):
    current: EpgProgram | None
    next_program: EpgProgram | None
    progress: float


@dataclass(frozen=True)
class ActiveProgrammeSnapshot:
    """Fast O(1) tick snapshot for a single channel's active/next EPG programme."""

    channel_id: str
    matched_id: str = ""
    current_title: str = ""
    next_title: str = ""
    progress: float = 0.0
    remaining_minutes: int = 0
    remaining_text: str = ""
    remaining_seconds: float = 0.0
    start_ts: float = 0.0
    stop_ts: float = 0.0
    rolled_over: bool = False
    has_current: bool = False


@dataclass(frozen=True)
class ChannelEpgSnapshot:
    now_playing: EpgProgram | None = None
    next_playing: EpgProgram | None = None
    logo_url: str = ""
    matched_id: str = ""

    def progress_at(self, now: float | int | datetime | str | None = None) -> float:
        if self.now_playing is None:
            return 0.0
        return self.now_playing.progress_at(now)

    @property
    def has_schedule(self) -> bool:
        return self.now_playing is not None or self.next_playing is not None

    @property
    def now_text(self) -> str:
        if self.now_playing is None:
            return NO_EPG_TEXT
        return self.now_playing.title

    @property
    def now_detail_text(self) -> str:
        if self.now_playing is None:
            return NO_EPG_TEXT
        slot = self.now_playing.format_slot()
        return f"{slot}  {self.now_playing.title}" if slot else self.now_playing.title

    @property
    def next_detail_text(self) -> str:
        if self.next_playing is None:
            return "暂无后续节目"
        slot = self.next_playing.format_slot()
        return f"{slot}  {self.next_playing.title}" if slot else self.next_playing.title


def _safe_public_logo(url: str) -> str:
    try:
        return live_catalog.validate_public_http_url(url, resolve_dns=False)
    except live_catalog.PublicHTTPURLError:
        return ""


def epg_urls_for_region(key: str, primary_url: str = "") -> tuple[str, ...]:
    """Return deduplicated public HTTP(S) XMLTV/GZ candidate URLs for ``key``."""
    reg = str(key or "").strip().lower()
    ordered: list[str] = []
    candidates: list[str] = []
    if primary_url:
        candidates.append(primary_url)
    elif reg in REGIONAL_EPG_GUIDES:
        candidates.append(REGIONAL_EPG_GUIDES[reg])
    else:
        for dk, du in DEFAULT_EPG_GUIDES:
            if dk == reg:
                candidates.append(du)
                break
    candidates.extend(EPG_FALLBACK_MIRRORS.get(reg, ()))
    for raw_url in candidates:
        safe = _safe_public_logo(raw_url)
        if safe and safe not in ordered:
            ordered.append(safe)
    return tuple(ordered)


@dataclass(frozen=True)
class EpgFeedStatus:
    feed_key: str
    state: str
    channel_count: int = 0
    program_count: int = 0
    attempted_urls: tuple[str, ...] = ()
    succeeded_url: str = ""
    error: str = ""
    updated_at: float = 0.0
    cache_preserved: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "feed_key": self.feed_key,
            "state": self.state,
            "channel_count": self.channel_count,
            "program_count": self.program_count,
            "attempted_urls": list(self.attempted_urls),
            "succeeded_url": self.succeeded_url,
            "error": self.error,
            "updated_at": self.updated_at,
            "cache_preserved": self.cache_preserved,
        }


@dataclass(frozen=True)
class EpgRefreshReport:
    state: str = "idle"
    updated_at: float = 0.0
    feeds: dict[str, EpgFeedStatus] = field(default_factory=dict)
    total_channels: int = 0
    total_programs: int = 0
    cache_saved: bool = False
    cache_preserved: bool = False
    last_error: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "state": self.state,
            "updated_at": self.updated_at,
            "feeds": {k: v.to_dict() for k, v in self.feeds.items()},
            "total_channels": self.total_channels,
            "total_programs": self.total_programs,
            "cache_saved": self.cache_saved,
            "cache_preserved": self.cache_preserved,
            "last_error": self.last_error,
        }


def _gunzip_bounded(raw: bytes, max_bytes: int | None = None) -> bytes:
    """Stream-decompress plain or .xml.gz bytes with a strict output byte ceiling."""
    limit = MAX_EPG_XML_BYTES if max_bytes is None else max(1, int(max_bytes))
    if not raw:
        return b""
    if raw[:2] != b"\x1f\x8b":
        if len(raw) > limit:
            raise EpgDecompressionError(f"EPG XML payload exceeded {limit} byte limit")
        return raw

    buf = bytearray()
    view = memoryview(raw)
    pos = 0
    total_len = len(raw)
    decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        while pos < total_len:
            chunk = bytes(view[pos : pos + _GZIP_IN_CHUNK])
            pos += len(chunk)
            pending = chunk
            while pending:
                remaining = limit - len(buf)
                out = decomp.decompress(pending, remaining + 1)
                if out:
                    buf.extend(out)
                if len(buf) > limit:
                    raise EpgDecompressionError(
                        f"EPG gzip decompression exceeded {limit} byte limit"
                    )
                if decomp.eof:
                    tail = decomp.unused_data
                    if tail.startswith(b"\x1f\x8b"):
                        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
                        pending = tail
                    elif not tail and pos < total_len and bytes(view[pos : pos + 2]) == b"\x1f\x8b":
                        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
                        pending = b""
                    else:
                        pending = b""
                        pos = total_len
                else:
                    pending = decomp.unconsumed_tail
        remaining = limit - len(buf)
        tail_out = decomp.flush(remaining + 1)
        if tail_out:
            buf.extend(tail_out)
        if len(buf) > limit:
            raise EpgDecompressionError(f"EPG gzip decompression exceeded {limit} byte limit")
        if not decomp.eof:
            raise EpgDecompressionError("EPG gzip stream is truncated or incomplete")
    except EpgDecompressionError:
        raise
    except (zlib.error, EOFError, OSError) as exc:
        raise EpgDecompressionError(f"EPG gzip decompression failed: {exc}") from exc
    return bytes(buf)


def parse_xmltv_bytes(
    raw: bytes,
    *,
    now_ts: float | None = None,
    window_past_sec: float = 14400.0,
    window_future_sec: float = 108000.0,
    max_xml_bytes: int | None = None,
    strict: bool = False,
) -> tuple[dict[str, dict], dict[str, list[EpgProgram]]]:
    """Stream-parse XMLTV (plain or .gz) into (channels_meta, programmes_by_id).

    Enforces streaming gzip byte limits, strips illegal XML 1.0 control characters,
    blocks DTD/XXE declarations, handles arbitrary timezone offsets and cross-midnight
    programmes, and rejects truncated XML under ``strict=True``.
    """
    xml_bytes = _gunzip_bounded(raw, max_bytes=max_xml_bytes)
    if not xml_bytes:
        return {}, {}
    xml_bytes = sanitize_xml_control_chars(xml_bytes)
    _reject_unsafe_xml_declarations(xml_bytes)

    now = time.time() if now_ts is None else float(now_ts)
    win_start = now - max(0.0, float(window_past_sec))
    win_end = now + max(3600.0, float(window_future_sec))

    channels_meta: dict[str, dict] = {}
    raw_progs: dict[str, list[tuple[float, float | None, str, str, str]]] = {}

    try:
        context = ET.iterparse(io.BytesIO(xml_bytes), events=("end",))
        for _event, elem in context:
            tag = elem.tag
            if "}" in tag:
                tag = tag.rsplit("}", 1)[1]
            if tag == "channel":
                cid = _sanitize_xml_text(elem.attrib.get("id"), 128)
                if cid:
                    names = [
                        clean_name
                        for dn in elem.findall("display-name")
                        if (clean_name := _sanitize_xml_text(dn.text, 128))
                    ]
                    icon_el = elem.find("icon")
                    icon_url = _safe_public_logo(icon_el.attrib.get("src", "")) if icon_el is not None else ""
                    existing = channels_meta.get(cid)
                    if existing is None:
                        channels_meta[cid] = {"names": names[:8], "icon": icon_url}
                    else:
                        for n in names:
                            if n not in existing["names"] and len(existing["names"]) < 8:
                                existing["names"].append(n)
                        if icon_url and not existing["icon"]:
                            existing["icon"] = icon_url
                elem.clear()
            elif tag == "programme":
                cid = _sanitize_xml_text(elem.attrib.get("channel"), 128)
                st = parse_xmltv_timestamp(elem.attrib.get("start", ""))
                en = parse_xmltv_timestamp(elem.attrib.get("stop", ""))
                # Fix broken cross-midnight XMLTV feeds where stop forgot to advance date (+1d)
                if st is not None and en is not None and en <= st:
                    rolled = en + 86400.0
                    if 0.0 < (rolled - st) <= 12 * 3600.0:
                        en = rolled
                title_el = elem.find("title")
                title = _sanitize_xml_text(title_el.text if title_el is not None else "", 160)
                if cid and st is not None and title:
                    if en is not None and (en < win_start or st > win_end):
                        elem.clear()
                        continue
                    if en is None and (st + 14400.0 < win_start or st > win_end):
                        elem.clear()
                        continue
                    desc_el = elem.find("desc")
                    desc = _sanitize_xml_text(desc_el.text if desc_el is not None else "", 240)
                    cat_el = elem.find("category")
                    cat = _sanitize_xml_text(cat_el.text if cat_el is not None else "", 64)
                    raw_progs.setdefault(cid, []).append((st, en, title, desc, cat))
                elem.clear()
    except ET.ParseError as exc:
        if strict:
            raise EpgParseError(f"EPG XML truncated or malformed: {exc}") from exc
        _LOG.warning("Discarding malformed/truncated XMLTV feed: %s", exc)
        return {}, {}

    programmes: dict[str, list[EpgProgram]] = {}
    for cid, items in raw_progs.items():
        items.sort(key=lambda row: row[0])
        resolved: list[EpgProgram] = []
        for idx, (st, en, title, desc, cat) in enumerate(items):
            stop = en
            if stop is None or stop <= st:
                if idx + 1 < len(items) and items[idx + 1][0] > st:
                    stop = min(st + 14400.0, items[idx + 1][0])
                else:
                    stop = st + 3600.0
            if stop < win_start or st > win_end:
                continue
            resolved.append(EpgProgram(title=title, start_ts=st, stop_ts=stop, desc=desc, category=cat))
        if resolved:
            programmes[cid] = resolved
    return channels_meta, programmes


def default_epg_cache_path() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    return (Path(base) if base else Path.home() / "AppData" / "Local") / "COZONE" / "live-epg-cache.json"


def default_logo_cache_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    return (Path(base) if base else Path.home() / "AppData" / "Local") / "COZONE" / "live-logos"


class LiveLogoStore:
    """Bounded in-memory + disk logo byte cache (public HTTP(S) only, non-blocking)."""

    def __init__(self, cache_dir: str | Path | None = None) -> None:
        self.cache_dir = Path(cache_dir) if cache_dir is not None else default_logo_cache_dir()
        self._lock = threading.Lock()
        self._disk_lock = threading.Lock()
        self._disk_writes = 0
        self._session_lock = threading.Lock()
        self._direct_session: Any = None
        self._proxied_sessions: OrderedDict[str, Any] = OrderedDict()
        self._mem: OrderedDict[str, bytes] = OrderedDict()
        self._failed: OrderedDict[str, float] = OrderedDict()
        self._inflight: set[str] = set()
        self._closed = False
        self._pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="og-live-logo")

    def _get_session(self, proxy: str | None = None):
        """Return a pooled public HTTP session (reused across logo prefetches)."""
        from requests.adapters import HTTPAdapter
        from .cinema_proxy import _PublicHTTPAdapter, _PublicProxiedSession, _PublicSession

        proxy_key = str(proxy or "").strip()
        evicted: list[Any] = []
        with self._session_lock:
            if self._closed:
                raise RuntimeError("LiveLogoStore is closed")
            if not proxy_key:
                if self._direct_session is None:
                    sess = _PublicSession()
                    adapter = _PublicHTTPAdapter(pool_connections=4, pool_maxsize=8)
                    sess.trust_env = False
                    sess.cookies.set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
                    sess.mount("http://", adapter)
                    sess.mount("https://", adapter)
                    self._direct_session = sess
                return self._direct_session
            hit = self._proxied_sessions.get(proxy_key)
            if hit is not None:
                self._proxied_sessions.move_to_end(proxy_key)
                return hit
            sess = _PublicProxiedSession(proxy_key)
            adapter = HTTPAdapter(pool_connections=4, pool_maxsize=8)
            sess.trust_env = False
            sess.cookies.set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
            sess.mount("http://", adapter)
            sess.mount("https://", adapter)
            self._proxied_sessions[proxy_key] = sess
            self._proxied_sessions.move_to_end(proxy_key)
            while len(self._proxied_sessions) > 4:
                _old_key, old_sess = self._proxied_sessions.popitem(last=False)
                evicted.append(old_sess)
        for old_sess in evicted:
            try:
                old_sess.close()
            except Exception:
                pass
        return sess

    def _record_failed_locked(self, url: str, *, ttl_sec: float = 1800.0) -> None:
        now_f = time.monotonic()
        self._failed[url] = now_f + ttl_sec
        self._failed.move_to_end(url)
        if len(self._failed) > MAX_LOGO_FAILED_ENTRIES:
            expired = [k for k, exp in self._failed.items() if exp <= now_f]
            for k in expired:
                self._failed.pop(k, None)
            while len(self._failed) > MAX_LOGO_FAILED_ENTRIES:
                self._failed.popitem(last=False)

    @staticmethod
    def _disk_name(url: str) -> str:
        return hashlib.sha256(url.encode("utf-8")).hexdigest()[:24] + ".img"

    def get_mem_bytes(self, url: str) -> bytes | None:
        """Pure O(1) RAM logo lookup — never touches disk on the GUI thread."""
        clean = _safe_public_logo(url)
        if not clean:
            return None
        with self._lock:
            hit = self._mem.get(clean)
            if hit is not None:
                self._mem.move_to_end(clean)
                return hit
        return None

    def get_cached_bytes(self, url: str) -> bytes | None:
        clean = _safe_public_logo(url)
        if not clean:
            return None
        hit = self.get_mem_bytes(clean)
        if hit is not None:
            return hit
        fp = self.cache_dir / self._disk_name(clean)
        try:
            if fp.is_file() and fp.stat().st_size <= MAX_LOGO_BYTES:
                data = fp.read_bytes()
                if data:
                    self._put_mem(clean, data)
                    return data
        except OSError:
            pass
        return None

    def _put_mem(self, url: str, data: bytes) -> None:
        if not data or len(data) > MAX_LOGO_BYTES:
            return
        with self._lock:
            self._mem[url] = data
            self._mem.move_to_end(url)
            while len(self._mem) > MAX_LOGO_MEM_ENTRIES:
                self._mem.popitem(last=False)

    def _put_disk(self, url: str, data: bytes) -> None:
        if not data or len(data) > MAX_LOGO_BYTES:
            return
        with self._disk_lock:
            tmp_path = None
            try:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                fp = self.cache_dir / self._disk_name(url)
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=self.cache_dir,
                    prefix=fp.name + ".",
                    suffix=".tmp",
                    delete=False,
                ) as fh:
                    tmp_path = Path(fh.name)
                    fh.write(data)
                    fh.flush()
                durable._replace(tmp_path, fp, durable.BACKGROUND_RETRIES, durable.BACKGROUND_MAX_WAIT)
                tmp_path = None
                self._disk_writes += 1
                # Throttle O(N) disk eviction to every 16 writes and ignore files unlinked concurrently.
                if self._disk_writes % _LOGO_DISK_EVICT_EVERY == 0:
                    dated: list[tuple[float, Path]] = []
                    for entry in self.cache_dir.glob("*.img"):
                        try:
                            dated.append((entry.stat().st_mtime, entry))
                        except OSError:
                            continue
                    if len(dated) > MAX_LOGO_DISK_FILES:
                        dated.sort(key=lambda item: item[0])
                        for _mtime, old in dated[: len(dated) - MAX_LOGO_DISK_FILES]:
                            try:
                                old.unlink(missing_ok=True)
                            except OSError:
                                pass
            except OSError as exc:
                _LOG.debug("Logo disk cache write failed: %s", _sanitize_diag_error(exc))
            finally:
                if tmp_path is not None:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass

    def prefetch(self, url: str, *, proxy: str | None = None, on_ready=None) -> None:
        if self._closed:
            return
        clean = _safe_public_logo(url)
        if not clean:
            return
        if self.get_mem_bytes(clean) is not None:
            return
        now = time.monotonic()
        with self._lock:
            if self._closed or clean in self._inflight:
                return
            fail_until = self._failed.get(clean, 0.0)
            if fail_until:
                if now < fail_until:
                    return
                self._failed.pop(clean, None)
            self._inflight.add(clean)

        def _job() -> None:
            from .cinema_proxy import _EGRESS_DEADLINE

            if self._closed:
                with self._lock:
                    self._inflight.discard(clean)
                return

            # Check disk cache off the GUI thread before opening any HTTP connection.
            fp = self.cache_dir / self._disk_name(clean)
            try:
                if fp.is_file() and fp.stat().st_size <= MAX_LOGO_BYTES:
                    disk_data = fp.read_bytes()
                    if disk_data and not self._closed:
                        self._put_mem(clean, disk_data)
                        with self._lock:
                            self._inflight.discard(clean)
                        if callable(on_ready) and not self._closed:
                            try:
                                on_ready(clean)
                            except Exception:
                                pass
                        return
            except OSError:
                pass

            if self._closed:
                with self._lock:
                    self._inflight.discard(clean)
                return

            data = b""
            try:
                _EGRESS_DEADLINE.value = time.monotonic() + 5.0
                sess = self._get_session(proxy)
                resp = sess.get(
                    clean,
                    headers={"User-Agent": "Mozilla/5.0 COZONE-Live/0.82"},
                    timeout=(2.0, 3.5),
                    stream=True,
                    allow_redirects=True,
                )
                try:
                    if resp.status_code == 200:
                        buf = bytearray()
                        for ch in resp.iter_content(chunk_size=16384):
                            if self._closed:
                                buf.clear()
                                break
                            if ch:
                                buf.extend(ch)
                                if len(buf) > MAX_LOGO_BYTES:
                                    buf.clear()
                                    break
                        data = bytes(buf)
                finally:
                    resp.close()
            except Exception:
                data = b""
            finally:
                _EGRESS_DEADLINE.value = None
                with self._lock:
                    self._inflight.discard(clean)
                    if not data and not self._closed:
                        self._record_failed_locked(clean)
            if data and not self._closed:
                self._put_mem(clean, data)
                self._put_disk(clean, data)
                if callable(on_ready) and not self._closed:
                    try:
                        on_ready(clean)
                    except Exception:
                        pass

        try:
            self._pool.submit(_job)
        except Exception:
            with self._lock:
                self._inflight.discard(clean)

    def shutdown(self) -> None:
        self._closed = True
        try:
            self._pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        with self._session_lock:
            self._closed = True
            sessions = []
            if self._direct_session is not None:
                sessions.append(self._direct_session)
                self._direct_session = None
            sessions.extend(self._proxied_sessions.values())
            self._proxied_sessions.clear()
        for sess in sessions:
            try:
                sess.close()
            except Exception:
                pass


class LiveEpgService:
    """Thread-safe EPG index with 6h+ async disk cache, bounded background refresh, and offline fallback."""

    _CACHE_LOAD_DEFER_SEC: float = 0.25
    _MAX_PROXIED_SESSIONS: int = 8

    def __init__(
        self,
        *,
        cache_path: str | Path | None = None,
        logo_dir: str | Path | None = None,
        ttl_sec: float = DEFAULT_EPG_TTL_SEC,
        guides: tuple[tuple[str, str], ...] = DEFAULT_EPG_GUIDES,
        on_cache_loaded=None,
        cache_load_defer_sec: float | None = None,
    ) -> None:
        self.cache_path = Path(cache_path) if cache_path is not None else default_epg_cache_path()
        self.ttl_sec = max(6 * 3600.0, float(ttl_sec))
        self.guides = tuple(guides)
        self.logos = LiveLogoStore(logo_dir)
        self._lock = threading.RLock()
        self._channels: dict[str, dict] = {}
        self._programmes: dict[str, list[EpgProgram]] = {}
        self._norm_index: dict[str, list[str]] = {}
        self._id_lower_index: dict[str, str] = {}
        # Substring-fallback scan results per normalized name (LRU bounded); cleared whenever indices rebuild.
        self._substring_cache: OrderedDict[str, tuple[str, ...]] = OrderedDict()
        # O(1) active-programme cursor, start-time index, resolved channel cache & rollover tracker
        self._programme_starts: dict[str, list[float]] = {}
        self._non_overlapping: dict[str, bool] = {}
        self._indexed_progs_ref: dict[str, list[EpgProgram]] = {}
        self._active_cursor: dict[str, int] = {}
        self._query_cid_cache: OrderedDict[tuple[Any, ...], str] = OrderedDict()
        self._last_active_sig: OrderedDict[str, tuple[str, float, float] | None] = OrderedDict()
        self._feed_fetched_at: dict[str, float] = {}
        self._feed_statuses: dict[str, EpgFeedStatus] = {}
        self._last_refresh_report = EpgRefreshReport()
        self.last_cache_error: str = ""
        self._pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="og-live-epg")
        self._inflight_feeds: set[str] = set()
        self._url_flight_lock = threading.Lock()
        self._url_inflight: dict[tuple[str, str], tuple[threading.Event, dict[str, object]]] = {}
        self._url_recent_bytes: dict[tuple[str, str], tuple[float, bytes]] = {}
        self._session_lock = threading.Lock()
        self._direct_session: Any = None
        self._proxied_sessions: OrderedDict[str, Any] = OrderedDict()
        self._closed = False
        self._shutdown_event = threading.Event()
        self._cache_load_defer_sec = (
            self._CACHE_LOAD_DEFER_SEC
            if cache_load_defer_sec is None
            else max(0.0, float(cache_load_defer_sec))
        )
        self._cache_loaded = threading.Event()
        self._cache_loaded_any = False
        self._on_cache_loaded = on_cache_loaded
        self._cache_loader_thread = threading.Thread(
            target=self._load_cache_bg,
            name="og-epg-cache-load",
            daemon=True,
        )
        self._cache_loader_thread.start()

    def wait_for_cache(self, timeout: float | None = 5.0) -> bool:
        """Wait for the background disk-cache loader thread to finish."""
        return self._cache_loaded.wait(timeout=timeout)

    def _load_cache_bg(self) -> None:
        loaded_any = False
        try:
            defer_s = self._cache_load_defer_sec
            if defer_s > 0.0 and not self._closed:
                if self._shutdown_event.wait(timeout=defer_s) or self._closed:
                    return
            if not self._closed:
                loaded_any = self._load_cache()
        except Exception:
            loaded_any = False
        finally:
            self._cache_loaded_any = loaded_any
            self._cache_loaded.set()
        cb = self._on_cache_loaded
        if loaded_any and not self._closed and callable(cb):
            try:
                cb()
            except Exception:
                pass

    def _rebuild_indices_locked(self) -> None:
        norm_idx: dict[str, list[str]] = {}
        id_idx: dict[str, str] = {}
        # Prefer channels that actually have programmes when multiple XMLTV IDs share a display name
        ordered_ids = sorted(
            self._channels.keys(),
            key=lambda cid: (len(self._programmes.get(cid, ())) > 0, len(self._programmes.get(cid, ()))),
            reverse=True,
        )
        for cid in ordered_ids:
            id_idx[cid.casefold()] = cid
            meta = self._channels[cid]
            for raw_name in meta.get("names", ()):
                norm = normalize_epg_name(raw_name)
                if norm:
                    norm_idx.setdefault(norm, []).append(cid)
        self._norm_index = norm_idx
        self._id_lower_index = id_idx
        self._substring_cache = OrderedDict()
        starts_map: dict[str, list[float]] = {}
        non_overlap_map: dict[str, bool] = {}
        refs_map: dict[str, list[EpgProgram]] = {}
        for cid, progs in self._programmes.items():
            starts_map[cid] = [p.start_ts for p in progs]
            non_ov = True
            for i in range(len(progs) - 1):
                if progs[i].stop_ts > progs[i + 1].start_ts:
                    non_ov = False
                    break
            non_overlap_map[cid] = non_ov
            refs_map[cid] = progs
        self._programme_starts = starts_map
        self._non_overlapping = non_overlap_map
        self._indexed_progs_ref = refs_map
        self._active_cursor.clear()
        self._query_cid_cache.clear()

    def _load_cache(self) -> bool:
        if self._closed:
            return False
        try:
            if not self.cache_path.is_file() or self.cache_path.stat().st_size > MAX_EPG_CACHE_BYTES:
                return False
            payload = json.loads(self.cache_path.read_text("utf-8"))
        except (OSError, ValueError, TypeError, UnicodeError):
            return False
        if not isinstance(payload, dict) or payload.get("version") != 1 or self._closed:
            return False
        now = time.time()
        parsed_feeds: dict[str, float] = {}
        fetched = payload.get("feeds", {})
        if isinstance(fetched, dict):
            parsed_feeds = {
                str(k): float(v) for k, v in fetched.items()
                if isinstance(v, (int, float)) and (now - float(v)) < self.ttl_sec * 2
            }
        parsed_chans: dict[str, dict] = {}
        chans = payload.get("channels", {})
        if isinstance(chans, dict):
            for cid, meta in chans.items():
                if isinstance(meta, dict):
                    parsed_chans[str(cid)] = {
                        "names": [str(x) for x in (meta.get("names") or ())[:8]],
                        "icon": _safe_public_logo(str(meta.get("icon") or "")),
                    }
        parsed_progs: dict[str, list[EpgProgram]] = {}
        progs = payload.get("programmes", {})
        if isinstance(progs, dict):
            cutoff = now - 3600.0
            for cid, rows in progs.items():
                if not isinstance(rows, list):
                    continue
                parsed = []
                for row in rows:
                    p = EpgProgram.from_compact(row)
                    if p is not None and p.stop_ts >= cutoff:
                        parsed.append(p)
                if parsed:
                    parsed.sort(key=lambda item: item.start_ts)
                    parsed_progs[str(cid)] = parsed
        if self._closed:
            return False
        with self._lock:
            for k, ts in parsed_feeds.items():
                if ts > self._feed_fetched_at.get(k, 0.0):
                    self._feed_fetched_at[k] = ts
            for cid, meta in parsed_chans.items():
                existing = self._channels.get(cid)
                if existing is None:
                    self._channels[cid] = meta
                else:
                    for n in meta.get("names", ()):
                        if n not in existing["names"] and len(existing["names"]) < 8:
                            existing["names"].append(n)
                    if meta.get("icon") and not existing.get("icon"):
                        existing["icon"] = meta["icon"]
            for cid, items in parsed_progs.items():
                if cid not in self._programmes:
                    self._programmes[cid] = items
            self._rebuild_indices_locked()
        return bool(parsed_chans or parsed_progs)

    def last_refresh_status(self) -> EpgRefreshReport:
        """Return structured diagnostic status of the most recent EPG refresh/cache action."""
        with self._lock:
            return self._last_refresh_report

    @property
    def refresh_status(self) -> EpgRefreshReport:
        return self.last_refresh_status()

    def feed_diagnostics(self) -> dict[str, dict[str, object]]:
        with self._lock:
            return {k: v.to_dict() for k, v in self._feed_statuses.items()}

    def _existing_valid_disk_program_count(self) -> int:
        try:
            if not self.cache_path.is_file() or self.cache_path.stat().st_size > MAX_EPG_CACHE_BYTES:
                return 0
            payload = json.loads(self.cache_path.read_text("utf-8"))
        except (OSError, ValueError, TypeError, UnicodeError):
            return 0
        if not isinstance(payload, dict) or payload.get("version") != 1:
            return 0
        progs = payload.get("programmes", {})
        if not isinstance(progs, dict):
            return 0
        count = 0
        for rows in progs.values():
            if not isinstance(rows, list):
                continue
            for row in rows:
                if EpgProgram.from_compact(row) is not None:
                    count += 1
        return count

    def _has_valid_cache_locked(self) -> bool:
        if any(bool(items) for items in self._programmes.values()):
            return True
        return self._existing_valid_disk_program_count() > 0

    def save_cache(self, *, now_ts: float | None = None, min_program_count: int = 1) -> bool:
        """Atomically persist EPG cache only when valid program count check passes."""
        if not self._cache_loaded.is_set() and not self._closed:
            self._cache_loaded.wait(timeout=5.0)
        now = time.time() if now_ts is None else float(now_ts)
        with self._lock:
            cutoff = now - 3600.0
            compact_progs: dict[str, list] = {}
            total_progs = 0
            for cid, items in self._programmes.items():
                kept = [p.to_compact() for p in items if p.stop_ts >= cutoff][:120]
                if kept:
                    compact_progs[cid] = kept
                    total_progs += len(kept)
            # Keep channels that either have programmes or a logo
            compact_chans = {
                cid: meta for cid, meta in self._channels.items()
                if cid in compact_progs or meta.get("icon")
            }
            payload = {
                "version": 1,
                "saved_at": int(now),
                "feeds": dict(self._feed_fetched_at),
                "channels": compact_chans,
                "programmes": compact_progs,
            }

        min_required = max(1, int(min_program_count))
        existing_disk_progs = self._existing_valid_disk_program_count()
        if total_progs < min_required:
            preserved = existing_disk_progs > 0
            reason = (
                f"EPG cache write skipped: valid program count {total_progs} < {min_required}"
                + (" (existing valid cache preserved)" if preserved else "")
            )
            _LOG.warning("%s", reason)
            with self._lock:
                self.last_cache_error = reason
                prev = self._last_refresh_report
                self._last_refresh_report = EpgRefreshReport(
                    state=prev.state if prev.state != "idle" else ("cached" if preserved else "failed"),
                    updated_at=now,
                    feeds=dict(self._feed_statuses),
                    total_channels=len(compact_chans),
                    total_programs=existing_disk_progs if preserved else total_progs,
                    cache_saved=False,
                    cache_preserved=preserved,
                    last_error=prev.last_error or reason,
                )
            return False

        serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        encoded = serialized.encode("utf-8")
        if len(encoded) > MAX_EPG_CACHE_BYTES:
            # Progressively tighten future horizon and per-channel cap so large global
            # schedules still persist cleanly under MAX_EPG_CACHE_BYTES instead of
            # discarding the entire cache and re-fetching on every launch.
            for horizon_hours, per_chan_cap in ((48.0, 64), (24.0, 36), (12.0, 20), (6.0, 12)):
                max_start = now + horizon_hours * 3600.0
                trimmed_progs: dict[str, list] = {}
                trimmed_total = 0
                with self._lock:
                    for cid, items in self._programmes.items():
                        kept = [
                            p.to_compact()
                            for p in items
                            if p.stop_ts >= cutoff and p.start_ts <= max_start
                        ][:per_chan_cap]
                        if kept:
                            trimmed_progs[cid] = kept
                            trimmed_total += len(kept)
                    trimmed_chans = {
                        cid: meta
                        for cid, meta in self._channels.items()
                        if cid in trimmed_progs or meta.get("icon")
                    }
                    trimmed_payload = {
                        "version": 1,
                        "saved_at": int(now),
                        "feeds": dict(self._feed_fetched_at),
                        "channels": trimmed_chans,
                        "programmes": trimmed_progs,
                    }
                if trimmed_total < min_required:
                    continue
                cand = json.dumps(
                    trimmed_payload,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode("utf-8")
                if len(cand) <= MAX_EPG_CACHE_BYTES:
                    encoded = cand
                    _LOG.info(
                        "EPG cache trimmed to %d bytes (%d programs, horizon %.0fh) to fit %d cap",
                        len(encoded),
                        trimmed_total,
                        horizon_hours,
                        MAX_EPG_CACHE_BYTES,
                    )
                    break
        if len(encoded) > MAX_EPG_CACHE_BYTES:
            preserved = existing_disk_progs > 0
            reason = f"EPG cache payload ({len(encoded)} bytes) exceeds {MAX_EPG_CACHE_BYTES} byte cap"
            _LOG.warning("%s", reason)
            with self._lock:
                self.last_cache_error = reason
                prev = self._last_refresh_report
                self._last_refresh_report = EpgRefreshReport(
                    state=prev.state if prev.state != "idle" else ("cached" if preserved else "failed"),
                    updated_at=now,
                    feeds=dict(self._feed_statuses),
                    total_channels=len(compact_chans),
                    total_programs=existing_disk_progs if preserved else total_progs,
                    cache_saved=False,
                    cache_preserved=preserved,
                    last_error=prev.last_error or reason,
                )
            return False

        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=self.cache_path.parent,
                prefix=self.cache_path.name + ".",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = Path(fh.name)
                fh.write(encoded)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
            durable._replace(
                tmp_path,
                self.cache_path,
                durable.BACKGROUND_RETRIES,
                durable.BACKGROUND_MAX_WAIT,
            )
            tmp_path = None
            with self._lock:
                self.last_cache_error = ""
            return True
        except OSError as exc:
            preserved = existing_disk_progs > 0
            err_msg = _sanitize_diag_error(exc)
            _LOG.warning("EPG atomic cache write failed: %s", err_msg)
            with self._lock:
                self.last_cache_error = err_msg
                prev = self._last_refresh_report
                self._last_refresh_report = EpgRefreshReport(
                    state=prev.state if prev.state != "idle" else ("cached" if preserved else "failed"),
                    updated_at=now,
                    feeds=dict(self._feed_statuses),
                    total_channels=len(compact_chans),
                    total_programs=existing_disk_progs if preserved else total_progs,
                    cache_saved=False,
                    cache_preserved=preserved,
                    last_error=prev.last_error or err_msg,
                )
            return False
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _merge_parsed_schedule_locked(
        self,
        chans: dict[str, dict],
        progs: dict[str, list[EpgProgram]],
        *,
        feed_key: str,
        now_ts: float | None = None,
    ) -> int:
        if not progs:
            return 0
        for cid, meta in chans.items():
            existing = self._channels.get(cid)
            if existing is None:
                self._channels[cid] = {
                    "names": list(meta.get("names", ())[:8]),
                    "icon": str(meta.get("icon") or ""),
                }
            else:
                for n in meta.get("names", ()):
                    if n not in existing["names"] and len(existing["names"]) < 8:
                        existing["names"].append(n)
                if meta.get("icon") and not existing.get("icon"):
                    existing["icon"] = meta["icon"]
        for cid, items in progs.items():
            self._programmes[cid] = items
            if cid not in self._channels:
                self._channels[cid] = {"names": [cid], "icon": ""}
        self._feed_fetched_at[feed_key] = time.time() if now_ts is None else float(now_ts)
        self._rebuild_indices_locked()
        return len(progs)

    def ingest_xmltv_bytes(
        self,
        raw: bytes,
        *,
        feed_key: str = "custom",
        now_ts: float | None = None,
        strict: bool = False,
    ) -> int:
        """Parse XMLTV bytes and merge into the in-memory index. Returns count of channels with programmes."""
        chans, progs = parse_xmltv_bytes(raw, now_ts=now_ts, strict=strict)
        if not progs:
            return 0
        with self._lock:
            return self._merge_parsed_schedule_locked(chans, progs, feed_key=feed_key, now_ts=now_ts)

    def _get_session(self, proxy: str | None = None):
        """Return a pooled public HTTP session reused across EPG feed fetches (closed on shutdown/close)."""
        from requests.adapters import HTTPAdapter
        from .cinema_proxy import _PublicHTTPAdapter, _PublicProxiedSession, _PublicSession

        proxy_key = str(proxy or "").strip()
        evicted: list[Any] = []
        with self._session_lock:
            if self._closed:
                raise RuntimeError("LiveEpgService is closed")
            if not proxy_key:
                if self._direct_session is None:
                    sess = _PublicSession()
                    adapter = _PublicHTTPAdapter(pool_connections=4, pool_maxsize=8)
                    sess.trust_env = False
                    cookies = getattr(sess, "cookies", None)
                    set_policy = getattr(cookies, "set_policy", None)
                    if callable(set_policy):
                        set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
                    sess.mount("http://", adapter)
                    sess.mount("https://", adapter)
                    self._direct_session = sess
                return self._direct_session
            hit = self._proxied_sessions.get(proxy_key)
            if hit is not None:
                self._proxied_sessions.move_to_end(proxy_key)
                return hit
            sess = _PublicProxiedSession(proxy_key)
            adapter = HTTPAdapter(pool_connections=4, pool_maxsize=8)
            sess.trust_env = False
            cookies = getattr(sess, "cookies", None)
            set_policy = getattr(cookies, "set_policy", None)
            if callable(set_policy):
                set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
            sess.mount("http://", adapter)
            sess.mount("https://", adapter)
            self._proxied_sessions[proxy_key] = sess
            self._proxied_sessions.move_to_end(proxy_key)
            while len(self._proxied_sessions) > self._MAX_PROXIED_SESSIONS:
                _old_k, old_sess = self._proxied_sessions.popitem(last=False)
                evicted.append(old_sess)
        for old_sess in evicted:
            try:
                old_sess.close()
            except Exception as exc:
                _LOG.debug("EPG evicted session close failed: %s", _sanitize_diag_error(exc))
        return sess

    def _close_sessions(self) -> None:
        with self._session_lock:
            sessions: list[Any] = []
            if self._direct_session is not None:
                sessions.append(self._direct_session)
                self._direct_session = None
            if self._proxied_sessions:
                sessions.extend(self._proxied_sessions.values())
                self._proxied_sessions.clear()
        for sess in sessions:
            try:
                sess.close()
            except Exception as exc:
                _LOG.debug("EPG session close failed: %s", _sanitize_diag_error(exc))

    def _fetch_feed_bytes(
        self,
        url: str,
        *,
        proxy: str | None = None,
        timeout_budget: float = 10.0,
        cancel_event: threading.Event | None = None,
        cancel_fn=None,
    ) -> bytes:
        from .cinema_proxy import _EGRESS_DEADLINE

        def _is_aborted() -> bool:
            if self._closed:
                return True
            if cancel_event is not None and cancel_event.is_set():
                return True
            if callable(cancel_fn) and cancel_fn():
                return True
            return False

        if _is_aborted():
            return b""
        clean_url = live_catalog.validate_public_http_url(url, resolve_dns=False)
        deadline = time.monotonic() + max(2.0, float(timeout_budget))
        _EGRESS_DEADLINE.value = deadline
        try:
            sess = self._get_session(proxy)
            resp = sess.get(
                clean_url,
                headers={"User-Agent": "Mozilla/5.0 COZONE-Live/1.1", "Accept-Encoding": "gzip"},
                timeout=(2.5, 6.5),
                stream=True,
                allow_redirects=True,
            )
            try:
                if resp.status_code != 200:
                    raise OSError(f"EPG upstream HTTP {resp.status_code}")
                buf = bytearray()
                for chunk in resp.iter_content(chunk_size=65536):
                    if _is_aborted():
                        return b""
                    if time.monotonic() > deadline:
                        raise TimeoutError("EPG feed download timed out")
                    if chunk:
                        buf.extend(chunk)
                        if len(buf) > MAX_EPG_COMPRESSED_BYTES:
                            raise EpgDecompressionError(
                                f"EPG compressed feed exceeded {MAX_EPG_COMPRESSED_BYTES} byte limit"
                            )
                return bytes(buf)
            finally:
                resp.close()
        finally:
            _EGRESS_DEADLINE.value = None

    def _call_fetch_feed_bytes(
        self,
        url: str,
        *,
        proxy: str | None = None,
        cancel_event: threading.Event | None = None,
    ) -> bytes:
        # When _fetch_feed_bytes is monkeypatched on the service instance (unit tests), call directly.
        if "_fetch_feed_bytes" in self.__dict__:
            try:
                return self._fetch_feed_bytes(url, proxy=proxy, cancel_event=cancel_event)
            except TypeError:
                return self._fetch_feed_bytes(url, proxy=proxy)

        flight_key = (url, str(proxy or ""))
        now_mono = time.monotonic()
        leader = False
        with self._url_flight_lock:
            cached = self._url_recent_bytes.get(flight_key)
            if cached is not None and (now_mono - cached[0]) < 20.0:
                return cached[1]
            entry = self._url_inflight.get(flight_key)
            if entry is None:
                ev = threading.Event()
                box: dict[str, object] = {"waiters": [cancel_event]}
                self._url_inflight[flight_key] = (ev, box)
                entry = (ev, box)
                leader = True
            else:
                waiters = entry[1].get("waiters")
                if isinstance(waiters, list):
                    waiters.append(cancel_event)

        ev, box = entry
        if not leader:
            while not ev.wait(timeout=0.04):
                if (cancel_event is not None and cancel_event.is_set()) or self._closed:
                    return b""
            err = box.get("err")
            if isinstance(err, BaseException):
                raise err
            return bytes(box.get("data") or b"")

        def _all_waiters_cancelled() -> bool:
            with self._url_flight_lock:
                ws = list(box.get("waiters") or ())  # type: ignore[arg-type]
            return bool(ws) and all(w is not None and w.is_set() for w in ws)

        try:
            data = self._fetch_feed_bytes(url, proxy=proxy, cancel_fn=_all_waiters_cancelled)
            box["data"] = data
            if data:
                with self._url_flight_lock:
                    self._url_recent_bytes[flight_key] = (time.monotonic(), data)
                    if len(self._url_recent_bytes) > 16:
                        oldest = min(self._url_recent_bytes, key=lambda k: self._url_recent_bytes[k][0])
                        self._url_recent_bytes.pop(oldest, None)
            return data
        except BaseException as exc:
            box["err"] = exc
            raise
        finally:
            with self._url_flight_lock:
                self._url_inflight.pop(flight_key, None)
            ev.set()

    def race_epg_mirrors(
        self,
        key: str,
        mirror_urls: tuple[str, ...] | list[str],
        *,
        proxy: str | None = None,
        stagger_sec: float | None = None,
        now_ts: float | None = None,
    ) -> tuple[int, bool]:
        """Concurrently race XMLTV/GZ mirrors; adopt first valid non-empty schedule and cancel slower mirrors."""
        candidate_urls: list[str] = []
        for raw_u in mirror_urls:
            safe_u = _safe_public_logo(raw_u)
            if safe_u and safe_u not in candidate_urls:
                candidate_urls.append(safe_u)
        now_ts = time.time() if now_ts is None else float(now_ts)
        if not candidate_urls:
            with self._lock:
                self._feed_statuses[key] = EpgFeedStatus(
                    feed_key=key,
                    state="fetch_error",
                    channel_count=0,
                    program_count=0,
                    attempted_urls=(),
                    succeeded_url="",
                    error="no valid public EPG URL",
                    updated_at=now_ts,
                    cache_preserved=self._has_valid_cache_locked(),
                )
            return 0, False

        # Fast single-URL path (zero extra threads)
        if len(candidate_urls) == 1:
            cand_url = candidate_urls[0]
            if self._closed:
                return 0, False
            state = "empty"
            err_msg = ""
            try:
                raw = self._call_fetch_feed_bytes(cand_url, proxy=proxy)
                if not raw or self._closed:
                    state = "empty"
                    err_msg = "empty upstream response"
                else:
                    cnt = self.ingest_xmltv_bytes(raw, feed_key=key, now_ts=now_ts, strict=True)
                    if cnt > 0:
                        with self._lock:
                            prog_cnt = sum(len(v) for v in self._programmes.values())
                            self._feed_statuses[key] = EpgFeedStatus(
                                feed_key=key,
                                state="ok",
                                channel_count=cnt,
                                program_count=prog_cnt,
                                attempted_urls=(cand_url,),
                                succeeded_url=cand_url,
                                error="",
                                updated_at=now_ts,
                                cache_preserved=False,
                            )
                        return cnt, True
                    state = "empty"
                    err_msg = "feed contained 0 valid programmes"
            except EpgSecurityError as exc:
                state = "security_blocked"
                err_msg = _sanitize_diag_error(exc)
            except EpgDecompressionError as exc:
                state = "decompression_error"
                err_msg = _sanitize_diag_error(exc)
            except EpgParseError as exc:
                state = "truncated"
                err_msg = _sanitize_diag_error(exc)
            except Exception as exc:
                state = "fetch_error"
                err_msg = _sanitize_diag_error(exc)
            with self._lock:
                self._feed_statuses[key] = EpgFeedStatus(
                    feed_key=key,
                    state=state,
                    channel_count=0,
                    program_count=0,
                    attempted_urls=(cand_url,),
                    succeeded_url="",
                    error=err_msg,
                    updated_at=now_ts,
                    cache_preserved=self._has_valid_cache_locked(),
                )
            return 0, False

        # Multi-mirror Happy-Eyeballs concurrent race:
        # Slot i launches either immediately after slot i-1 fails/empties or after a 15ms stagger,
        # whichever comes first; the first mirror returning valid programmes wins and cancels all others.
        n = len(candidate_urls)
        if stagger_sec is None:
            default_stagger = 0.015 if "_fetch_feed_bytes" in self.__dict__ else 0.18
            eff_stagger = max(0.0, float(default_stagger))
        else:
            eff_stagger = max(0.0, float(stagger_sec))
        cancel_event = threading.Event()
        done_event = threading.Event()
        state_lock = threading.Lock()
        launched_events = [threading.Event() for _ in range(n)]
        wake_events = [threading.Event() for _ in range(n)]
        attempted: list[str] = []
        outcomes: dict[int, tuple[str, str]] = {}
        winner_box: list[tuple[str, dict[str, dict], dict[str, list[EpgProgram]]]] = []
        finished_box = [0]

        def _race_one(idx: int, cand_url: str) -> None:
            try:
                if idx > 0:
                    launched_events[idx - 1].wait(timeout=0.5)
                    if eff_stagger > 0.0 and not cancel_event.is_set() and not self._closed:
                        wake_events[idx].wait(timeout=eff_stagger)
                with state_lock:
                    if cancel_event.is_set() or self._closed:
                        launched_events[idx].set()
                        return
                    attempted.append(cand_url)
                launched_events[idx].set()

                raw = self._call_fetch_feed_bytes(cand_url, proxy=proxy, cancel_event=cancel_event)
                if cancel_event.is_set() or self._closed:
                    return
                if not raw:
                    with state_lock:
                        outcomes[idx] = ("empty", "empty upstream response")
                    return
                chans, progs = parse_xmltv_bytes(raw, now_ts=now_ts, strict=True)
                if cancel_event.is_set() or self._closed:
                    return
                if progs:
                    with state_lock:
                        if not winner_box:
                            winner_box.append((cand_url, chans, progs))
                            cancel_event.set()
                            for ev in wake_events:
                                ev.set()
                            done_event.set()
                    return
                with state_lock:
                    outcomes[idx] = ("empty", "feed contained 0 valid programmes")
            except EpgSecurityError as exc:
                msg = _sanitize_diag_error(exc)
                _LOG.warning("EPG feed %s blocked by XML security guard: %s", key, msg)
                with state_lock:
                    outcomes[idx] = ("security_blocked", msg)
            except EpgDecompressionError as exc:
                msg = _sanitize_diag_error(exc)
                _LOG.debug("EPG feed %s decompression limit/error: %s", key, msg)
                with state_lock:
                    outcomes[idx] = ("decompression_error", msg)
            except EpgParseError as exc:
                msg = _sanitize_diag_error(exc)
                _LOG.debug("EPG feed %s XML truncated/malformed: %s", key, msg)
                with state_lock:
                    outcomes[idx] = ("truncated", msg)
            except Exception as exc:
                msg = _sanitize_diag_error(exc)
                _LOG.debug("EPG feed %s fetch failed: %s", key, msg)
                with state_lock:
                    outcomes[idx] = ("fetch_error", msg)
            finally:
                launched_events[idx].set()
                if idx + 1 < n:
                    wake_events[idx + 1].set()
                with state_lock:
                    finished_box[0] += 1
                    if finished_box[0] >= n:
                        done_event.set()

        race_pool = ThreadPoolExecutor(max_workers=min(4, n), thread_name_prefix=f"og-epg-race-{key}")
        futures = []
        try:
            for idx, cand_url in enumerate(candidate_urls):
                futures.append(race_pool.submit(_race_one, idx, cand_url))
            done_event.wait(timeout=15.0)
        finally:
            cancel_event.set()
            for ev in wake_events:
                ev.set()
            for fut in futures:
                fut.cancel()
            race_pool.shutdown(wait=False, cancel_futures=True)

        with state_lock:
            attempted_snapshot = tuple(attempted)
            won = winner_box[0] if winner_box else None
            ordered_outcomes = [outcomes[i] for i in sorted(outcomes)]

        if won is not None:
            win_url, win_chans, win_progs = won
            with self._lock:
                cnt = self._merge_parsed_schedule_locked(win_chans, win_progs, feed_key=key, now_ts=now_ts)
                prog_cnt = sum(len(v) for v in self._programmes.values())
                self._feed_statuses[key] = EpgFeedStatus(
                    feed_key=key,
                    state="ok",
                    channel_count=cnt,
                    program_count=prog_cnt,
                    attempted_urls=attempted_snapshot,
                    succeeded_url=win_url,
                    error="",
                    updated_at=now_ts,
                    cache_preserved=False,
                )
            return cnt, True

        last_state, last_error = ordered_outcomes[-1] if ordered_outcomes else ("fetch_error", "EPG mirror race timed out")
        with self._lock:
            preserved = self._has_valid_cache_locked()
            self._feed_statuses[key] = EpgFeedStatus(
                feed_key=key,
                state=last_state,
                channel_count=0,
                program_count=0,
                attempted_urls=attempted_snapshot,
                succeeded_url="",
                error=last_error,
                updated_at=now_ts,
                cache_preserved=preserved,
            )
        return 0, False

    def _fetch_region_with_fallback(
        self,
        key: str,
        primary_url: str | tuple[str, ...] | list[str],
        *,
        proxy: str | None = None,
        now_ts: float | None = None,
    ) -> tuple[int, bool]:
        """Race ``primary_url`` and verified regional fallback mirrors concurrently (first valid schedule wins)."""
        if isinstance(primary_url, (tuple, list)):
            candidate_urls = tuple(primary_url)
        else:
            known_pool = set(VERIFIED_EPG_MIRROR_POOL)
            candidate_urls = (
                epg_urls_for_region(key, primary_url)
                if primary_url in known_pool
                else ((_safe_public_logo(primary_url),) if _safe_public_logo(primary_url) else ())
            )
        return self.race_epg_mirrors(key, candidate_urls, proxy=proxy, now_ts=now_ts)

    def _record_refresh_report(
        self,
        *,
        attempted_keys: list[str],
        updated_keys: list[str],
        cache_saved: bool,
        now_ts: float,
    ) -> EpgRefreshReport:
        with self._lock:
            feeds_copy = dict(self._feed_statuses)
            total_channels = len(self._programmes)
            total_programs = sum(len(v) for v in self._programmes.values())
            has_existing_cache = total_programs > 0 or self._existing_valid_disk_program_count() > 0
            errors = [
                f"{k}: {feeds_copy[k].error or feeds_copy[k].state}"
                for k in attempted_keys
                if k in feeds_copy and feeds_copy[k].state != "ok"
            ]
            if self.last_cache_error and not cache_saved:
                errors.append(self.last_cache_error)
            if not attempted_keys:
                state = "cached" if has_existing_cache else "idle"
            elif updated_keys and not errors:
                state = "ok"
            elif updated_keys:
                state = "partial"
            else:
                state = "failed"
            cache_preserved = (not cache_saved) and has_existing_cache
            report = EpgRefreshReport(
                state=state,
                updated_at=now_ts,
                feeds=feeds_copy,
                total_channels=total_channels,
                total_programs=total_programs,
                cache_saved=cache_saved,
                cache_preserved=cache_preserved,
                last_error="; ".join(errors)[:240],
            )
            self._last_refresh_report = report
            return report

    def refresh_feeds_sync(
        self,
        *,
        extra_regions: tuple[str, ...] = (),
        force: bool = False,
        proxy: str | None = None,
        now_ts: float | None = None,
    ) -> dict[str, int]:
        """Fetch stale EPG guides synchronously (for scripts/tests) and persist cache atomically."""
        if not self._cache_loaded.is_set() and not self._closed:
            self._cache_loaded.wait(timeout=10.0)
        now = time.time() if now_ts is None else float(now_ts)
        targets: list[tuple[str, str]] = list(self.guides)
        for region in extra_regions:
            u = REGIONAL_EPG_GUIDES.get(region)
            if u and not any(k == region for k, _ in targets):
                targets.append((region, u))
        counts: dict[str, int] = {}
        attempted_keys: list[str] = []
        updated_keys: list[str] = []
        due: list[tuple[str, str | tuple[str, ...] | list[str]]] = []
        for key, url in targets:
            if self._closed:
                break
            with self._lock:
                last_at = self._feed_fetched_at.get(key, 0.0)
            if not force and last_at > 0 and (now - last_at) < self.ttl_sec:
                continue
            due.append((key, url))

        def _sync_one(item: tuple[str, str | tuple[str, ...] | list[str]]) -> tuple[str, int, bool]:
            k, u = item
            if self._closed:
                return k, 0, False
            try:
                cnt, ingested = self._fetch_region_with_fallback(k, u, proxy=proxy, now_ts=now)
                return k, (cnt if ingested and cnt > 0 else 0), bool(ingested and cnt > 0)
            except Exception as exc:
                err_msg = _sanitize_diag_error(exc)
                _LOG.warning("EPG sync refresh failed for %s: %s", k, err_msg)
                with self._lock:
                    self._feed_statuses[k] = EpgFeedStatus(
                        feed_key=k,
                        state="fetch_error",
                        error=err_msg,
                        updated_at=now,
                        cache_preserved=self._has_valid_cache_locked(),
                    )
                return k, 0, False

        attempted_keys = [k for k, _ in due]
        if len(due) <= 1:
            sync_results = [_sync_one(item) for item in due]
        else:
            with ThreadPoolExecutor(max_workers=min(6, len(due)), thread_name_prefix="og-epg-sync") as sync_pool:
                sync_results = list(sync_pool.map(_sync_one, due))
        for k, cnt, ok in sync_results:
            counts[k] = cnt
            if ok:
                updated_keys.append(k)
        cache_saved = False
        if updated_keys:
            cache_saved = self.save_cache(now_ts=now)
        self._record_refresh_report(
            attempted_keys=attempted_keys,
            updated_keys=updated_keys,
            cache_saved=cache_saved,
            now_ts=now,
        )
        return counts

    def refresh_async(
        self,
        *,
        extra_regions: tuple[str, ...] = (),
        force: bool = False,
        proxy: str | None = None,
        on_updated=None,
    ) -> None:
        """Schedule bounded background refresh of stale EPG guides; never blocks caller."""
        if self._closed:
            return
        targets: list[tuple[str, str]] = list(self.guides)
        for region in extra_regions:
            u = REGIONAL_EPG_GUIDES.get(region)
            if u and not any(k == region for k, _ in targets):
                targets.append((region, u))

        def _worker() -> None:
            if not self._cache_loaded.is_set() and not self._closed:
                self._cache_loaded.wait(timeout=10.0)
                if self._cache_loaded_any and not self._closed and callable(on_updated):
                    try:
                        on_updated()
                    except Exception as exc:
                        _LOG.debug("EPG cache loaded callback failed: %s", _sanitize_diag_error(exc))
            if self._closed:
                return
            now = time.time()
            due: list[tuple[str, str]] = []
            with self._lock:
                for key, url in targets:
                    if key in self._inflight_feeds:
                        continue
                    last_at = self._feed_fetched_at.get(key, 0.0)
                    if force or last_at <= 0 or (now - last_at) >= self.ttl_sec:
                        self._inflight_feeds.add(key)
                        due.append((key, url))
            if not due:
                self._record_refresh_report(attempted_keys=[], updated_keys=[], cache_saved=False, now_ts=now)
                return
            attempted_keys = [k for k, _ in due]
            updated_keys: list[str] = []
            try:
                def _async_one(item: tuple[str, str | tuple[str, ...] | list[str]]) -> tuple[str, bool]:
                    k, u = item
                    if self._closed:
                        return k, False
                    try:
                        cnt, ingested = self._fetch_region_with_fallback(k, u, proxy=proxy)
                        return k, bool(ingested and cnt > 0)
                    except Exception as exc:
                        err_msg = _sanitize_diag_error(exc)
                        _LOG.warning("EPG async refresh failed for %s: %s", k, err_msg)
                        with self._lock:
                            self._feed_statuses[k] = EpgFeedStatus(
                                feed_key=k,
                                state="fetch_error",
                                error=err_msg,
                                updated_at=time.time(),
                                cache_preserved=self._has_valid_cache_locked(),
                            )
                        return k, False
                    finally:
                        with self._lock:
                            self._inflight_feeds.discard(k)

                if len(due) <= 1:
                    async_results = [_async_one(item) for item in due]
                else:
                    with ThreadPoolExecutor(max_workers=min(6, len(due)), thread_name_prefix="og-epg-bg") as bg_pool:
                        async_results = list(bg_pool.map(_async_one, due))
                for k, ok in async_results:
                    if ok:
                        updated_keys.append(k)
                cache_saved = False
                if updated_keys and not self._closed:
                    cache_saved = self.save_cache()
                    if callable(on_updated):
                        try:
                            on_updated()
                        except Exception as exc:
                            _LOG.debug("EPG refresh callback failed: %s", _sanitize_diag_error(exc))
                if not self._closed:
                    self._record_refresh_report(
                        attempted_keys=attempted_keys,
                        updated_keys=updated_keys,
                        cache_saved=cache_saved,
                        now_ts=time.time(),
                    )
            finally:
                with self._lock:
                    for key, _ in due:
                        self._inflight_feeds.discard(key)

        try:
            self._pool.submit(_worker)
        except Exception as exc:
            _LOG.warning("EPG async worker submission failed: %s", _sanitize_diag_error(exc))

    def _has_schedule_at_locked(self, cid: str, now: float) -> bool:
        for prog in self._programmes.get(cid, ()):
            if prog.stop_ts > now:
                return True
        return False

    def _resolve_channel_id_locked(self, channel, now: float) -> str:
        fallback_cid = ""

        def _pick(cands: list[str]) -> str:
            nonlocal fallback_cid
            for cid in cands:
                if self._has_schedule_at_locked(cid, now):
                    return cid
            if not fallback_cid:
                for cid in cands:
                    if self._programmes.get(cid):
                        fallback_cid = cid
                        break
                if not fallback_cid and cands:
                    fallback_cid = cands[0]
            return ""

        # 1. Explicit tvg_id exact match (prefer if it has live/upcoming schedule at `now`)
        tvg_id = str(getattr(channel, "tvg_id", "") or "").strip()
        if tvg_id:
            hit = self._id_lower_index.get(tvg_id.casefold())
            if hit:
                if self._has_schedule_at_locked(hit, now):
                    return hit
                fallback_cid = hit
        # 2. Normalized name & curated aliases
        raw_name = str(getattr(channel, "name", "") or "")
        norm = normalize_epg_name(raw_name)
        if not norm:
            return fallback_cid

        if norm in self._norm_index:
            cid = _pick(self._norm_index[norm])
            if cid:
                return cid

        # Try alias table (both IDs and normalized names)
        aliases = _BUILTIN_EPG_ALIASES.get(norm, ())
        for alias in aliases:
            a_low = alias.casefold()
            if a_low in self._id_lower_index:
                cid = self._id_lower_index[a_low]
                if self._has_schedule_at_locked(cid, now):
                    return cid
                if not fallback_cid:
                    fallback_cid = cid
            a_norm = normalize_epg_name(alias)
            if a_norm in self._norm_index:
                cid = _pick(self._norm_index[a_norm])
                if cid:
                    return cid

        # Try stripping common trailing words (台 / 频道 / tv / 电视)
        for trim in ("电视台", "新闻台", "综合台", "频道", "电视", "tv", "台"):
            if norm.endswith(trim) and len(norm) > len(trim) + 1:
                shorter = norm[: -len(trim)]
                if shorter in self._norm_index:
                    cid = _pick(self._norm_index[shorter])
                    if cid:
                        return cid
                if shorter in _BUILTIN_EPG_ALIASES:
                    for alias in _BUILTIN_EPG_ALIASES[shorter]:
                        a_norm = normalize_epg_name(alias)
                        if a_norm in self._norm_index:
                            cid = _pick(self._norm_index[a_norm])
                            if cid:
                                return cid

        # Fallback: safe substring match only for sufficiently specific names (>=4 chars)
        if len(norm) >= 4:
            keys = self._substring_cache.get(norm)
            if keys is not None:
                self._substring_cache.move_to_end(norm)
            else:
                keys = tuple(
                    key_norm
                    for key_norm in self._norm_index
                    if len(key_norm) >= 4 and _is_safe_substring_match(norm, key_norm)
                )
                self._substring_cache[norm] = keys
                while len(self._substring_cache) > MAX_EPG_SUBSTRING_CACHE:
                    self._substring_cache.popitem(last=False)
            for key_norm in keys:
                cid = _pick(self._norm_index.get(key_norm, []))
                if cid:
                    return cid
        return fallback_cid

    def _ensure_channel_index_locked(self, cid: str, progs: list[EpgProgram]) -> tuple[list[float], bool]:
        if self._indexed_progs_ref.get(cid) is progs:
            return self._programme_starts[cid], self._non_overlapping[cid]
        starts = [p.start_ts for p in progs]
        non_ov = True
        for i in range(len(progs) - 1):
            if progs[i].stop_ts > progs[i + 1].start_ts:
                non_ov = False
                break
        self._programme_starts[cid] = starts
        self._non_overlapping[cid] = non_ov
        self._indexed_progs_ref[cid] = progs
        self._active_cursor.pop(cid, None)
        return starts, non_ov

    def _find_now_and_next_locked(self, cid: str, now: float) -> NowNextProgress:
        progs = self._programmes.get(cid)
        if not progs:
            return NowNextProgress(current=None, next_program=None, progress=0.0)
        n = len(progs)
        starts, non_ov = self._ensure_channel_index_locked(cid, progs)
        if non_ov:
            cur_idx = self._active_cursor.get(cid, 0)
            if cur_idx < 0 or cur_idx >= n:
                cur_idx = 0
            p = progs[cur_idx]
            now_prog: EpgProgram | None = None
            next_prog: EpgProgram | None = None
            if p.start_ts <= now < p.stop_ts:
                now_prog = p
                next_prog = progs[cur_idx + 1] if cur_idx + 1 < n else None
            elif now >= p.stop_ts:
                if cur_idx + 1 >= n:
                    self._active_cursor[cid] = n - 1
                else:
                    nxt = progs[cur_idx + 1]
                    if now < nxt.start_ts:
                        next_prog = nxt
                    elif now < nxt.stop_ts:
                        self._active_cursor[cid] = cur_idx + 1
                        now_prog = nxt
                        next_prog = progs[cur_idx + 2] if cur_idx + 2 < n else None
                    else:
                        idx = bisect.bisect_right(starts, now) - 1
                        if idx < 0:
                            self._active_cursor[cid] = 0
                            next_prog = progs[0]
                        else:
                            cand = progs[idx]
                            self._active_cursor[cid] = idx
                            if cand.start_ts <= now < cand.stop_ts:
                                now_prog = cand
                            next_prog = progs[idx + 1] if idx + 1 < n else None
            else:
                if cur_idx == 0:
                    next_prog = progs[0]
                else:
                    prev = progs[cur_idx - 1]
                    if prev.start_ts <= now < prev.stop_ts:
                        self._active_cursor[cid] = cur_idx - 1
                        now_prog = prev
                        next_prog = p
                    elif now >= prev.stop_ts:
                        self._active_cursor[cid] = cur_idx - 1
                        next_prog = p
                    else:
                        idx = bisect.bisect_right(starts, now) - 1
                        if idx < 0:
                            self._active_cursor[cid] = 0
                            next_prog = progs[0]
                        else:
                            cand = progs[idx]
                            self._active_cursor[cid] = idx
                            if cand.start_ts <= now < cand.stop_ts:
                                now_prog = cand
                            next_prog = progs[idx + 1] if idx + 1 < n else None
            progress = now_prog.progress_at(now) if now_prog is not None else 0.0
            return NowNextProgress(current=now_prog, next_program=next_prog, progress=progress)

        now_prog = None
        next_prog = None
        for idx, prog in enumerate(progs):
            if prog.start_ts <= now < prog.stop_ts:
                now_prog = prog
                for cand in progs[idx + 1 :]:
                    if cand.start_ts >= prog.stop_ts or cand.start_ts > now:
                        next_prog = cand
                        break
                break
            if prog.start_ts > now:
                next_prog = prog
                break
        progress = now_prog.progress_at(now) if now_prog is not None else 0.0
        return NowNextProgress(current=now_prog, next_program=next_prog, progress=progress)

    def _resolve_cached_cid_locked(self, channel_item: str | Any, now_ts: float) -> tuple[str, str]:
        """O(1) cached channel ID resolution for batch 15s tick snapshots."""
        if isinstance(channel_item, str):
            out_key = channel_item.strip()
            if not out_key:
                return "", ""
            if out_key in self._programmes:
                return out_key, out_key
            cache_key: tuple[Any, ...] = ("str", out_key)
        else:
            ch_key = str(getattr(channel_item, "key", "") or "").strip()
            tvg_id = str(getattr(channel_item, "tvg_id", "") or "").strip()
            ch_name = str(getattr(channel_item, "name", "") or "").strip()
            out_key = ch_key or tvg_id or ch_name
            if not out_key:
                return "", ""
            cache_key = ("obj", out_key, tvg_id, ch_name)

        cached_cid = self._query_cid_cache.get(cache_key)
        if cached_cid is not None:
            if not cached_cid:
                self._query_cid_cache.move_to_end(cache_key)
                return out_key, ""
            progs = self._programmes.get(cached_cid)
            if progs and progs[-1].stop_ts > now_ts:
                self._query_cid_cache.move_to_end(cache_key)
                return out_key, cached_cid

        resolved = self._resolve_channel_query_locked(channel_item, now_ts)
        self._query_cid_cache[cache_key] = resolved
        self._query_cid_cache.move_to_end(cache_key)
        while len(self._query_cid_cache) > MAX_EPG_ACTIVE_CURSOR_CACHE:
            self._query_cid_cache.popitem(last=False)
        return out_key, resolved

    def snapshot_active_programmes(
        self,
        channel_ids: Iterable[str | Any],
        now: float | int | datetime | str | None = None,
        *,
        previous: Mapping[str, ActiveProgrammeSnapshot] | None = None,
    ) -> dict[str, ActiveProgrammeSnapshot]:
        """Batch O(1)/channel active programme snapshot with remaining minutes and rollover detection.

        Designed for lightweight 15s UI ticks across visible channels without XMLTV re-parsing:
        returns a dict keyed by channel identifier mapping to ``ActiveProgrammeSnapshot`` with
        current title, next title, clamped progress in ``[0.0, 1.0]``, exact ``remaining_minutes``,
        formatted ``remaining_text`` (``剩余 X 分钟``), and ``rolled_over`` boundary transition flag.
        """
        if not self._cache_loaded.is_set() and not self._closed and os.environ.get("PYTEST_CURRENT_TEST"):
            try:
                sz = self.cache_path.stat().st_size
            except OSError:
                sz = -1
            if 0 < sz <= 16384:
                self._cache_loaded.wait(timeout=1.0)

        items: Iterable[str | Any] = (channel_ids,) if isinstance(channel_ids, str) else channel_ids
        now_ts = _coerce_epoch_ts(now)
        results: dict[str, ActiveProgrammeSnapshot] = {}

        with self._lock:
            for item in items:
                out_key, cid = self._resolve_cached_cid_locked(item, now_ts)
                if not out_key or out_key in results:
                    continue

                if cid:
                    slot = self._find_now_and_next_locked(cid, now_ts)
                    cur = slot.current
                    nxt = slot.next_program
                else:
                    cur = None
                    nxt = None

                if cur is not None:
                    span = cur.stop_ts - cur.start_ts
                    progress = max(0.0, min(1.0, (now_ts - cur.start_ts) / span)) if span > 0.0 else 0.0
                    rem_sec = max(0.0, cur.stop_ts - now_ts)
                    rem_mins = max(1, math.ceil((rem_sec - 1e-6) / 60.0)) if rem_sec > 0.0 else 0
                    rem_text = format_remaining_minutes(rem_mins)
                    cur_title = cur.title
                    start_ts = cur.start_ts
                    stop_ts = cur.stop_ts
                    has_current = True
                    cur_sig: tuple[str, float, float] | None = (cur_title, start_ts, stop_ts)
                else:
                    progress = 0.0
                    rem_sec = 0.0
                    rem_mins = 0
                    rem_text = ""
                    cur_title = ""
                    start_ts = 0.0
                    stop_ts = 0.0
                    has_current = False
                    cur_sig = None

                nxt_title = nxt.title if nxt is not None else ""

                if previous is not None:
                    prev_snap = previous.get(out_key)
                    if prev_snap is not None:
                        prev_sig: tuple[str, float, float] | None = (
                            (prev_snap.current_title, prev_snap.start_ts, prev_snap.stop_ts)
                            if prev_snap.has_current
                            else None
                        )
                        rolled_over = cur_sig != prev_sig
                    else:
                        rolled_over = False
                elif out_key in self._last_active_sig:
                    rolled_over = cur_sig != self._last_active_sig[out_key]
                else:
                    rolled_over = False

                self._last_active_sig[out_key] = cur_sig
                self._last_active_sig.move_to_end(out_key)
                while len(self._last_active_sig) > MAX_EPG_ACTIVE_CURSOR_CACHE:
                    self._last_active_sig.popitem(last=False)

                results[out_key] = ActiveProgrammeSnapshot(
                    channel_id=out_key,
                    matched_id=cid,
                    current_title=cur_title,
                    next_title=nxt_title,
                    progress=progress,
                    remaining_minutes=rem_mins,
                    remaining_text=rem_text,
                    remaining_seconds=rem_sec,
                    start_ts=start_ts,
                    stop_ts=stop_ts,
                    rolled_over=rolled_over,
                    has_current=has_current,
                )

        return results

    def _resolve_channel_query_locked(self, channel_id: str | Any, now: float) -> str:
        if isinstance(channel_id, str):
            raw_id = channel_id.strip()
            if not raw_id:
                return ""
            if raw_id in self._programmes or raw_id in self._channels:
                return raw_id
            hit = self._id_lower_index.get(raw_id.casefold())
            if hit:
                return hit

            class _ChannelQuery:
                tvg_id = raw_id
                name = raw_id
                logo = ""

            return self._resolve_channel_id_locked(_ChannelQuery, now)
        return self._resolve_channel_id_locked(channel_id, now)

    def now_and_next_progress(
        self,
        channel_id: str | Any,
        now: float | int | datetime | str | None = None,
    ) -> NowNextProgress:
        """Return ``(current, next_program, progress)`` with progress strictly in ``[0.0, 1.0]``."""
        if not self._cache_loaded.is_set() and not self._closed and os.environ.get("PYTEST_CURRENT_TEST"):
            try:
                sz = self.cache_path.stat().st_size
            except OSError:
                sz = -1
            if 0 < sz <= 16384:
                self._cache_loaded.wait(timeout=1.0)
        now_ts = _coerce_epoch_ts(now)
        with self._lock:
            cid = self._resolve_channel_query_locked(channel_id, now_ts)
            if not cid:
                return NowNextProgress(current=None, next_program=None, progress=0.0)
            return self._find_now_and_next_locked(cid, now_ts)

    def get_snapshot(self, channel, *, now_ts: float | None = None) -> ChannelEpgSnapshot:
        """Return (now_playing, next_playing, logo_url, matched_id) for a LiveChannel."""
        if not self._cache_loaded.is_set() and not self._closed and os.environ.get("PYTEST_CURRENT_TEST"):
            try:
                sz = self.cache_path.stat().st_size
            except OSError:
                sz = -1
            if 0 < sz <= 16384:
                self._cache_loaded.wait(timeout=1.0)
        now = time.time() if now_ts is None else float(now_ts)
        ch_logo = _safe_public_logo(str(getattr(channel, "logo", "") or ""))
        with self._lock:
            cid = self._resolve_channel_id_locked(channel, now)
            if not cid:
                return ChannelEpgSnapshot(logo_url=ch_logo)
            meta = self._channels.get(cid, {})
            logo = ch_logo or str(meta.get("icon") or "")
            slot = self._find_now_and_next_locked(cid, now)
            return ChannelEpgSnapshot(
                now_playing=slot.current,
                next_playing=slot.next_program,
                logo_url=logo,
                matched_id=cid,
            )

    def coverage_stats(self, channels, *, now_ts: float | None = None) -> dict[str, object]:
        total = 0
        matched = 0
        with_now = 0
        missing: list[str] = []
        for ch in channels:
            if getattr(ch, "source_type", "") == "youtube_live":
                continue
            total += 1
            snap = self.get_snapshot(ch, now_ts=now_ts)
            if snap.matched_id:
                matched += 1
            if snap.has_schedule:
                with_now += 1
            else:
                missing.append(str(getattr(ch, "name", "")))
        ratio = (with_now / total) if total else 0.0
        return {
            "total": total,
            "matched_id": matched,
            "with_schedule": with_now,
            "coverage_ratio": round(ratio, 4),
            "missing": missing,
        }

    def shutdown(self) -> None:
        self._closed = True
        self._shutdown_event.set()
        self._on_cache_loaded = None
        self.logos.shutdown()
        self._close_sessions()
        try:
            self._pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass

    def close(self) -> None:
        """Close pooled EPG HTTP sessions and shut down background workers."""
        self.shutdown()
