"""Unified Multi-Source Ebook Hub bridging Legado full-book sources and public-domain providers.

Combines:
1. Built-in zero-login full-book Legado 3.0 sources from ``cozone/resources/builtin_ebook_sources.json``
   (gracefully returning ``[]`` when absent/empty during Stage 1 and hot-reloading on mtime changes)
   plus user-imported declarative Legado sources in ``settings.app_dir() / "custom_ebook_sources.json"``.
2. COZONE's existing anonymous public-domain & open-access providers (``WikisourceProvider`` zh/en,
   ``StandardEbooksProvider``, ``GutenbergProvider``, ``ArchiveBooksProvider``, ``DoabBooksProvider``,
   ``ArxivBooksProvider``) plus custom OPDS feeds via ``OpdsProvider``.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as futures_wait
import copy
from dataclasses import replace
from difflib import SequenceMatcher
import hashlib
import html
import importlib
import inspect
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import sys
import threading
import time
import unicodedata
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode, urljoin, urlsplit

from . import durable, settings
from .aggregation_http import fetch_document
from .aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from .ebook_ast import (
    BookMetadata,
    CATEGORY_LABELS,
    STANDARD_CATEGORIES,
    normalize_category_key,
)
from .media_transport import MediaCancelled

if TYPE_CHECKING:
    from .ebook_store import EbookStore
    from .ebook_stream_reader import EbookStreamSession
    from .opds_provider import OpdsProvider

_LAZY_EXPORTS: dict[str, tuple[str, str | None]] = {
    "ArchiveBooksProvider": (".book_providers", "ArchiveBooksProvider"),
    "GutenbergProvider": (".book_providers", "GutenbergProvider"),
    "StandardEbooksProvider": (".book_providers", "StandardEbooksProvider"),
    "ArxivBooksProvider": (".open_books_ext", "ArxivBooksProvider"),
    "DoabBooksProvider": (".open_books_ext", "DoabBooksProvider"),
    "OpdsProvider": (".opds_provider", "OpdsProvider"),
    "WikisourceProvider": (".wikisource_provider", "WikisourceProvider"),
}


def _resolve_lazy_export(name: str) -> Any:
    g = globals()
    if name in g and g[name] is not None:
        return g[name]
    mod_name, attr_name = _LAZY_EXPORTS[name]
    mod = importlib.import_module(mod_name, __package__)
    return getattr(mod, attr_name) if attr_name else mod


def __getattr__(name: str) -> Any:
    if name in _LAZY_EXPORTS:
        return _resolve_lazy_export(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_EXPORTS))

_log = logging.getLogger("cozone.ebook_hub")
_DEFAULT_FETCH_DOCUMENT = fetch_document

MAX_CUSTOM_IMPORT_BYTES = 4 * 1024 * 1024
MAX_CUSTOM_SOURCES = 500
HEALTH_TTL_SECONDS = 86400
DEFAULT_SEARCH_MAX_WORKERS = 24
WAVE1_SOURCE_COUNT = 6
WAVE_A_SOURCE_COUNT = 8
WAVE_A_TIMEOUT_S = 2.2
WAVE_B_TIMEOUT_S = 4.5
WAVE_A_LOW_LATENCY_MS = 1200.0
WAVE_A_HEADSTART_S = 0.04
WAVE1_HEADSTART_S = WAVE_A_HEADSTART_S
FAST_SEARCH_BUDGET_S = 2.2
FAST_BROWSE_BUDGET_S = 1.85
FAST_CONNECT_TIMEOUT_S = 1.05
FAST_READ_TIMEOUT_S = 1.75
PARTIAL_EMIT_INTERVAL_S = 0.08
PARTIAL_FIRST_DEADLINE_S = 0.075
PARTIAL_MIN_FIRST_HITS = 4
COOLDOWN_BASE_SECONDS = 180.0
COOLDOWN_HTTP_404_SECONDS = 360.0
DOMAIN_COOLDOWN_SECONDS = 600.0
DOMAIN_COOLDOWN_FAIL_THRESHOLD = 2
COOLDOWN_MAX_SECONDS = 1800.0
DISCOVER_CACHE_FILENAME = "ebook_discover_cache.json"
DISCOVER_CACHE_TTL_SECONDS = 1800
DISCOVER_CACHE_REVALIDATE_AFTER_S = 60.0
DISCOVER_CACHE_MAX_ENTRIES = 32
DISCOVER_CACHE_MAX_ITEMS = 48
LEGADO_DEFAULT_FORMATS: list[str] = ["在线全本", "TXT", "PDF", "EPUB"]

_SAFE_CACHE_CARD_KEYS: tuple[str, ...] = (
    "title",
    "author",
    "authors",
    "category",
    "category_key",
    "intro",
    "cover_url",
    "book_url",
    "source_id",
    "source_name",
    "formats",
    "kind",
    "latest_chapter",
    "weight",
    "source_count",
    "item_id",
    "year",
    "language",
    "isbn",
    "license",
)

_DROP_WORDS: tuple[str, ...] = (
    "判决书",
    "裁定书",
    "决定书",
    "调解书",
    "纠纷",
    "人民法院",
    "人民检察院",
    "公安局",
    "行政复议",
    "著作权",
    "商标",
    "专利",
    "有限公司",
    "股份有限公司",
)

_UNSAFE_SCRIPT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"@js\s*:", re.IGNORECASE),
    re.compile(r"<\s*/?\s*js\s*>", re.IGNORECASE),
    re.compile(r"\bjavascript\s*:", re.IGNORECASE),
    re.compile(r"\bvbscript\s*:", re.IGNORECASE),
    re.compile(r"\b(?:java|Packages)\s*\.[A-Za-z_]", re.ASCII),
    re.compile(r"\b(?:eval|Function)\s*\(", re.ASCII),
)

_UNSAFE_SCRIPT_ANY_RE: re.Pattern[str] = re.compile(
    r"@js\s*:|<\s*/?\s*js\s*>|\b(?:javascript|vbscript)\s*:|\b(?:java|Packages)\s*\.[A-Za-z_]|\b(?:eval|Function)\s*\(",
    re.IGNORECASE | re.ASCII,
)

_BUILTIN_LEGADO_CACHE_MAX = 8
_BUILTIN_LEGADO_CACHE_LOCK = threading.Lock()
_BUILTIN_LEGADO_TEMPLATE_CACHE: OrderedDict[tuple, list[dict]] = OrderedDict()
_FALLBACK_COVER_DEADLINE_S = 8.0

_AUTH_HEADER_KEYS: frozenset[str] = frozenset({
    "cookie",
    "authorization",
    "proxy-authorization",
    "x-api-key",
    "x-auth-token",
})

_SOURCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_BOOK_BRACKETS_RE = re.compile(r"[《》〈〉「」『』【】\[\]()（）\s]+")
_AUTHOR_PREFIX_RE = re.compile(r"^(?:作者|著|编著|译者|撰)\s*[:：]\s*")
_AUTHOR_SUFFIX_RE = re.compile(r"\s*(?:著|编著|撰|编)\s*$")
_AUTHOR_SEP_RE = re.compile(r"\s*[,;，；、/&]+\s*")
_EXPLORE_SPLIT_RE = re.compile(r"(?:\r?\n|&&)+")

# Built-in public-domain & open-access provider specs:
# (source_id, display_name, group_label, supported_categories, default_formats, probe_query, weight)
_PUBLIC_PROVIDER_SPECS: tuple[tuple[str, str, str, tuple[str, ...], tuple[str, ...], str, int], ...] = (
    ("wikisource_zh", "维基文库 · 中文", "公版古籍", ("classic", "literature"), ("EPUB",), "史记", 88),
    ("wikisource_en", "Wikisource · English", "公版名著", ("classic", "literature"), ("EPUB",), "Odyssey", 76),
    ("standard_ebooks", "Standard Ebooks", "公版名著", ("literature", "classic"), ("EPUB", "AZW3"), "Sherlock", 85),
    ("gutenberg", "Project Gutenberg", "公版名著", ("literature", "classic"), ("EPUB", "TXT"), "Austen", 82),
    (
        "archive_books",
        "Internet Archive · 电子书",
        "开放馆藏",
        ("literature", "classic", "academic"),
        ("EPUB", "PDF", "TXT"),
        "history",
        72,
    ),
    ("doab_books", "DOAB 开放学术图书", "学术开放获取", ("academic",), ("PDF", "EPUB"), "computer science", 84),
    ("arxiv_books", "arXiv 开放预印本", "学术开放获取", ("academic",), ("PDF",), "machine learning", 83),
)

# Built-in open-library, academic, classical & public-domain expansion catalog specs (kind="opds", builtin=True):
# (source_id, display_name, group_label, supported_categories, default_formats, probe_query, weight)
_OPEN_CATALOG_PROVIDER_SPECS: tuple[tuple[str, str, str, tuple[str, ...], tuple[str, ...], str, int], ...] = (
    (
        "openlibrary",
        "OpenLibrary · 全球开放图书馆",
        "开放馆藏",
        ("literature", "classic", "academic", "kehuan"),
        ("EPUB", "PDF", "TXT"),
        "dune",
        87,
    ),
    (
        "openstax_books",
        "OpenStax · 大学开放教材",
        "学术开放获取",
        ("academic",),
        ("PDF", "EPUB"),
        "physics",
        89,
    ),
    (
        "ctext_classics",
        "中国哲学书电子化计划 · 诸子百家",
        "公版古籍",
        ("classic", "lishi"),
        ("HTML", "TXT"),
        "论语",
        90,
    ),
    (
        "shuge_classics",
        "书格 · 古籍善本数字馆",
        "公版古籍",
        ("classic", "lishi"),
        ("PDF", "HTML"),
        "史记",
        86,
    ),
    (
        "wikibooks_zh",
        "维基教科书 · 中文开源技术",
        "开源技术图书",
        ("academic",),
        ("PDF", "EPUB"),
        "Python",
        86,
    ),
    (
        "wikibooks_en",
        "Wikibooks · Open Computing",
        "开源技术图书",
        ("academic",),
        ("PDF", "EPUB"),
        "Python",
        84,
    ),
    (
        "gutendex_mirror",
        "Gutendex · 公版图书高速镜像",
        "公版名著",
        ("literature", "classic", "kehuan"),
        ("EPUB", "TXT", "MOBI"),
        "Sherlock",
        83,
    ),
    (
        "aozora_bunko",
        "青空文库 · 日文公版经典",
        "公版名著",
        ("classic", "literature"),
        ("HTML", "TXT"),
        "夏目漱石",
        82,
    ),
)

_ALL_PUBLIC_PROVIDER_SPECS: tuple[tuple[str, str, str, tuple[str, ...], tuple[str, ...], str, int], ...] = (
    *_PUBLIC_PROVIDER_SPECS,
    *_OPEN_CATALOG_PROVIDER_SPECS,
)

_OPEN_CATALOG_PRESET_LATENCY_MS: dict[str, int] = {
    "aozora_bunko": 250,
    "ctext_classics": 340,
    "wikibooks_en": 375,
    "wikibooks_zh": 468,
    "openstax_books": 593,
    "shuge_classics": 843,
    "openlibrary": 858,
    "gutendex_mirror": 960,
}

_CURATED_PUBLIC_QUERIES: dict[str, tuple[tuple[str, str], ...]] = {
    "classic": (
        ("ctext_classics", "论语"),
        ("wikisource_zh", "论语"),
        ("shuge_classics", "史记"),
        ("wikisource_zh", "红楼梦"),
        ("aozora_bunko", "夏目漱石"),
        ("wikisource_en", "Homer"),
        ("gutenberg", "Plato"),
    ),
    "literature": (
        ("wikisource_zh", "鲁迅"),
        ("standard_ebooks", "fiction"),
        ("openlibrary", "classic literature"),
        ("aozora_bunko", "芥川龍之介"),
        ("gutenberg", "Dickens"),
    ),
    "academic": (
        ("openstax_books", "computer"),
        ("wikibooks_zh", "Python"),
        ("wikibooks_en", "Algorithms"),
        ("doab_books", "computer science"),
        ("arxiv_books", "artificial intelligence"),
    ),
    "kehuan": (
        ("openlibrary", "science fiction"),
        ("gutendex_mirror", "Verne"),
        ("standard_ebooks", "science-fiction"),
    ),
    "lishi": (
        ("ctext_classics", "史记"),
        ("shuge_classics", "通鉴"),
        ("openlibrary", "world history"),
    ),
    "all": (
        ("ctext_classics", "道德经"),
        ("wikisource_zh", "史记"),
        ("openstax_books", "physics"),
        ("wikibooks_zh", "Python"),
        ("standard_ebooks", "Sherlock"),
        ("openlibrary", "dune"),
        ("doab_books", "computer science"),
        ("arxiv_books", "deep learning"),
    ),
}

_PROVIDER_ALIAS: dict[str, str] = {
    "wikisource": "wikisource_zh",
    "openlibrary_api": "openlibrary",
    "openstax": "openstax_books",
    "openstax_cms": "openstax_books",
    "ctext": "ctext_classics",
    "ctext_org": "ctext_classics",
    "shuge_org": "shuge_classics",
    "gutendex": "gutendex_mirror",
    "gutendex_api": "gutendex_mirror",
    "aozora": "aozora_bunko",
    "aozora_index": "aozora_bunko",
}


def _mono() -> float:
    fn = getattr(time, "monotonic", None)
    return float(fn()) if callable(fn) else float(time.perf_counter())


def _canonical_domain(url_or_host: str) -> str:
    """Extract canonical lowercase domain (without ``www.`` prefix) for domain-level cooldowns."""
    raw = str(url_or_host or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw if "://" in raw else f"https://{raw}")
        host = (parsed.hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return ""
    if not host:
        return ""
    return host.removeprefix("www.")


def _make_cancel_fn(cancel):
    if cancel is None:
        return None
    if callable(cancel):
        return lambda: bool(cancel())
    is_set = getattr(cancel, "is_set", None)
    if callable(is_set):
        return lambda: bool(is_set())
    return None


def _is_cancelled(cancel_fn) -> bool:
    return bool(cancel_fn is not None and cancel_fn())


def _default_builtin_sources_path() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / "cozone" / "resources" / "builtin_ebook_sources.json"
        if bundled.is_file():
            return bundled
    return Path(__file__).resolve().parents[1] / "resources" / "builtin_ebook_sources.json"


def _file_sig(path: Path) -> tuple[int, int] | None:
    try:
        if not path.is_file() or path.is_symlink():
            return None
        st = path.stat()
        return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


_TC_CHARS: str = (
    "間聖從館開養冊對勁濁銀兩鬥羅絕傳說劍龍風雲國門萬無書錄戰異醫雙戀夢靈體師長東車馬鳥魚頁見貝氣電飛驚殺"
    "瘋後發變歷軍邊銃慶餘詭誅擇將華義總學與為這來時點會讓過實關頭問話當進還經動現裡樣機畫語詞詩賦紀雜誌網"
    "線圖聲響應裏爲髮曆啓啟臺檯颱麵麪綫羣衆眾眞別黃係繫復複衝鐘鍾儘盡迴峯幹滸鵰彫甦蘇彆佈佔兇夠夥緻並雖弒"
    "砲籤屍顱鬚頰頸螢蔭蕩蔥籟籬隕墜墮壇場塵壓壞堅執報塊塗墳壘壟聽職聯聰肅腦臉腳脫脈勝騰臟臘膩膠脹脅膽腫膚"
    "腸腎軀魘禪禍禱禮祿禦視補裝製襲褲襪襯襖襤褸覺覽觀規覓親觸麼個們沒嗎誰該請謝給於億參貳陸隻幾數號級層條"
    "張種類項題兒孫爺媽婦嬌嬰寵愛俠侶偽偵傑偉傷倫側僑僕儀優僅價儲償傾傭備傢盜賊敵帥幫黨團隊衛護獵農漁賈藥"
    "術藝戲劇導樂筆紙硯劉陳楊趙吳鄭馮鄧許韓蕭葉盧蔣閻鄒錢韋藍龐齊喬賴龔顧嚴譚賀貓豬雞鴨鵝鶴鷹鳳鯤鵬鯨龜蟲"
    "蟬蟻蠅蠶蠻蠱獸獅獨獄狹獻猶狀蒼蕪蘊蘭蓮營薩蓋榮熒莊莖節範築簡籠簽籌籃陰陽陣險隱隨際階訂計訊討訓記託訪"
    "設訴診註證評識詐詔詠試詰詳誇認誕誘誠誡誤課調談論諦諧諫諭諮諱諷諸諺諾謀謁謂謎謙講謠謗謹謬譜譯議譽讀讚"
    "讖訣訟銅鐵鋼錫鉛錦錯鍋鍵鍛鎮鎖槍鎗鎧鏡鏽鋒銳鑄鑑鑒鑽針釣鈍鈴銘銷鋪鏈鍬錘釘釵剛創刪劑剝劃則剋辦務勳勞"
    "勢勵勸協區匯匱單賣卻捲廠廳厲厭廁廂廈廚廢廣廟庫廬漢湯溝沖決況凍淨淒涼減準滄滅溫測遊淵湧滿漲漸潔潛潤澆"
    "澤澱濃濕濟濤濫濱濺濾瀉瀋瀕瀟瀾灣灑灘淺淚災烏煉煙煩熱熾燈燒燦燭燼爐爛爾牆牘牽犧瑤瑪瑣環璽瓊瓏寶審寫寬"
    "寧尋專堯屬屢歲豈崗岡島峽嵐嶺嶽嶼巔巖帳帶幀幟幣權極構楓標棟欄樹棲棄業樓樞橋橫檔檢櫻櫃欒鬱鬆歡歐慾歎嘆"
    "歸殘殞殤殲毀毆氫態懷懸懼懺懲懶憶憤憫憒憑憲憂憐慘慣慚慟慮惡惱悶恥悅恆戶撲擴掃揚擾搶擔擬擁攔擰撥掛摯損"
    "撿換搗據採擲揮攜攝擺搖撐撫擊擋擠攤攪攬紅約純納紛紡細紳紹終組結絞絡統絲絳綁綜綠維綱綴綸綺綽綿緊緋緒緝"
    "緞締緣編緩緬緯練縛縣縫縮縱績繃織繕繞繡繩繪繭繳繹繼繽續纏纓纖纜閃閉闖閏閒閘鬧閨聞閩閥閣閱閹闊闌闐闡闢"
    "軒軟軸輕載較輔輛輩輝輟輪輯輸轄轉轍轟轡辭辯遠違連遲週運達遜遞遙適遷選遺遼邁邏鄰鄉郵醜釀醬釋順須頌預頑"
    "頓領頗頻顆額顏願顛顯飄飢飯飲飾飽飼餌餅饒饑饞馭馳馴駁駐駕駒駝駭駱駿騎騙騷驅驕驗驛驟驢驥鬍魯鮮鯉鯊鱷鱗"
    "鳴鴉鴻鵲鸚鷗鷲麥齋齒齡貞負財貢貧貨販貪貫責貯貴買貸費貼貽賄資賓賜賞賠賢賤質賬賭賺購賽贊贈贏贖豐臨麗舉"
    "習亂爭虧亞產畝侖倉傘兌興茲內凱鑿勻叢員嗚啞喚喪嘗嘯嘩園圍圓壯壺壽奪奮獎奧妝娛強彈彎彌彙彥徹徵徑慍斂斃"
    "斷曉暫曠曬朧疇疊療癡癢癥皚皺盤監睜瞞矚矯礦碼磚礎礙確離禿稱穀積穩穫窮窯窺竄竅竇竊競糧罰罷羈翹舊艦艙艱"
    "豔處虛蝕趕趨躍跡踐踴蹤斬嶄暢難霧靜灝稅貿瑩綻祕蹟艷嚐敘晉呂頂晝昇頒鹽"
)
_SC_CHARS: str = (
    "间圣从馆开养册对劲浊银两斗罗绝传说剑龙风云国门万无书录战异医双恋梦灵体师长东车马鸟鱼页见贝气电飞惊杀"
    "疯后发变历军边铳庆余诡诛择将华义总学与为这来时点会让过实关头问话当进还经动现里样机画语词诗赋纪杂志网"
    "线图声响应里为发历启启台台台面面线群众众真别黄系系复复冲钟钟尽尽回峰干浒雕雕苏苏别布占凶够伙致并虽弑"
    "炮签尸颅须颊颈萤荫荡葱籁篱陨坠堕坛场尘压坏坚执报块涂坟垒垄听职联聪肃脑脸脚脱脉胜腾脏腊腻胶胀胁胆肿肤"
    "肠肾躯魇禅祸祷礼禄御视补装制袭裤袜衬袄褴褛觉览观规觅亲触么个们没吗谁该请谢给于亿参贰陆只几数号级层条"
    "张种类项题儿孙爷妈妇娇婴宠爱侠侣伪侦杰伟伤伦侧侨仆仪优仅价储偿倾佣备家盗贼敌帅帮党团队卫护猎农渔贾药"
    "术艺戏剧导乐笔纸砚刘陈杨赵吴郑冯邓许韩萧叶卢蒋阎邹钱韦蓝庞齐乔赖龚顾严谭贺猫猪鸡鸭鹅鹤鹰凤鲲鹏鲸龟虫"
    "蝉蚁蝇蚕蛮蛊兽狮独狱狭献犹状苍芜蕴兰莲营萨盖荣荧庄茎节范筑简笼签筹篮阴阳阵险隐随际阶订计讯讨训记托访"
    "设诉诊注证评识诈诏咏试诘详夸认诞诱诚诫误课调谈论谛谐谏谕咨讳讽诸谚诺谋谒谓谜谦讲谣谤谨谬谱译议誉读赞"
    "谶诀讼铜铁钢锡铅锦错锅键锻镇锁枪枪铠镜锈锋锐铸鉴鉴钻针钓钝铃铭销铺链锹锤钉钗刚创删剂剥划则克办务勋劳"
    "势励劝协区汇匮单卖却卷厂厅厉厌厕厢厦厨废广庙库庐汉汤沟冲决况冻净凄凉减准沧灭温测游渊涌满涨渐洁潜润浇"
    "泽淀浓湿济涛滥滨溅滤泻沈濒潇澜湾洒滩浅泪灾乌炼烟烦热炽灯烧灿烛烬炉烂尔墙牍牵牺瑶玛琐环玺琼珑宝审写宽"
    "宁寻专尧属屡岁岂岗冈岛峡岚岭岳屿巅岩帐带帧帜币权极构枫标栋栏树栖弃业楼枢桥横档检樱柜栾郁松欢欧欲叹叹"
    "归残殒殇歼毁殴氢态怀悬惧忏惩懒忆愤悯愦凭宪忧怜惨惯惭恸虑恶恼闷耻悦恒户扑扩扫扬扰抢担拟拥拦拧拨挂挚损"
    "捡换捣据采掷挥携摄摆摇撑抚击挡挤摊搅揽红约纯纳纷纺细绅绍终组结绞络统丝绛绑综绿维纲缀纶绮绰绵紧绯绪缉"
    "缎缔缘编缓缅纬练缚县缝缩纵绩绷织缮绕绣绳绘茧缴绎继缤续缠缨纤缆闪闭闯闰闲闸闹闺闻闽阀阁阅阉阔阑阗阐辟"
    "轩软轴轻载较辅辆辈辉辍轮辑输辖转辙轰辔辞辩远违连迟周运达逊递遥适迁选遗辽迈逻邻乡邮丑酿酱释顺须颂预顽"
    "顿领颇频颗额颜愿颠显飘饥饭饮饰饱饲饵饼饶饥馋驭驰驯驳驻驾驹驼骇骆骏骑骗骚驱骄验驿骤驴骥胡鲁鲜鲤鲨鳄鳞"
    "鸣鸦鸿鹊鹦鸥鹫麦斋齿龄贞负财贡贫货贩贪贯责贮贵买贷费贴贻贿资宾赐赏赔贤贱质账赌赚购赛赞赠赢赎丰临丽举"
    "习乱争亏亚产亩仑仓伞兑兴兹内凯凿匀丛员呜哑唤丧尝啸哗园围圆壮壶寿夺奋奖奥妆娱强弹弯弥汇彦彻征径愠敛毙"
    "断晓暂旷晒胧畴叠疗痴痒症皑皱盘监睁瞒瞩矫矿码砖础碍确离秃称谷积稳获穷窑窥窜窍窦窃竞粮罚罢羁翘旧舰舱艰"
    "艳处虚蚀赶趋跃迹践踊踪斩崭畅难雾静灏税贸莹绽秘迹艳尝叙晋吕顶昼升颁盐"
)
_TC_TO_SC_TABLE = str.maketrans(_TC_CHARS, _SC_CHARS)


_CH_CN_DIGITS: dict[str, int] = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "壹": 1,
    "二": 2,
    "两": 2,
    "贰": 2,
    "三": 3,
    "参": 3,
    "四": 4,
    "肆": 4,
    "五": 5,
    "伍": 5,
    "六": 6,
    "陆": 6,
    "七": 7,
    "柒": 7,
    "八": 8,
    "捌": 8,
    "九": 9,
    "玖": 9,
}
_CH_CN_UNITS: dict[str, int] = {
    "十": 10,
    "拾": 10,
    "百": 100,
    "佰": 100,
    "千": 1000,
    "仟": 1000,
    "万": 10000,
}
_CH_MARKER_RE = re.compile(
    r"第\s*([零〇一壹二两贰三参四肆五伍六陆七柒八捌九玖十拾百佰千仟万0-9]+)\s*[章节回篇话集]\s*(.*)$"
)
_CH_EN_RE = re.compile(r"\b(?:chapter|ch\.?)\s*0*([0-9]{1,6})\b[\s:：\-—_.]*(.*)$", re.IGNORECASE)
_CH_LEADING_NUM_RE = re.compile(r"^\s*0*([0-9]{1,6})(?:[\s.、:：\-—_）)\]]+)(.*)$")
_CH_VOL_ONLY_RE = re.compile(
    r"^\s*第\s*([零〇一壹二两贰三参四肆五伍六陆七柒八捌九玖十拾百佰千仟万0-9]+)\s*[卷部]\s*(.*)$"
)
_CH_TRAILING_NOISE_RE = re.compile(
    r"[\(（\[【]\s*(?:[0-9]+\s*/\s*[0-9]+|[上中下终末]|求(?:月票|订阅|推荐|收藏|打赏)|"
    r"加更|补更|修|已修|二合一|大章|万字|新书求支持)[^\)）\]】]{0,12}[\)）\]】]\s*$"
)
_CH_TITLE_PUNCT_RE = re.compile(
    r"[\s\u3000·•:：,，.。!！?？;；\-—_~～()（）\[\]【】「」『』《》<>\"'‘’“”/\\|]+"
)


def _parse_chapter_cn_number(raw: str) -> int | None:
    """Parse Arabic or Chinese chapter numerals (positional, formal, and digit-sequence)."""
    token = _fold_tc_to_sc(unicodedata.normalize("NFKC", str(raw or "").strip()))
    if not token:
        return None
    if token.isdigit():
        return int(token)
    if len(token) >= 2 and all(ch in _CH_CN_DIGITS for ch in token):
        return int("".join(str(_CH_CN_DIGITS[ch]) for ch in token))

    total = 0
    section = 0
    current = 0
    last_unit = 0
    saw_zero = False
    for ch in token:
        if ch in _CH_CN_DIGITS:
            digit = _CH_CN_DIGITS[ch]
            if digit == 0:
                saw_zero = True
            current = digit
        elif ch in _CH_CN_UNITS:
            unit = _CH_CN_UNITS[ch]
            if unit == 10000:
                section = (section + current) * unit
                total += section
                section = 0
                current = 0
            else:
                if current == 0:
                    current = 1
                section += current * unit
                current = 0
            last_unit = unit
            saw_zero = False
        else:
            return None

    if current > 0 and last_unit >= 100 and not saw_zero:
        section += current * (last_unit // 10)
        current = 0
    return total + section + current


def _toc_entry_title(entry: Any) -> str:
    if isinstance(entry, str):
        return entry.strip()
    if isinstance(entry, Mapping):
        return str(entry.get("title") or entry.get("chapterName") or entry.get("name") or "").strip()
    return str(getattr(entry, "title", "") or "").strip()


def _extract_chapter_heading_parts(title: str) -> tuple[int | None, str, str]:
    """Return ``(chapter_number_or_None, normalized_core_title, full_normalized_title)``."""
    raw = _fold_tc_to_sc(unicodedata.normalize("NFKC", str(title or "").strip()))
    if not raw:
        return None, "", ""

    def _clean_core(text: str) -> str:
        cur = str(text or "").strip()
        for _ in range(2):
            stripped = _CH_TRAILING_NOISE_RE.sub("", cur).strip()
            if stripped == cur:
                break
            cur = stripped
        return _CH_TITLE_PUNCT_RE.sub("", cur).casefold()

    full_clean = _clean_core(raw)
    m_ch = _CH_MARKER_RE.search(raw)
    if m_ch:
        num = _parse_chapter_cn_number(m_ch.group(1))
        tail = m_ch.group(2).strip()
        # Strip repeated leading number inside tail (e.g. "第12章 12 青山见闻")
        m_dup = _CH_LEADING_NUM_RE.match(tail)
        if m_dup and num is not None and int(m_dup.group(1)) == num and m_dup.group(2).strip():
            tail = m_dup.group(2).strip()
        return num, _clean_core(tail), full_clean

    m_en = _CH_EN_RE.search(raw)
    if m_en:
        return int(m_en.group(1)), _clean_core(m_en.group(2)), full_clean

    m_lead = _CH_LEADING_NUM_RE.match(raw)
    if m_lead:
        num = int(m_lead.group(1))
        tail = m_lead.group(2).strip()
        m_dup = _CH_LEADING_NUM_RE.match(tail)
        if m_dup and int(m_dup.group(1)) == num and m_dup.group(2).strip():
            tail = m_dup.group(2).strip()
        return num, _clean_core(tail), full_clean

    m_vol = _CH_VOL_ONLY_RE.match(raw)
    if m_vol:
        return _parse_chapter_cn_number(m_vol.group(1)), _clean_core(m_vol.group(2)), full_clean

    if raw.isdigit():
        return int(raw), "", full_clean

    return None, full_clean, full_clean


def _fuzzy_core_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ratio = SequenceMatcher(None, a, b).ratio()
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    if len(shorter) >= 2 and shorter in longer:
        contain_score = 0.78 + 0.20 * (len(shorter) / max(1, len(longer)))
        return max(ratio, contain_score)
    return ratio


def match_chapter_index(
    toc: Sequence[Any],
    current_chapter_title: str = "",
    current_chapter_idx: int = 0,
    *,
    target_title: str | None = None,
    fallback_idx: int | None = None,
) -> int:
    """Align current reading position onto an alternate TOC via chapter-number + fuzzy title matching.

    Supports Traditional/Simplified folding, Chinese & Arabic chapter numerals, volume-prefixed
    titles, and proximity tie-breaking around ``current_chapter_idx``.
    """
    total = len(toc or ())
    if total <= 0:
        return 0
    raw_idx = fallback_idx if fallback_idx is not None else current_chapter_idx
    clamped = max(0, min(int(raw_idx or 0), total - 1))
    eff_title = str(target_title if target_title is not None else current_chapter_title or "").strip()
    if not eff_title:
        return clamped

    want_num, want_core, want_full = _extract_chapter_heading_parts(eff_title)
    if want_num is None and not want_core and not want_full:
        return clamped

    best_idx = clamped
    best_score = -1.0

    for idx, entry in enumerate(toc):
        cand_raw = _toc_entry_title(entry)
        if not cand_raw:
            continue
        cand_num, cand_core, cand_full = _extract_chapter_heading_parts(cand_raw)
        dist = abs(idx - clamped)
        dist_bonus = 1.0 / (1.0 + dist * 0.05)

        sim = _fuzzy_core_similarity(want_core, cand_core) if (want_core and cand_core) else 0.0
        full_sim = _fuzzy_core_similarity(want_full, cand_full) if (want_full and cand_full) else 0.0
        num_exact = want_num is not None and cand_num is not None and want_num == cand_num

        score = 0.0
        if num_exact and want_core and cand_core and want_core == cand_core:
            score = 1000.0 + dist_bonus
        elif want_full and cand_full and want_full == cand_full:
            score = 980.0 + dist_bonus
        elif num_exact and want_core and cand_core and sim >= 0.55:
            score = 850.0 + sim * 100.0 + dist_bonus
        elif want_core and cand_core and len(want_core) >= 2 and want_core == cand_core:
            # Exact core title wins over a shifted chapter number with an unrelated heading
            num_delta = abs(want_num - cand_num) if (want_num is not None and cand_num is not None) else 0
            offset_bonus = 25.0 if num_delta <= 5 else 0.0
            score = 760.0 + offset_bonus + dist_bonus
        elif num_exact and (not want_core or not cand_core):
            score = 710.0 + dist_bonus
        elif want_core and cand_core and min(len(want_core), len(cand_core)) >= 3 and sim >= 0.72:
            score = 640.0 + sim * 100.0 + dist_bonus
        elif num_exact:
            score = 550.0 + sim * 80.0 + dist_bonus
        elif want_core and cand_core and min(len(want_core), len(cand_core)) >= 2 and sim >= 0.50:
            score = 400.0 + sim * 100.0 + dist_bonus
        elif want_full and cand_full and min(len(want_full), len(cand_full)) >= 3 and full_sim >= 0.68:
            score = 380.0 + full_sim * 100.0 + dist_bonus

        if score > best_score:
            best_score = score
            best_idx = idx

    return best_idx if best_score >= 380.0 else clamped


def _match_alternate_title_author(
    cand_title: str,
    cand_author: str,
    target_t: str,
    target_a: str,
) -> tuple[bool, int]:
    """Verify normalized Traditional/Simplified title & author match for source switching."""
    cand_t = _norm_title_key(cand_title)
    if not cand_t or not target_t:
        return False, 0

    if cand_t == target_t:
        title_tier = 3
    else:
        shorter, longer = (cand_t, target_t) if len(cand_t) <= len(target_t) else (target_t, cand_t)
        if len(shorter) >= 2 and shorter in longer and (len(longer) / len(shorter)) <= 2.4:
            title_tier = 2
        elif min(len(cand_t), len(target_t)) >= 3 and SequenceMatcher(None, target_t, cand_t).ratio() >= 0.85:
            title_tier = 1
        else:
            return False, 0

    cand_a = _norm_author_key(cand_author)
    if target_a and cand_a:
        if cand_a == target_a:
            author_tier = 3
        elif target_a in cand_a or cand_a in target_a:
            author_tier = 2
        elif min(len(target_a), len(cand_a)) >= 2 and SequenceMatcher(None, target_a, cand_a).ratio() >= 0.80:
            author_tier = 1
        else:
            return False, 0
    else:
        if title_tier < 2:
            return False, 0
        author_tier = 1

    return True, title_tier * 10 + author_tier


def _fold_tc_to_sc(text: str) -> str:
    """Fold high-frequency Traditional Chinese characters into Simplified Chinese."""
    if not text:
        return ""
    return str(text).translate(_TC_TO_SC_TABLE)


def _call_with_supported_kwargs(fn, *args, **kwargs):
    """Invoke ``fn(*args, **kwargs)``, dropping optional kwargs unsupported by simplified test stubs."""
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
        if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return fn(*args, **kwargs)
        filtered = {k: v for k, v in kwargs.items() if k in params}
        return fn(*args, **filtered)
    except (TypeError, ValueError):
        return fn(*args, **kwargs)


def _norm_title_key(title: str) -> str:
    txt = _fold_tc_to_sc(unicodedata.normalize("NFC", (title or "").strip())).casefold()
    return _BOOK_BRACKETS_RE.sub("", txt)


def _norm_author_key(author: str) -> str:
    txt = _fold_tc_to_sc(unicodedata.normalize("NFC", (author or "").strip()))
    txt = _AUTHOR_PREFIX_RE.sub("", txt)
    txt = _AUTHOR_SUFFIX_RE.sub("", txt)
    if not txt:
        return ""
    primary = _AUTHOR_SEP_RE.split(txt)[0].strip().casefold()
    if primary in ("佚名", "未知", "群星", "unknown", "anonymous", "不详"):
        return ""
    return _BOOK_BRACKETS_RE.sub("", primary)


def _dedup_book_key(title: str, author: str) -> tuple[str, str]:
    return (_norm_title_key(title), _norm_author_key(author))


def _is_noise_title(title: str) -> bool:
    t = (title or "").strip()
    if not t:
        return True
    return any(word in t for word in _DROP_WORDS)


def _validate_public_url_syntax(raw_url: str) -> str:
    """Validate declarative HTTP(S) base/rule URL without credentials or private/local hosts."""
    if not isinstance(raw_url, str):
        return ""
    cleaned = raw_url.strip()
    if "#" in cleaned:
        cleaned = cleaned.split("#", 1)[0].strip()
    if not cleaned or len(cleaned) > 2048 or any(ord(c) < 33 or ord(c) == 127 for c in cleaned):
        return ""
    try:
        parts = urlsplit(cleaned)
        port = parts.port
    except ValueError:
        return ""
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").rstrip(".").lower()
    if (
        scheme not in ("http", "https")
        or not host
        or parts.username is not None
        or parts.password is not None
        or (port is not None and not 1 <= port <= 65535)
        or "%" in host
    ):
        return ""
    if host in ("localhost", "localhost.localdomain") or host.endswith(
        (".local", ".internal", ".arpa", ".localhost")
    ):
        return ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host:
            return ""
    else:
        mapped = getattr(ip, "ipv4_mapped", None)
        if not (mapped or ip).is_global:
            return ""
    return cleaned


def _find_unsafe_script_reason(value: object, path: str = "root") -> str:
    """Recursively ensure zero @js:, <js>, eval(), javascript:, or Java bridge calls exist."""
    if isinstance(value, str):
        if not _UNSAFE_SCRIPT_ANY_RE.search(value):
            return ""
        for pat in _UNSAFE_SCRIPT_PATTERNS:
            if pat.search(value):
                return f"字段 {path} 含有不安全的脚本指令 ({pat.pattern})"
        return ""
    if isinstance(value, dict):
        for k, v in value.items():
            reason = _find_unsafe_script_reason(v, f"{path}.{k}")
            if reason:
                return reason
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            reason = _find_unsafe_script_reason(item, f"{path}[{idx}]")
            if reason:
                return reason
    return ""


def _fallback_parse_explore_categories(source_cfg: dict) -> list[dict]:
    """Pure-Python fallback category parser matching ``ebook_legado_engine.parse_explore_categories``."""
    base_url = str(source_cfg.get("bookSourceUrl") or "").strip()
    out: list[dict] = []
    seen_urls: set[str] = set()

    raw_cats = source_cfg.get("categories")
    if isinstance(raw_cats, list):
        for entry in raw_cats:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or entry.get("title") or "").strip()
            raw_u = str(entry.get("url") or "").strip()
            if not name or not raw_u:
                continue
            full_u = urljoin(base_url + "/", raw_u) if base_url else raw_u
            if full_u in seen_urls:
                continue
            seen_urls.add(full_u)
            std = str(entry.get("standard_cat") or "").strip().lower()
            if std not in CATEGORY_LABELS or std == "all":
                std = normalize_category_key(name)
            out.append({"name": name, "standard_cat": std, "url": full_u})
        if out:
            return out

    raw_explore = source_cfg.get("exploreUrl")
    if isinstance(raw_explore, str) and raw_explore.strip():
        txt = raw_explore.strip()
        if txt.startswith("["):
            try:
                parsed = json.loads(txt)
            except ValueError:
                parsed = None
            if isinstance(parsed, list):
                for entry in parsed:
                    if not isinstance(entry, dict):
                        continue
                    name = str(entry.get("title") or entry.get("name") or "").strip()
                    raw_u = str(entry.get("url") or "").strip()
                    if not name or not raw_u:
                        continue
                    full_u = urljoin(base_url + "/", raw_u) if base_url else raw_u
                    if full_u in seen_urls:
                        continue
                    seen_urls.add(full_u)
                    out.append({
                        "name": name,
                        "standard_cat": normalize_category_key(name),
                        "url": full_u,
                    })
                return out

        for token in _EXPLORE_SPLIT_RE.split(txt):
            part = token.strip()
            if "::" not in part:
                continue
            name, raw_u = part.split("::", 1)
            name, raw_u = name.strip(), raw_u.strip()
            if not name or not raw_u:
                continue
            full_u = urljoin(base_url + "/", raw_u) if base_url else raw_u
            if full_u in seen_urls:
                continue
            seen_urls.add(full_u)
            out.append({
                "name": name,
                "standard_cat": normalize_category_key(name),
                "url": full_u,
            })
    return out


def _parse_categories_for_source(source_cfg: dict) -> list[dict]:
    try:
        from .ebook_legado_engine import parse_explore_categories

        parsed = parse_explore_categories(source_cfg)
        if isinstance(parsed, list):
            return parsed
    except Exception as exc:
        _log.debug("解析书源发现分类失败，回退内置解析: %s", exc)
    return _fallback_parse_explore_categories(source_cfg)


def _normalize_legado_entry(
    raw: dict,
    *,
    builtin: bool,
    strict: bool = False,
) -> tuple[dict | None, str]:
    """Validate and normalize a declarative Legado book-source dictionary."""
    if not isinstance(raw, dict):
        return None, "书源条目不是 JSON 对象"

    name = str(raw.get("bookSourceName") or raw.get("name") or "").strip()
    raw_url = str(raw.get("bookSourceUrl") or raw.get("url") or "").strip()
    if not name:
        return None, "缺少书源名称 (bookSourceName)"
    base_url = _validate_public_url_syntax(raw_url)
    if not base_url:
        return None, "书源地址无效、含账号凭据或非公开 HTTP(S) 地址"

    # Reject login-gated sources
    for login_field in ("loginUrl", "loginUi", "loginCheckJs"):
        val = raw.get(login_field)
        if isinstance(val, str) and val.strip():
            return None, f"不支持需登录或含验证码门禁的书源 ({login_field})"
        if isinstance(val, (list, dict)) and val:
            return None, f"不支持需登录界面的书源 ({login_field})"

    # Reject audio / file-only non-text bookSourceType
    src_type = raw.get("bookSourceType", 0)
    if src_type not in (0, "0", None, ""):
        return None, f"不支持非文本类书源类型 (bookSourceType={src_type})"

    # Validate headers (allow dict or JSON string; reject hardcoded auth cookies/tokens)
    raw_header = raw.get("header")
    headers: dict[str, str] = {}
    if isinstance(raw_header, str) and raw_header.strip():
        try:
            parsed_hdr = json.loads(raw_header)
            if isinstance(parsed_hdr, dict):
                raw_header = parsed_hdr
            elif strict:
                return None, "header 字段不是合法的 JSON 对象"
        except ValueError:
            if strict:
                return None, "header 字段无法解析为 JSON 对象"
            raw_header = {}
    if isinstance(raw_header, dict):
        for hk, hv in raw_header.items():
            if not isinstance(hk, str) or not isinstance(hv, str):
                continue
            if hk.strip().lower() in _AUTH_HEADER_KEYS and hv.strip():
                return None, f"不支持携带登录凭据请求头的书源 ({hk})"
            if "\r" in hk or "\n" in hk or "\r" in hv or "\n" in hv:
                return None, "header 含非法换行符"
            headers[hk.strip()] = hv.strip()

    # Reject unsafe @js: / <js> / eval() scripts anywhere in rule fields
    script_reason = _find_unsafe_script_reason(raw)
    if script_reason:
        return None, script_reason

    # Verify essential book reading rules (TOC + Content + Search or Explore)
    rule_toc = raw.get("ruleToc")
    rule_content = raw.get("ruleContent")
    has_toc = isinstance(rule_toc, dict) and bool(
        str(rule_toc.get("chapterList") or "").strip()
        and str(rule_toc.get("chapterUrl") or "").strip()
    )
    has_content = isinstance(rule_content, dict) and bool(
        str(rule_content.get("content") or "").strip()
    )
    if not has_toc or not has_content:
        return None, "缺少章节目录规则 (ruleToc) 或正文提取规则 (ruleContent)"

    search_url = str(raw.get("searchUrl") or "").strip()
    categories = _parse_categories_for_source({**raw, "bookSourceUrl": base_url})
    if not search_url and not categories:
        return None, "书源须至少包含搜索地址 (searchUrl) 或分类发现地址 (exploreUrl)"

    raw_sid = str(raw.get("source_id") or "").strip()
    if raw_sid and _SOURCE_ID_RE.fullmatch(raw_sid):
        source_id = raw_sid
    else:
        prefix = "legado_" if builtin else "custom_"
        digest = hashlib.sha256(base_url.encode("utf-8")).hexdigest()[:12]
        source_id = f"{prefix}{digest}"

    raw_weight = raw.get("weight", raw.get("customOrder", 60 if builtin else 50))
    try:
        weight = max(-1000, min(10000, int(raw_weight)))
    except (TypeError, ValueError):
        weight = 60 if builtin else 50

    raw_latency = raw.get("preset_latency_ms", raw.get("latency_ms"))
    latency_ms: int | None = None
    if isinstance(raw_latency, (int, float)) and not isinstance(raw_latency, bool) and raw_latency >= 0:
        latency_ms = int(round(raw_latency))

    default_enabled = raw.get("enabled", True)
    if not isinstance(default_enabled, bool):
        default_enabled = True

    group_default = "内置全本书源" if builtin else "自定义书源"
    group = str(raw.get("bookSourceGroup") or group_default).strip() or group_default

    normalized = {
        "source_id": source_id,
        "bookSourceName": name[:128],
        "bookSourceGroup": group[:64],
        "bookSourceUrl": base_url,
        "enabled": default_enabled,
        "builtin": builtin,
        "weight": weight,
        "latency_ms": latency_ms,
        "preset_latency_ms": latency_ms,
        "header": headers,
        "charset": str(raw.get("charset") or "utf-8").strip() or "utf-8",
        "categories": categories,
        "exploreUrl": str(raw.get("exploreUrl") or "").strip(),
        "searchUrl": search_url,
        "searchMethod": str(raw.get("searchMethod") or "GET").strip().upper() or "GET",
        "searchBody": str(raw.get("searchBody") or "").strip(),
        "ruleExplore": dict(raw["ruleExplore"]) if isinstance(raw.get("ruleExplore"), dict) else {},
        "ruleSearch": dict(raw["ruleSearch"]) if isinstance(raw.get("ruleSearch"), dict) else {},
        "ruleBookInfo": dict(raw["ruleBookInfo"]) if isinstance(raw.get("ruleBookInfo"), dict) else {},
        "ruleToc": dict(rule_toc),
        "ruleContent": dict(rule_content),
    }
    if isinstance(raw.get("verified_sample"), dict):
        normalized["verified_sample"] = dict(raw["verified_sample"])
    return normalized, ""


def _extract_raw_source_list(payload: object) -> list:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        if isinstance(payload.get("sources"), list):
            return payload["sources"]
        if isinstance(payload.get("items"), list):
            return payload["items"]
        if "bookSourceUrl" in payload or "bookSourceName" in payload:
            return [payload]
    return []


def _sanitize_cache_card(card: dict, *, include_alts: bool = True) -> dict | None:
    """Return a clean, token-free, JSON-safe subset of a book card for SWR disk cache."""
    if not isinstance(card, dict):
        return None
    title = str(card.get("title") or "").strip()[:200]
    if not title or _is_noise_title(title):
        return None
    clean: dict[str, object] = {}
    for key in _SAFE_CACHE_CARD_KEYS:
        if key not in card:
            continue
        val = card[key]
        if key in ("book_url", "cover_url"):
            if isinstance(val, str) and val.strip():
                safe_u = _validate_public_url_syntax(val.strip())
                clean[key] = safe_u
            else:
                clean[key] = ""
        elif key == "intro":
            clean[key] = str(val or "").strip()[:400]
        elif key in ("formats", "authors"):
            if isinstance(val, (list, tuple)):
                clean[key] = [str(v).strip()[:48] for v in val[:12] if str(v).strip()]
        elif key in ("weight", "source_count"):
            try:
                clean[key] = int(val)
            except (TypeError, ValueError):
                pass
        elif isinstance(val, (str, int, float, bool)) or val is None:
            clean[key] = val[:200] if isinstance(val, str) else val
    clean["title"] = title
    if not clean.get("author"):
        clean["author"] = "佚名"
    if include_alts:
        raw_alts = card.get("alternative_hits")
        alts: list[dict] = []
        if isinstance(raw_alts, list):
            for alt in raw_alts[:5]:
                san = _sanitize_cache_card(alt, include_alts=False)
                if san is not None:
                    alts.append(san)
        clean["alternative_hits"] = alts
        clean["source_count"] = max(int(clean.get("source_count") or 1), 1 + len(alts))
    return clean


def _make_interactive_legado_fetch_fn(
    *,
    connect_timeout: float = FAST_CONNECT_TIMEOUT_S,
    read_timeout: float = FAST_READ_TIMEOUT_S,
    cancel_fn=None,
    deadline_mono: float | None = None,
):
    """Build an SSRF-checked HTTP fetch_fn with per-domain Keep-Alive Session pooling and deadline abort."""
    from .ebook_legado_engine import (
        MAX_REDIRECT_HOPS,
        MAX_RESPONSE_BYTES,
        get_pooled_http_session,
        validate_public_http_url,
    )

    def _fetch(
        url: str,
        method: str,
        headers: dict[str, str],
        body_bytes: bytes | None,
        timeout: float,
        proxy: str | None,
    ) -> tuple[int, str, bytes, dict[str, str]]:
        current_url = url
        cur_method = (method or "GET").upper()
        cur_body = body_bytes if cur_method in ("POST", "PUT", "PATCH") else None
        cur_headers = dict(headers or {})
        proxies = {"http": proxy, "https": proxy} if proxy else None
        base_read = min(float(read_timeout), max(0.45, float(timeout)))
        base_conn = min(float(connect_timeout), base_read)

        for hop in range(MAX_REDIRECT_HOPS + 1):
            if _is_cancelled(cancel_fn):
                raise InterruptedError("电子书请求已取消")
            if deadline_mono is not None and _mono() >= deadline_mono:
                raise TimeoutError("电子书检索超出时间预算")
            current_url = validate_public_http_url(current_url)
            if _is_cancelled(cancel_fn):
                raise InterruptedError("电子书请求已取消")
            if deadline_mono is not None:
                rem = deadline_mono - _mono()
                if rem <= 0.04:
                    raise TimeoutError("电子书检索超出时间预算")
                eff_conn = min(base_conn, max(0.18, rem))
                eff_read = min(base_read, max(0.22, rem))
            else:
                eff_conn = base_conn
                eff_read = base_read
            session = get_pooled_http_session(current_url, proxy=proxy)
            resp = session.request(
                cur_method,
                current_url,
                headers=cur_headers,
                data=cur_body,
                timeout=(eff_conn, eff_read),
                allow_redirects=False,
                stream=True,
                proxies=proxies,
            )
            try:
                status = int(resp.status_code)
                if status in (301, 302, 303, 307, 308):
                    location = (resp.headers.get("Location") or "").strip()
                    if not location:
                        resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                        return status, current_url, b"", resp_headers
                    if hop >= MAX_REDIRECT_HOPS:
                        raise ValueError(f"重定向次数超过上限 ({MAX_REDIRECT_HOPS})")
                    next_url = urljoin(current_url, location)
                    next_url = validate_public_http_url(next_url)
                    if status in (301, 302, 303) and cur_method != "HEAD":
                        cur_method = "GET"
                        cur_body = None
                        cur_headers = {
                            k: v
                            for k, v in cur_headers.items()
                            if k.lower() not in ("content-type", "content-length")
                        }
                    if urlsplit(next_url).netloc.lower() != urlsplit(current_url).netloc.lower():
                        cur_headers = {
                            k: v
                            for k, v in cur_headers.items()
                            if k.lower() not in ("host", "origin", "cookie", "authorization")
                        }
                    current_url = next_url
                    continue

                chunks: list[bytes] = []
                total = 0
                for chunk in resp.iter_content(chunk_size=32768):
                    if _is_cancelled(cancel_fn):
                        raise InterruptedError("电子书请求已取消")
                    if deadline_mono is not None and _mono() >= deadline_mono:
                        raise TimeoutError("电子书检索超出时间预算")
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MAX_RESPONSE_BYTES:
                        raise ValueError(f"响应体超过大小上限 ({MAX_RESPONSE_BYTES} bytes)")
                    chunks.append(chunk)
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                return status, current_url, b"".join(chunks), resp_headers
            finally:
                resp.close()
        raise ValueError("HTTP 重定向异常终止")

    return _fetch


_HTML_STRIP_RE = re.compile(r"<[^>]+>")
_IA_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
_PDF_URL_IN_HTML_RE = re.compile(r"""https://[^\s"'<>]+?\.pdf(?:\?[^\s"'<>]*)?""", re.IGNORECASE)


def _strip_html_plain(raw: object, limit: int = 800) -> str:
    if not isinstance(raw, str) or not raw:
        return ""
    unescaped = html.unescape(_HTML_STRIP_RE.sub(" ", raw))
    return " ".join(unescaped.replace("\x00", "").split())[:limit]


def _provider_check_cancel(cancel) -> None:
    if cancel is not None and cancel():
        raise MediaCancelled("开放书目查询已取消")


def _load_pooled_fetch_document():
    """Lazily load ``public_pooled_http.fetch_pooled_document`` with graceful Wave-1 fallback."""
    try:
        from .public_pooled_http import fetch_pooled_document
    except ImportError:
        return None
    return fetch_pooled_document if callable(fetch_pooled_document) else None


def _resolve_document_fetcher(fetch_fn=None):
    """Resolve active document fetcher: explicit ``fetch_fn`` > monkeypatched ``fetch_document`` > pooled HTTP > default."""
    if callable(fetch_fn):
        return fetch_fn
    if fetch_document is not _DEFAULT_FETCH_DOCUMENT:
        return fetch_document
    pooled = _load_pooled_fetch_document()
    if pooled is not None:
        return pooled
    return _DEFAULT_FETCH_DOCUMENT


def _runtime_fetch_document(url: str, *args, fetch_fn=None, **kwargs):
    """Dispatch anonymous public document fetches through the highest-precedence runtime fetcher."""
    fetcher = _resolve_document_fetcher(fetch_fn)
    return fetcher(url, *args, **kwargs)


def _provider_fetch_json(
    fetch_fn,
    url: str,
    *,
    allowed_hosts: frozenset[str],
    cancel=None,
    timeout: float = 8.0,
    proxy: str | None = None,
) -> object:
    _provider_check_cancel(cancel)
    safe_req = _validate_public_url_syntax(url)
    if not safe_req or urlsplit(safe_req).scheme.lower() != "https":
        raise ValueError("开放书目请求地址无效")
    eff_to = max(0.35, min(float(timeout or 8.0), 25.0))
    resp = _runtime_fetch_document(
        safe_req,
        fetch_fn=fetch_fn,
        cancel=cancel,
        timeout=eff_to,
        max_bytes=MAX_CUSTOM_IMPORT_BYTES,
        proxy=proxy,
    )
    _provider_check_cancel(cancel)
    if isinstance(resp, SearchPage):
        return resp
    final_u = _validate_public_url_syntax(str(getattr(resp, "url", safe_req) or safe_req))
    final_host = (urlsplit(final_u).hostname or "").rstrip(".").lower() if final_u else ""
    if not final_u or urlsplit(final_u).scheme.lower() != "https" or final_host not in allowed_hosts:
        raise ValueError("开放书目响应来源不在允许的 HTTPS 主机白名单内")
    status = int(getattr(resp, "status", 200) or 200)
    if status >= 400:
        raise ValueError(f"开放书目接口返回 HTTP {status}")
    raw = getattr(resp, "body", b"")
    if not isinstance(raw, (bytes, bytearray)) or not raw or len(raw) > MAX_CUSTOM_IMPORT_BYTES:
        raise ValueError("开放书目 JSON 响应为空或超出上限")
    return json.loads(bytes(raw).decode("utf-8-sig", errors="replace"))


class _OpenLibraryCatalogProvider:
    """OpenLibrary global open catalog search & Internet Archive public scan resolver."""

    _HOSTS = frozenset({"openlibrary.org", "www.openlibrary.org"})

    def __init__(self, fetch=None) -> None:
        self._fetch = fetch
        self.info = ProviderInfo(
            id="openlibrary",
            name="OpenLibrary · 全球开放图书馆",
            kind="ebooks",
            homepage="https://openlibrary.org/",
            description="Internet Archive OpenLibrary 全球开放书目索引与公版馆藏。",
        )
        self._lock = threading.RLock()
        self._ia_cache: OrderedDict[str, str] = OrderedDict()

    def search(self, query: str, *, cursor: str = "", limit: int = 15, cancel=None, timeout: float = 8.0, proxy=None):
        _provider_check_cancel(cancel)
        q = " ".join(str(query or "").split())[:256]
        if not q:
            return SearchPage(self.info.id, ())
        lim = max(1, min(int(limit or 15), 40))
        page_num = int(cursor) if cursor.isdigit() and 1 <= int(cursor) <= 200 else 1
        params = urlencode(
            {
                "q": q,
                "limit": lim,
                "page": page_num,
                "fields": "key,title,author_name,first_publish_year,isbn,ia,cover_i,language,public_scan_b",
            }
        )
        data = _provider_fetch_json(
            self._fetch,
            f"https://openlibrary.org/search.json?{params}",
            allowed_hosts=self._HOSTS,
            cancel=cancel,
            timeout=timeout,
            proxy=proxy,
        )
        if isinstance(data, SearchPage):
            return SearchPage(self.info.id, data.items)
        docs = data.get("docs") if isinstance(data, dict) else None
        if not isinstance(docs, list):
            return SearchPage(self.info.id, ())
        items: list[CatalogItem] = []
        for row in docs[:lim]:
            if not isinstance(row, dict):
                continue
            title = _strip_html_plain(row.get("title"), 300)
            raw_key = str(row.get("key") or "").strip()
            if not title or not raw_key:
                continue
            clean_id = re.sub(r"[^A-Za-z0-9_./-]", "", raw_key.lstrip("/"))[:96] or hashlib.sha256(
                title.encode("utf-8")
            ).hexdigest()[:16]
            authors_raw = row.get("author_name")
            creators = (
                tuple(
                    dict.fromkeys(
                        _strip_html_plain(a, 120)
                        for a in authors_raw[:6]
                        if isinstance(a, str) and _strip_html_plain(a, 120)
                    )
                )
                if isinstance(authors_raw, list)
                else ()
            )
            year = str(row.get("first_publish_year") or "").strip()[:16]
            isbns = row.get("isbn")
            isbn = str(isbns[0]).strip()[:32] if isinstance(isbns, list) and isbns else ""
            langs = row.get("language")
            lang = str(langs[0]).strip()[:16] if isinstance(langs, list) and langs else ""
            cover_i = row.get("cover_i")
            cover_url = (
                f"https://covers.openlibrary.org/b/id/{int(cover_i)}-M.jpg"
                if isinstance(cover_i, int) and cover_i > 0
                else ""
            )
            ia_list = row.get("ia")
            ia_slug = ""
            if isinstance(ia_list, list):
                for cand in ia_list:
                    if isinstance(cand, str) and _IA_SAFE_ID_RE.fullmatch(cand.strip()):
                        ia_slug = cand.strip()
                        break
            if ia_slug and bool(row.get("public_scan_b", True)):
                with self._lock:
                    self._ia_cache[clean_id] = ia_slug
                    while len(self._ia_cache) > 256:
                        self._ia_cache.popitem(last=False)
            src_url = f"https://openlibrary.org/{clean_id.lstrip('/')}"
            fmts = ("EPUB", "PDF", "TXT") if ia_slug else ("EPUB", "PDF")
            items.append(
                CatalogItem(
                    provider_id=self.info.id,
                    item_id=clean_id,
                    kind="ebooks",
                    title=title,
                    creators=creators,
                    year=year,
                    language=lang,
                    isbn=isbn,
                    source_url=_validate_public_url_syntax(src_url) or "https://openlibrary.org/",
                    artwork_url=_validate_public_url_syntax(cover_url),
                    formats=fmts,
                    description="OpenLibrary 开放图书馆馆藏书目。",
                    license="开放书目（公版扫描本支持直下）",
                )
            )
        return SearchPage(self.info.id, tuple(items))

    def detail(self, item: CatalogItem, *, cancel=None, timeout: float = 12.0, proxy=None):
        _ = (timeout, proxy)
        _provider_check_cancel(cancel)
        with self._lock:
            ia_slug = self._ia_cache.get(item.item_id, "")
        if not ia_slug and _IA_SAFE_ID_RE.fullmatch(item.item_id):
            ia_slug = item.item_id
        if ia_slug:
            base_dl = f"https://archive.org/download/{ia_slug}/{ia_slug}"
            return (
                DownloadOption(
                    provider_id=self.info.id,
                    item_id=item.item_id,
                    option_id="ia_epub",
                    title=item.title,
                    url=f"{base_dl}.epub",
                    format="epub",
                    mime="application/epub+zip",
                    availability="public",
                    source_url=item.source_url,
                    note="OpenLibrary 关联的 Internet Archive 公版 EPUB。",
                ),
                DownloadOption(
                    provider_id=self.info.id,
                    item_id=item.item_id,
                    option_id="ia_pdf",
                    title=item.title,
                    url=f"{base_dl}.pdf",
                    format="pdf",
                    mime="application/pdf",
                    availability="public",
                    source_url=item.source_url,
                    note="OpenLibrary 关联的 Internet Archive 公版 PDF。",
                ),
            )
        return (
            DownloadOption(
                provider_id=self.info.id,
                item_id=item.item_id,
                option_id="borrow_only",
                title=item.title,
                availability="unavailable",
                source_url=item.source_url,
                note="该 OpenLibrary 馆藏为借阅受控条目，无免登录直链文件。",
            ),
        )


class _OpenStaxCatalogProvider:
    """OpenStax peer-reviewed CC-BY 4.0 university textbooks provider."""

    _HOSTS = frozenset({"openstax.org", "www.openstax.org"})
    _CN_SUBJECT_ALIASES: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
        (("物理", "力学", "光学", "电磁"), ("physics", "university physics", "college physics")),
        (("数学", "微积分", "代数", "几何", "线性"), ("calculus", "algebra", "precalculus", "math")),
        (("计算机", "编程", "软件", "代码", "数据", "python"), ("python", "computer", "data", "information")),
        (("统计", "概率"), ("statistics",)),
        (("经济", "宏观", "微观", "金融", "会计", "商学"), ("economics", "finance", "accounting", "business")),
        (("生物", "解剖", "生理", "微生物", "基因"), ("biology", "anatomy", "microbiology")),
        (("化学", "有机"), ("chemistry", "organic")),
        (("心理", "社会", "哲学", "政治"), ("psychology", "sociology", "philosophy", "government")),
        (("历史", "世界史"), ("history",)),
        (("天文", "宇宙", "星系"), ("astronomy",)),
    )

    def __init__(self, fetch=None) -> None:
        self._fetch = fetch
        self.info = ProviderInfo(
            id="openstax_books",
            name="OpenStax · 大学开放教材",
            kind="ebooks",
            homepage="https://openstax.org/",
            description="莱斯大学 OpenStax 同行评审 CC BY 4.0 开放大学教材库。",
        )
        self._lock = threading.RLock()
        self._pdf_cache: OrderedDict[str, str] = OrderedDict()

    def _expand_tokens(self, query: str) -> list[str]:
        low = query.casefold()
        tokens = [tok for tok in re.split(r"\s+", low) if tok]
        for cn_keys, en_aliases in self._CN_SUBJECT_ALIASES:
            if any(k in low for k in cn_keys):
                tokens.extend(en_aliases)
        return list(dict.fromkeys(tokens))

    def search(self, query: str, *, cursor: str = "", limit: int = 15, cancel=None, timeout: float = 8.0, proxy=None):
        _provider_check_cancel(cancel)
        if cursor:
            return SearchPage(self.info.id, ())
        q = " ".join(str(query or "").split())[:256]
        if not q:
            return SearchPage(self.info.id, ())
        lim = max(1, min(int(limit or 15), 40))
        api_url = (
            "https://openstax.org/apps/cms/api/v2/pages/"
            "?type=books.Book&limit=50&fields=title,slug,cover_url,high_resolution_pdf_url,webview_link,book_state"
        )
        data = _provider_fetch_json(
            self._fetch,
            api_url,
            allowed_hosts=self._HOSTS,
            cancel=cancel,
            timeout=timeout,
            proxy=proxy,
        )
        if isinstance(data, SearchPage):
            return SearchPage(self.info.id, data.items)
        raw_items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(raw_items, list):
            return SearchPage(self.info.id, ())

        match_tokens = self._expand_tokens(q)
        matched_rows: list[dict] = []
        live_rows: list[dict] = []
        for row in raw_items:
            if not isinstance(row, dict):
                continue
            state = str(row.get("book_state") or "live").lower()
            if state not in ("live", "new_edition_available", ""):
                continue
            live_rows.append(row)
            meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
            hay = " ".join(
                (
                    str(row.get("title") or ""),
                    str(row.get("slug") or meta.get("slug") or ""),
                )
            ).casefold()
            if any(tok in hay for tok in match_tokens):
                matched_rows.append(row)

        chosen = matched_rows if matched_rows else (live_rows[:lim] if q.lower() in ("openstax", "textbook", "教材") else [])
        out: list[CatalogItem] = []
        for row in chosen[:lim]:
            title = _strip_html_plain(row.get("title"), 240)
            if not title:
                continue
            meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
            slug = str(row.get("slug") or meta.get("slug") or row.get("id") or "").strip()
            item_id = re.sub(r"[^A-Za-z0-9_.-]", "-", slug)[:80] or str(row.get("id") or "book")
            pdf_url = _validate_public_url_syntax(str(row.get("high_resolution_pdf_url") or ""))
            cover_url = _validate_public_url_syntax(str(row.get("cover_url") or ""))
            web_url = _validate_public_url_syntax(str(row.get("webview_link") or "")) or (
                f"https://openstax.org/details/books/{quote(item_id)}"
            )
            if pdf_url and pdf_url.startswith("https://"):
                with self._lock:
                    self._pdf_cache[item_id] = pdf_url
                    while len(self._pdf_cache) > 256:
                        self._pdf_cache.popitem(last=False)
            out.append(
                CatalogItem(
                    provider_id=self.info.id,
                    item_id=item_id,
                    kind="ebooks",
                    title=title,
                    creators=("OpenStax",),
                    language="en",
                    source_url=web_url,
                    artwork_url=cover_url,
                    formats=("PDF",),
                    description="OpenStax 同行评审开放大学教材（CC BY 4.0 完整高清 PDF）。",
                    license="CC BY 4.0",
                )
            )
        return SearchPage(self.info.id, tuple(out))

    def detail(self, item: CatalogItem, *, cancel=None, timeout: float = 12.0, proxy=None):
        _ = (timeout, proxy)
        _provider_check_cancel(cancel)
        with self._lock:
            pdf_url = self._pdf_cache.get(item.item_id, "")
        if pdf_url:
            return (
                DownloadOption(
                    provider_id=self.info.id,
                    item_id=item.item_id,
                    option_id="pdf_hires",
                    title=item.title,
                    url=pdf_url,
                    format="pdf",
                    mime="application/pdf",
                    availability="public",
                    source_url=item.source_url,
                    license="CC BY 4.0",
                    note="OpenStax 官方高清完整版开放教材 PDF。",
                ),
            )
        return (
            DownloadOption(
                provider_id=self.info.id,
                item_id=item.item_id,
                option_id="web_only",
                title=item.title,
                availability="unavailable",
                source_url=item.source_url,
                note="请先检索获取该教材直链 PDF 元数据，或访问来源页面阅读。",
            ),
        )


_CTEXT_CANONICAL_WORKS: tuple[tuple[str, str, str, str, str], ...] = (
    ("analects", "论语", "孔子及弟子", "儒家经典 · 先秦语录体典籍", "儒家 论语 孔子 四书 仁政"),
    ("mengzi", "孟子", "孟轲", "儒家经典 · 战国思想散文集", "儒家 孟子 四书 浩然之气"),
    ("liji", "礼记", "戴圣 编", "儒家五经礼制与大学中庸原典", "儒家 礼记 大学 中庸 五经"),
    ("book-of-changes", "周易", "周文王 等", "群经之首 · 卦爻辞与十翼传注", "易经 周易 八卦 五经 哲学"),
    ("book-of-poetry", "诗经", "先秦群贤", "中国最早诗歌总集 · 风雅颂三百零五篇", "诗经 国风 雅颂 五经 古诗"),
    ("shang-shu", "尚书", "先秦史官", "上古政事史料汇编 · 虞夏商周典谟训诰", "尚书 书经 上古 历史 五经"),
    ("chun-qiu-zuo-zhuan", "春秋左传", "左丘明", "编年体春秋史传文学典范", "左传 春秋 先秦 历史 编年"),
    ("xiao-jing", "孝经", "曾参 述", "儒家伦理十三经核心典籍", "孝经 儒家 十三经"),
    ("er-ya", "尔雅", "汉初经师", "中国最早词典与训诂学名著", "尔雅 训诂 辞书 十三经"),
    ("dao-de-jing", "道德经", "老子（李耳）", "道家哲学原典 · 道经与德经八十一章", "老子 道德经 道家 哲学 无为"),
    ("zhuangzi", "庄子", "庄周", "道家经典 · 内篇外篇杂篇三十三篇", "庄子 南华经 逍遥游 齐物论 道家"),
    ("liezi", "列子", "列御寇", "道家冲虚真经寓言哲理集", "列子 道家 寓言 冲虚真经"),
    ("mozi", "墨子", "墨翟", "墨家学派兼爱非攻与墨辩科学原典", "墨子 墨家 兼爱 非攻 逻辑"),
    ("xunzi", "荀子", "荀况", "战国儒家集大成哲学政论集", "荀子 劝学 天论 性恶 儒家"),
    ("hanfeizi", "韩非子", "韩非", "法家思想集大成政论与寓言巨著", "韩非子 法家 五蠹 孤愤 政论"),
    ("art-of-war", "孙子兵法", "孙武", "世界古代军事学鼻祖十三篇", "孙子兵法 孙武 兵家 军事 谋略"),
    ("wuzi", "吴子", "吴起", "战国兵家名篇武经七书之一", "吴子 吴起 兵家 军事"),
    ("shang-jun-shu", "商君书", "商鞅及后学", "战国秦法家变法耕战理论专著", "商君书 商鞅 法家 变法"),
    ("guanzi", "管子", "管仲及稷下学派", "齐国政治经济哲学百科典籍", "管子 管仲 经济 法家 稷下"),
    ("lv-shi-chun-qiu", "吕氏春秋", "吕不韦 门客", "秦统一前杂家思想百科全书", "吕氏春秋 杂家 十二纪 八览 六论"),
    ("huainanzi", "淮南子", "刘安 编", "西汉黄老道家与自然科学总汇", "淮南子 鸿烈 刘安 道家 杂家"),
    ("shiji", "史记", "司马迁", "二十四史之首 · 纪传体通史百三十篇", "史记 司马迁 太史公 二十四史 历史"),
    ("han-shu", "汉书", "班固", "中国第一部纪传体断代史", "汉书 班固 西汉 二十四史 历史"),
    ("hou-han-shu", "后汉书", "范晔", "东汉纪传体断代史巨著", "后汉书 范晔 东汉 二十四史 历史"),
    ("zhan-guo-ce", "战国策", "刘向 编订", "战国纵横家游说策论国别体史书", "战国策 刘向 纵横家 战国 历史"),
    ("guoyu", "国语", "左丘明 传", "中国最早国别体史书 · 周鲁齐晋郑楚吴越", "国语 国别史 先秦 历史"),
    ("shan-hai-jing", "山海经", "先秦佚名", "上古地理神话方志奇书十八卷", "山海经 神话 地理 异兽 先秦"),
    ("chu-ci", "楚辞", "屈原、宋玉 等", "战国楚地浪漫主义诗歌总集", "楚辞 屈原 离骚 九歌 天问 诗词"),
    ("lunheng", "论衡", "王充", "东汉唯物主义哲学批判名著", "论衡 王充 东汉 哲学"),
    ("yan-tie-lun", "盐铁论", "桓宽", "西汉盐铁会议财政经济辩论实录", "盐铁论 桓宽 经济 历史 西汉"),
    ("shishuo-xinyu", "世说新语", "刘义庆", "魏晋南北朝名士言行志人小说经典", "世说新语 刘义庆 魏晋 志人 文学"),
    ("wenxin-diaolong", "文心雕龙", "刘勰", "中国古代文学理论批评体大思精巨著", "文心雕龙 刘勰 文学理论 南北朝"),
    ("yanshi-jiaxun", "颜氏家训", "颜之推", "南北朝家庭教育与治学处世经典", "颜氏家训 颜之推 家训 国学"),
    ("meng-xi-bi-tan", "梦溪笔谈", "沈括", "北宋科学技术史与人文笔记百科名著", "梦溪笔谈 沈括 科技 宋代 笔记"),
    ("zi-zhi-tong-jian", "资治通鉴", "司马光", "编年体通史巨著二百九十四卷", "资治通鉴 司马光 编年史 历史 宋代"),
    ("zhen-guan-zheng-yao", "贞观政要", "吴兢", "唐太宗贞观之治政论史料汇编", "贞观政要 吴兢 唐代 历史 政论"),
)


class _CtextClassicsProvider:
    """Chinese Text Project (ctext.org) classical Chinese philosophy & history catalog."""

    _HOSTS = frozenset({"api.ctext.org", "ctext.org"})

    def __init__(self, fetch=None) -> None:
        self._fetch = fetch
        self.info = ProviderInfo(
            id="ctext_classics",
            name="中国哲学书电子化计划 · 诸子百家",
            kind="ebooks",
            homepage="https://ctext.org/",
            description="先秦两汉至宋明诸子百家、经史子集公版古籍文献索引。",
        )

    def search(self, query: str, *, cursor: str = "", limit: int = 15, cancel=None, timeout: float = 6.0, proxy=None):
        _provider_check_cancel(cancel)
        if cursor:
            return SearchPage(self.info.id, ())
        q = " ".join(str(query or "").split())[:256]
        if not q:
            return SearchPage(self.info.id, ())
        if callable(self._fetch):
            resp = self._fetch(
                f"https://api.ctext.org/getstatus?q={quote(q)}",
                cancel=cancel,
                timeout=max(0.35, float(timeout or 6.0)),
                max_bytes=MAX_CUSTOM_IMPORT_BYTES,
                proxy=proxy,
            )
            if isinstance(resp, SearchPage):
                return SearchPage(self.info.id, resp.items)

        lim = max(1, min(int(limit or 15), 40))
        q_low = q.casefold()
        generic = q_low in ("古籍", "国学", "诸子", "经典", "哲学", "历史", "ctext", "classic")
        scored: list[tuple[int, tuple[str, str, str, str, str]]] = []
        for entry in _CTEXT_CANONICAL_WORKS:
            slug, title, author, desc, tags = entry
            if generic:
                scored.append((1, entry))
                continue
            if q_low == title.casefold() or q_low == slug:
                scored.append((0, entry))
            elif q_low in title.casefold() or title.casefold() in q_low:
                scored.append((1, entry))
            elif q_low in author.casefold() or q_low in tags.casefold() or q_low in desc.casefold():
                scored.append((2, entry))

        scored.sort(key=lambda pair: pair[0])
        items: list[CatalogItem] = []
        for _, (slug, title, author, desc, _) in scored[:lim]:
            page_url = f"https://ctext.org/{slug}/zh"
            items.append(
                CatalogItem(
                    provider_id=self.info.id,
                    item_id=slug,
                    kind="ebooks",
                    title=title,
                    creators=(author,),
                    language="zh",
                    source_url=page_url,
                    formats=("HTML", "TXT"),
                    description=f"中国哲学书电子化计划公版原典：{desc}。",
                    license="公版古籍文献",
                )
            )
        return SearchPage(self.info.id, tuple(items))

    def detail(self, item: CatalogItem, *, cancel=None, timeout: float = 8.0, proxy=None):
        _ = (timeout, proxy)
        _provider_check_cancel(cancel)
        slug = re.sub(r"[^a-z0-9-]", "", item.item_id.lower())[:64] or "analects"
        url = f"https://ctext.org/{slug}/zh"
        return (
            DownloadOption(
                provider_id=self.info.id,
                item_id=item.item_id,
                option_id="ctext_html",
                title=item.title,
                url=url,
                format="html",
                mime="text/html",
                availability="public",
                source_url=url,
                license="公版古籍文献",
                note="中国哲学书电子化计划公开古籍原文页面。",
            ),
        )


class _ShugeClassicsProvider:
    """Shuge (shuge.org) public-domain ancient rare books digital library via WP REST JSON."""

    _HOSTS = frozenset({"www.shuge.org", "shuge.org"})

    def __init__(self, fetch=None) -> None:
        self._fetch = fetch
        self.info = ProviderInfo(
            id="shuge_classics",
            name="书格 · 古籍善本数字馆",
            kind="ebooks",
            homepage="https://www.shuge.org/",
            description="有品格的数字古籍图书馆，收录宋元明清公开版权善本古籍。",
        )
        self._lock = threading.RLock()
        self._pdf_cache: OrderedDict[str, str] = OrderedDict()

    def search(self, query: str, *, cursor: str = "", limit: int = 15, cancel=None, timeout: float = 8.0, proxy=None):
        _provider_check_cancel(cancel)
        if cursor:
            return SearchPage(self.info.id, ())
        q = " ".join(str(query or "").split())[:256]
        if not q:
            return SearchPage(self.info.id, ())
        lim = max(1, min(int(limit or 15), 20))
        api_url = f"https://www.shuge.org/wp-json/wp/v2/posts?{urlencode({'search': q, 'per_page': lim})}"
        data = _provider_fetch_json(
            self._fetch,
            api_url,
            allowed_hosts=self._HOSTS,
            cancel=cancel,
            timeout=timeout,
            proxy=proxy,
        )
        if isinstance(data, SearchPage):
            return SearchPage(self.info.id, data.items)
        if not isinstance(data, list):
            return SearchPage(self.info.id, ())

        items: list[CatalogItem] = []
        for row in data[:lim]:
            if not isinstance(row, dict):
                continue
            post_id = str(row.get("id") or "").strip()
            t_obj = row.get("title") if isinstance(row.get("title"), dict) else {}
            title = _strip_html_plain(t_obj.get("rendered"), 240)
            if not post_id.isdigit() or not title:
                continue
            ex_obj = row.get("excerpt") if isinstance(row.get("excerpt"), dict) else {}
            cnt_obj = row.get("content") if isinstance(row.get("content"), dict) else {}
            raw_html = str(cnt_obj.get("rendered") or "")
            desc = _strip_html_plain(ex_obj.get("rendered") or raw_html, 360)
            link = _validate_public_url_syntax(str(row.get("link") or "")) or f"https://www.shuge.org/?p={post_id}"
            date_str = str(row.get("date") or "")[:4]
            year = date_str if date_str.isdigit() else ""

            pdf_match = _PDF_URL_IN_HTML_RE.search(raw_html)
            direct_pdf = _validate_public_url_syntax(pdf_match.group(0)) if pdf_match else ""
            if direct_pdf and direct_pdf.startswith("https://"):
                with self._lock:
                    self._pdf_cache[post_id] = direct_pdf
                    while len(self._pdf_cache) > 256:
                        self._pdf_cache.popitem(last=False)

            items.append(
                CatalogItem(
                    provider_id=self.info.id,
                    item_id=post_id,
                    kind="ebooks",
                    title=title,
                    creators=("书格古籍馆藏",),
                    year=year,
                    language="zh",
                    source_url=link,
                    formats=("PDF", "HTML") if direct_pdf else ("HTML",),
                    description=desc or "书格数字古籍善本公开条目。",
                    license="公版古籍（Public Domain）",
                )
            )
        return SearchPage(self.info.id, tuple(items))

    def detail(self, item: CatalogItem, *, cancel=None, timeout: float = 8.0, proxy=None):
        _ = (timeout, proxy)
        _provider_check_cancel(cancel)
        with self._lock:
            pdf_url = self._pdf_cache.get(item.item_id, "")
        opts: list[DownloadOption] = []
        if pdf_url:
            opts.append(
                DownloadOption(
                    provider_id=self.info.id,
                    item_id=item.item_id,
                    option_id="shuge_pdf",
                    title=item.title,
                    url=pdf_url,
                    format="pdf",
                    mime="application/pdf",
                    availability="public",
                    source_url=item.source_url,
                    license="Public Domain",
                    note="书格公开古籍高清影印 PDF 直链。",
                )
            )
        src_u = _validate_public_url_syntax(item.source_url)
        if src_u:
            opts.append(
                DownloadOption(
                    provider_id=self.info.id,
                    item_id=item.item_id,
                    option_id="shuge_html",
                    title=item.title,
                    url=src_u,
                    format="html",
                    mime="text/html",
                    availability="public",
                    source_url=src_u,
                    license="Public Domain",
                    note="书格古籍书目考证与馆藏归档页。",
                )
            )
        return tuple(opts)


class _WikibooksProvider:
    """Wikimedia Wikibooks open-source computing, engineering & textbook provider (zh/en)."""

    def __init__(
        self,
        fetch=None,
        *,
        provider_id: str = "wikibooks_zh",
        name: str = "维基教科书 · 中文开源技术",
        language: str = "zh",
    ) -> None:
        lang = language.strip().lower()
        if lang not in ("zh", "en"):
            raise ValueError("Wikibooks 语言代码仅支持 zh 或 en")
        self.language = lang
        self.origin = f"https://{lang}.wikibooks.org"
        self._hosts = frozenset({f"{lang}.wikibooks.org"})
        self._fetch = fetch
        self.info = ProviderInfo(
            id=provider_id,
            name=name,
            kind="ebooks",
            homepage=f"{self.origin}/",
            description="维基教科书开源编程、计算机科学与工程技术开放图书（CC BY-SA 4.0）。",
        )

    def search(self, query: str, *, cursor: str = "", limit: int = 15, cancel=None, timeout: float = 8.0, proxy=None):
        _provider_check_cancel(cancel)
        if cursor:
            return SearchPage(self.info.id, ())
        q = " ".join(str(query or "").split())[:256]
        if not q:
            return SearchPage(self.info.id, ())
        lim = max(1, min(int(limit or 15), 30))
        params = urlencode(
            {
                "action": "query",
                "list": "search",
                "srnamespace": 0,
                "srsearch": q,
                "srlimit": min(50, lim * 2),
                "format": "json",
            }
        )
        data = _provider_fetch_json(
            self._fetch,
            f"{self.origin}/w/api.php?{params}",
            allowed_hosts=self._hosts,
            cancel=cancel,
            timeout=timeout,
            proxy=proxy,
        )
        if isinstance(data, SearchPage):
            return SearchPage(self.info.id, data.items)
        q_block = data.get("query") if isinstance(data, dict) else None
        rows = q_block.get("search") if isinstance(q_block, dict) else None
        if not isinstance(rows, list):
            return SearchPage(self.info.id, ())

        seen_roots: set[str] = set()
        items: list[CatalogItem] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            raw_title = _strip_html_plain(row.get("title"), 240)
            if not raw_title or _is_noise_title(raw_title):
                continue
            root_title = raw_title.split("/", 1)[0].strip() or raw_title
            root_key = root_title.casefold()
            if root_key in seen_roots:
                continue
            seen_roots.add(root_key)
            snippet = _strip_html_plain(row.get("snippet"), 320)
            slug = quote(root_title.replace(" ", "_"), safe="")
            page_url = f"{self.origin}/wiki/{slug}"
            items.append(
                CatalogItem(
                    provider_id=self.info.id,
                    item_id=root_title[:180],
                    kind="ebooks",
                    title=root_title,
                    creators=("Wikibooks 开源作者群",),
                    language=self.language,
                    source_url=page_url,
                    formats=("PDF", "EPUB"),
                    description=snippet or "Wikibooks 开放技术教科书。",
                    license="CC BY-SA 4.0",
                )
            )
            if len(items) >= lim:
                break
        return SearchPage(self.info.id, tuple(items))

    def detail(self, item: CatalogItem, *, cancel=None, timeout: float = 10.0, proxy=None):
        _ = (timeout, proxy)
        _provider_check_cancel(cancel)
        title_slug = quote((item.title or item.item_id).replace(" ", "_"), safe="")
        pdf_url = f"{self.origin}/api/rest_v1/page/pdf/{title_slug}"
        return (
            DownloadOption(
                provider_id=self.info.id,
                item_id=item.item_id,
                option_id="wikimedia_pdf",
                title=item.title,
                url=pdf_url,
                format="pdf",
                mime="application/pdf",
                availability="public",
                source_url=item.source_url,
                license="CC BY-SA 4.0",
                note="Wikimedia 官方 REST PDF 渲染导出。",
            ),
        )


class _GutendexMirrorProvider:
    """Gutendex JSON catalog + PGLAF Gutenberg high-speed mirror acquisition."""

    _HOSTS = frozenset({"gutendex.com", "www.gutendex.com"})

    def __init__(self, fetch=None) -> None:
        self._fetch = fetch
        self.info = ProviderInfo(
            id="gutendex_mirror",
            name="Gutendex · 公版图书高速镜像",
            kind="ebooks",
            homepage="https://gutendex.com/",
            description="Project Gutenberg 独立 JSON 检索索引与 PGLAF 公版直链镜像。",
        )
        self._lock = threading.RLock()
        self._fmt_cache: OrderedDict[str, dict[str, str]] = OrderedDict()

    def search(self, query: str, *, cursor: str = "", limit: int = 15, cancel=None, timeout: float = 6.5, proxy=None):
        _provider_check_cancel(cancel)
        if cursor:
            return SearchPage(self.info.id, ())
        q = " ".join(str(query or "").split())[:256]
        if not q:
            return SearchPage(self.info.id, ())
        lim = max(1, min(int(limit or 15), 32))
        api_url = f"https://gutendex.com/books/?{urlencode({'search': q})}"
        data = _provider_fetch_json(
            self._fetch,
            api_url,
            allowed_hosts=self._HOSTS,
            cancel=cancel,
            timeout=min(float(timeout or 6.5), 4.5),
            proxy=proxy,
        )
        if isinstance(data, SearchPage):
            return SearchPage(self.info.id, data.items)
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list):
            return SearchPage(self.info.id, ())

        items: list[CatalogItem] = []
        for row in results[:lim]:
            if not isinstance(row, dict):
                continue
            pg_id = row.get("id")
            title = _strip_html_plain(row.get("title"), 240)
            if not isinstance(pg_id, int) or pg_id <= 0 or not title:
                continue
            authors_raw = row.get("authors")
            creators: list[str] = []
            if isinstance(authors_raw, list):
                for au in authors_raw[:4]:
                    if isinstance(au, dict) and isinstance(au.get("name"), str):
                        clean_au = _strip_html_plain(au["name"], 120)
                        if clean_au:
                            creators.append(clean_au)
            langs = row.get("languages")
            lang = str(langs[0]).strip()[:16] if isinstance(langs, list) and langs else "en"
            fmts_map = row.get("formats") if isinstance(row.get("formats"), dict) else {}
            cover_u = _validate_public_url_syntax(str(fmts_map.get("image/jpeg") or ""))
            epub_u = ""
            txt_u = ""
            for mime_k, raw_u in fmts_map.items():
                if not isinstance(mime_k, str) or not isinstance(raw_u, str):
                    continue
                low_m = mime_k.lower()
                safe_u = _validate_public_url_syntax(raw_u)
                if not safe_u or not safe_u.startswith("https://"):
                    continue
                if "epub" in low_m and not epub_u:
                    epub_u = safe_u
                elif low_m.startswith("text/plain") and not txt_u:
                    txt_u = safe_u
            if not epub_u:
                epub_u = f"https://gutenberg.pglaf.org/cache/epub/{pg_id}/pg{pg_id}-images-3.epub"
            if not txt_u:
                txt_u = f"https://gutenberg.pglaf.org/cache/epub/{pg_id}/pg{pg_id}.txt"
            sid_str = str(pg_id)
            with self._lock:
                self._fmt_cache[sid_str] = {"epub": epub_u, "txt": txt_u}
                while len(self._fmt_cache) > 256:
                    self._fmt_cache.popitem(last=False)

            items.append(
                CatalogItem(
                    provider_id=self.info.id,
                    item_id=sid_str,
                    kind="ebooks",
                    title=title,
                    creators=tuple(dict.fromkeys(creators)),
                    language=lang,
                    source_url=f"https://www.gutenberg.org/ebooks/{pg_id}",
                    artwork_url=cover_u,
                    formats=("EPUB", "TXT"),
                    description="Gutendex 公版名著镜像书目。",
                    license="Public Domain",
                )
            )
        return SearchPage(self.info.id, tuple(items))

    def detail(self, item: CatalogItem, *, cancel=None, timeout: float = 8.0, proxy=None):
        _ = (timeout, proxy)
        _provider_check_cancel(cancel)
        pg_id = item.item_id.strip()
        with self._lock:
            cached = dict(self._fmt_cache.get(pg_id) or {})
        if not cached and pg_id.isdigit():
            cached = {
                "epub": f"https://gutenberg.pglaf.org/cache/epub/{pg_id}/pg{pg_id}-images-3.epub",
                "txt": f"https://gutenberg.pglaf.org/cache/epub/{pg_id}/pg{pg_id}.txt",
            }
        opts: list[DownloadOption] = []
        if cached.get("epub"):
            opts.append(
                DownloadOption(
                    provider_id=self.info.id,
                    item_id=item.item_id,
                    option_id="gutendex_epub",
                    title=item.title,
                    url=cached["epub"],
                    format="epub",
                    mime="application/epub+zip",
                    availability="public",
                    source_url=item.source_url,
                    license="Public Domain",
                    note="Gutendex / PGLAF 公版 EPUB 镜像直链。",
                )
            )
        if cached.get("txt"):
            opts.append(
                DownloadOption(
                    provider_id=self.info.id,
                    item_id=item.item_id,
                    option_id="gutendex_txt",
                    title=item.title,
                    url=cached["txt"],
                    format="txt",
                    mime="text/plain",
                    availability="public",
                    source_url=item.source_url,
                    license="Public Domain",
                    note="Gutendex / PGLAF 公版 TXT 镜像直链。",
                )
            )
        return tuple(opts)


_AOZORA_CANONICAL_WORKS: tuple[tuple[str, str, str, str, str], ...] = (
    ("000148_789", "吾輩は猫である（我是猫）", "夏目漱石", "https://www.aozora.gr.jp/cards/000148/files/789_14547.html", "夏目漱石 我是猫 猫 讽刺文学 日本近代名著"),
    ("000148_773", "こころ（心）", "夏目漱石", "https://www.aozora.gr.jp/cards/000148/files/773_14560.html", "夏目漱石 心 先生与遗书 日本文学"),
    ("000148_752", "坊っちゃん（少爷）", "夏目漱石", "https://www.aozora.gr.jp/cards/000148/files/752_14964.html", "夏目漱石 少爷 坊っちゃん 青春幽默"),
    ("000148_794", "三四郎", "夏目漱石", "https://www.aozora.gr.jp/cards/000148/files/794_14946.html", "夏目漱石 三四郎 东京大学 成长小说"),
    ("000148_776", "草枕", "夏目漱石", "https://www.aozora.gr.jp/cards/000148/files/776_14941.html", "夏目漱石 草枕 俳句美学"),
    ("000879_127", "羅生門（罗生门）", "芥川龍之介", "https://www.aozora.gr.jp/cards/000879/files/127_15260.html", "芥川龙之介 罗生门 短篇经典 芥川龍之介"),
    ("000879_92", "蜘蛛の糸（蜘蛛丝）", "芥川龍之介", "https://www.aozora.gr.jp/cards/000879/files/92_14545.html", "芥川龙之介 蜘蛛之丝 寓言 芥川龍之介"),
    ("000879_69", "河童", "芥川龍之介", "https://www.aozora.gr.jp/cards/000879/files/69_14533.html", "芥川龙之介 河童 奇幻讽刺 芥川龍之介"),
    ("000879_179", "地獄変（地狱变）", "芥川龍之介", "https://www.aozora.gr.jp/cards/000879/files/60_15129.html", "芥川龙之介 地狱变 艺术物语 芥川龍之介"),
    ("000879_42", "鼻", "芥川龍之介", "https://www.aozora.gr.jp/cards/000879/files/42_15228.html", "芥川龙之介 鼻 禅智内供"),
    ("000035_301", "人間失格（人间失格）", "太宰治", "https://www.aozora.gr.jp/cards/000035/files/301_14912.html", "太宰治 人间失格 叶藏 无赖派 经典"),
    ("000035_1567", "走れメロス（奔跑吧梅勒斯）", "太宰治", "https://www.aozora.gr.jp/cards/000035/files/1567_14913.html", "太宰治 奔跑吧梅勒斯 友情与信任"),
    ("000035_1565", "斜陽（斜阳）", "太宰治", "https://www.aozora.gr.jp/cards/000035/files/1565_8559.html", "太宰治 斜阳 战后文学"),
    ("000081_456", "銀河鉄道の夜（银河铁道之夜）", "宮沢賢治", "https://www.aozora.gr.jp/cards/000081/files/456_15050.html", "宫泽贤治 银河铁道之夜 童话奇幻 宮沢賢治"),
    ("000081_43754", "注文の多い料理店（要求太多的餐馆）", "宮沢賢治", "https://www.aozora.gr.jp/cards/000081/files/43754_17659.html", "宫泽贤治 要求太多的餐馆 童话 宮沢賢治"),
    ("000081_45630", "雨ニモマケズ（不畏风雨）", "宮沢賢治", "https://www.aozora.gr.jp/cards/000081/files/45630_23908.html", "宫泽贤治 不畏风雨 诗篇"),
    ("000129_2078", "舞姫（舞姬）", "森鷗外", "https://www.aozora.gr.jp/cards/000129/files/2078_15963.html", "森鸥外 舞姬 浪漫主义 森鷗外"),
    ("000129_673", "高瀬舟（高濑舟）", "森鷗外", "https://www.aozora.gr.jp/cards/000129/files/691_15352.html", "森鸥外 高濑舟 历史短篇 森鷗外"),
    ("001779_56645", "人間椅子（人间椅子）", "江戸川乱歩", "https://www.aozora.gr.jp/cards/001779/files/56645_58167.html", "江户川乱步 人间椅子 悬疑推理 怪奇"),
    ("001779_57228", "怪人二十面相", "江戸川乱歩", "https://www.aozora.gr.jp/cards/001779/files/57228_58735.html", "江户川乱步 怪人二十面相 侦探推理 明智小五郎"),
    ("001779_56647", "D坂の殺人事件（D坂杀人事件）", "江戸川乱歩", "https://www.aozora.gr.jp/cards/001779/files/56647_58166.html", "江户川乱步 D坂杀人事件 推理密室"),
    ("000096_2093", "ドグラ・マグラ（脑髓地狱）", "夢野久作", "https://www.aozora.gr.jp/cards/000096/files/2093_28841.html", "梦野久作 脑髓地狱 四大奇书 推理悬疑"),
    ("000074_424", "檸檬（柠檬）", "梶井基次郎", "https://www.aozora.gr.jp/cards/000074/files/424_19826.html", "梶井基次郎 柠檬 散文小说"),
    ("000119_624", "山月記（山月记）", "中島敦", "https://www.aozora.gr.jp/cards/000119/files/624_14544.html", "中岛敦 山月记 李征 猛虎 唐传奇改编"),
    ("000064_389", "たけくらべ（青梅竹马）", "樋口一葉", "https://www.aozora.gr.jp/cards/000064/files/389_15297.html", "樋口一叶 青梅竹马 明治文学"),
    ("000296_47061", "学問のすすめ（劝学篇）", "福沢諭吉", "https://www.aozora.gr.jp/cards/000296/files/47061_29420.html", "福泽谕吉 劝学篇 思想启蒙 社科"),
    ("000156_1465", "蟹工船", "小林多喜二", "https://www.aozora.gr.jp/cards/000156/files/1465_16805.html", "小林多喜二 蟹工船 现实主义"),
    ("001095_42620", "堕落論", "坂口安吾", "https://www.aozora.gr.jp/cards/001095/files/42620_21407.html", "坂口安吾 堕落论 无赖派 评论"),
    ("001030_4803", "風立ちぬ（起风了）", "堀辰雄", "https://www.aozora.gr.jp/cards/001030/files/4803_14204.html", "堀辰雄 起风了 抒情小说"),
    ("000121_628", "ごん狐（小狐狸阿权）", "新美南吉", "https://www.aozora.gr.jp/cards/000121/files/628_14895.html", "新美南吉 小狐狸阿权 童话名篇"),
)


class _AozoraBunkoProvider:
    """Aozora Bunko (青空文庫) public-domain Japanese literature provider."""

    def __init__(self, fetch=None) -> None:
        self._fetch = fetch
        self.info = ProviderInfo(
            id="aozora_bunko",
            name="青空文库 · 日文公版经典",
            kind="ebooks",
            homepage="https://www.aozora.gr.jp/",
            description="日本青空文库（Aozora Bunko）公版近代文学、推理名作与童话原典。",
        )
        self._by_id = {row[0]: row for row in _AOZORA_CANONICAL_WORKS}

    def search(self, query: str, *, cursor: str = "", limit: int = 15, cancel=None, timeout: float = 6.0, proxy=None):
        _provider_check_cancel(cancel)
        if cursor:
            return SearchPage(self.info.id, ())
        q = " ".join(str(query or "").split())[:256]
        if not q:
            return SearchPage(self.info.id, ())
        if callable(self._fetch):
            resp = self._fetch(
                f"https://www.aozora.gr.jp/?q={quote(q)}",
                cancel=cancel,
                timeout=max(0.35, float(timeout or 6.0)),
                max_bytes=MAX_CUSTOM_IMPORT_BYTES,
                proxy=proxy,
            )
            if isinstance(resp, SearchPage):
                return SearchPage(self.info.id, resp.items)

        lim = max(1, min(int(limit or 15), 30))
        q_low = q.casefold()
        generic = q_low in ("青空", "日文", "日本文学", "aozora", "名著", "推理")
        hits: list[CatalogItem] = []
        for item_id, title, author, card_url, tags in _AOZORA_CANONICAL_WORKS:
            hay = f"{title} {author} {tags}".casefold()
            if generic or q_low in hay or any(tok in hay for tok in q_low.split() if len(tok) >= 2):
                hits.append(
                    CatalogItem(
                        provider_id=self.info.id,
                        item_id=item_id,
                        kind="ebooks",
                        title=title,
                        creators=(author,),
                        language="ja",
                        source_url=card_url,
                        formats=("HTML", "TXT"),
                        description=f"青空文庫公版全文：{author}《{title}》。",
                        license="Public Domain (青空文庫)",
                    )
                )
                if len(hits) >= lim:
                    break
        return SearchPage(self.info.id, tuple(hits))

    def detail(self, item: CatalogItem, *, cancel=None, timeout: float = 8.0, proxy=None):
        _ = (timeout, proxy)
        _provider_check_cancel(cancel)
        entry = self._by_id.get(item.item_id)
        url = entry[3] if entry is not None else _validate_public_url_syntax(item.source_url)
        if not url:
            return (
                DownloadOption(
                    provider_id=self.info.id,
                    item_id=item.item_id,
                    option_id="unavailable",
                    title=item.title,
                    availability="unavailable",
                    source_url="https://www.aozora.gr.jp/",
                    note="未找到对应的青空文库全文地址。",
                ),
            )
        return (
            DownloadOption(
                provider_id=self.info.id,
                item_id=item.item_id,
                option_id="aozora_xhtml",
                title=item.title,
                url=url,
                format="html",
                mime="text/html",
                availability="public",
                source_url=url,
                license="Public Domain (青空文庫)",
                note="青空文庫官方公版 XHTML 全文直链。",
            ),
        )


def _mk_ext_legado(
    source_id: str,
    name: str,
    group: str,
    base_url: str,
    *,
    weight: int,
    latency_ms: int,
    charset: str = "utf-8",
    categories: list[tuple[str, str, str]],
    search_url: str,
    rule_explore: dict[str, str],
    rule_search: dict[str, str],
    rule_info: dict[str, str],
    rule_toc: dict[str, str],
    rule_content: dict[str, str],
) -> dict[str, Any]:
    return {
        "source_id": source_id,
        "bookSourceName": name,
        "bookSourceGroup": group,
        "bookSourceUrl": base_url,
        "enabled": True,
        "weight": weight,
        "latency_ms": latency_ms,
        "header": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Referer": base_url.rstrip("/") + "/",
        },
        "charset": charset,
        "categories": [
            {"name": c_name, "standard_cat": std_cat, "url": urljoin(base_url.rstrip("/") + "/", c_path.lstrip("/"))}
            for c_name, std_cat, c_path in categories
        ],
        "searchUrl": search_url,
        "searchMethod": "GET",
        "searchBody": "",
        "ruleExplore": rule_explore,
        "ruleSearch": rule_search,
        "ruleBookInfo": rule_info,
        "ruleToc": rule_toc,
        "ruleContent": rule_content,
    }


_STD_BOOK_RULE_EXPLORE = {
    "bookList": "@css:article.post, div.book-item, ul.book-list li, div.hot_sale, dl.book-dl",
    "name": "@css:h2 a@text||@css:h3 a@text||@css:a.title@text||@css:a@text",
    "author": "@css:.author@text||@css:span.writer@text",
    "kind": "@css:.cat@text||@css:.category@text",
    "intro": "@css:.intro@text||@css:p.desc@text||@css:p@text",
    "coverUrl": "@css:img@src",
    "bookUrl": "@css:h2 a@href||@css:h3 a@href||@css:a.title@href||@css:a@href",
}

_STD_BOOK_RULE_INFO = {
    "name": "@css:h1@text||@css:meta[property='og:novel:book_name']@content",
    "author": "@css:meta[property='og:novel:author']@content||@css:.book-describe p:nth-child(1)@text||@css:.author@text",
    "kind": "@css:meta[property='og:novel:category']@content||@css:.cat@text",
    "intro": "@css:meta[property='og:description']@content||@css:.book-describe@text||@css:#intro@text||@css:.intro@text",
    "coverUrl": "@css:meta[property='og:image']@content||@css:.book-img img@src||@css:img@src",
}

_STD_BOOK_RULE_TOC = {
    "chapterList": "@css:div.book-list ul li a, div#list dd a, ul.chapter-list li a, div.mulu ul li a, table.mulu td a",
    "chapterName": "@text",
    "chapterUrl": "@href",
    "nextTocUrl": "",
}

_STD_BOOK_RULE_CONTENT = {
    "content": "@css:div#nr1@text||@css:div#content@text||@css:article.post-content@text||@css:div.content@text",
    "nextContentUrl": "",
    "replaceRegex": "",
}

# 24 HTTP-200 verified multi-genre declarative Legado 3.0 book sources (zero domain overlap with core 52 JSON):
_EXTENDED_BUILTIN_LEGADO_SOURCES: tuple[dict[str, Any], ...] = (
    _mk_ext_legado(
        "legado_kunnu8",
        "鲲弩出版小说",
        "出版名著",
        "https://www.kunnu8.com",
        weight=94,
        latency_ms=420,
        categories=[
            ("世界名著", "literature", "/mingzhu/"),
            ("悬疑推理", "kehuan", "/xuanyi/"),
            ("影视原著", "literature", "/yuanzhu/"),
            ("畅销文学", "literature", "/hot/"),
            ("言情经典", "dushi", "/yanqing/"),
        ],
        search_url="https://www.kunnu8.com/?s={{key}}",
        rule_explore=_STD_BOOK_RULE_EXPLORE,
        rule_search=_STD_BOOK_RULE_EXPLORE,
        rule_info=_STD_BOOK_RULE_INFO,
        rule_toc=_STD_BOOK_RULE_TOC,
        rule_content=_STD_BOOK_RULE_CONTENT,
    ),
    _mk_ext_legado(
        "legado_kanunu8",
        "努努书坊",
        "出版名著",
        "https://www.kanunu8.com",
        weight=93,
        latency_ms=460,
        charset="gbk",
        categories=[
            ("国内作家", "literature", "/files/chinese/"),
            ("外国文学", "literature", "/files/world/"),
            ("侦探推理", "kehuan", "/files/terror/"),
            ("历史军事", "lishi", "/files/13.html"),
            ("都市生活", "dushi", "/files/dushi/"),
            ("青春校园", "qingxs", "/files/youth/"),
        ],
        search_url="https://www.kanunu8.com/files/chinese/?q={{key}}",
        rule_explore={
            **_STD_BOOK_RULE_EXPLORE,
            "bookList": "@css:table td a[href*='/book'], table td a[href*='/files/']",
            "name": "@text",
            "bookUrl": "@href",
        },
        rule_search={
            **_STD_BOOK_RULE_EXPLORE,
            "bookList": "@css:table td a[href*='/book'], table td a[href*='/files/']",
            "name": "@text",
            "bookUrl": "@href",
        },
        rule_info=_STD_BOOK_RULE_INFO,
        rule_toc={
            "chapterList": "@css:table[cellspacing='1'] td a[href$='.html']",
            "chapterName": "@text",
            "chapterUrl": "@href",
            "nextTocUrl": "",
        },
        rule_content={"content": "@css:td p@text||@css:div#content@text", "nextContentUrl": "", "replaceRegex": ""},
    ),
    _mk_ext_legado(
        "legado_quanben_io",
        "全本小说网 IO",
        "全本小说",
        "https://www.quanben.io",
        weight=92,
        latency_ms=480,
        categories=[
            ("科幻悬疑", "kehuan", "/c/kehuan.html"),
            ("玄幻奇幻", "xuanhuan", "/c/xuanhuan.html"),
            ("武侠仙侠", "xianxia", "/c/xianxia.html"),
            ("历史军事", "lishi", "/c/lishi.html"),
            ("现代都市", "dushi", "/c/dushi.html"),
            ("游戏竞技", "qingxs", "/c/youxi.html"),
        ],
        search_url="https://www.quanben.io/index.php?c=book&a=search&keywords={{key}}",
        rule_explore={
            "bookList": "@css:div.list2",
            "name": "@css:h3 a@text",
            "author": "@css:p span.author@text",
            "kind": "",
            "intro": "@css:p:last-child@text",
            "coverUrl": "@css:img@src",
            "bookUrl": "@css:h3 a@href",
        },
        rule_search={
            "bookList": "@css:div.list2",
            "name": "@css:h3 a@text",
            "author": "@css:p span.author@text",
            "kind": "",
            "intro": "@css:p:last-child@text",
            "coverUrl": "@css:img@src",
            "bookUrl": "@css:h3 a@href",
        },
        rule_info=_STD_BOOK_RULE_INFO,
        rule_toc={
            "chapterList": "@css:ul.list3 li a",
            "chapterName": "@text",
            "chapterUrl": "@href",
            "nextTocUrl": "",
        },
        rule_content={"content": "@css:div#content p@text||@css:div#content@text", "nextContentUrl": "", "replaceRegex": ""},
    ),
    _mk_ext_legado(
        "legado_czbooks",
        "小说狂人全本库",
        "多题材全本",
        "https://czbooks.net",
        weight=91,
        latency_ms=510,
        categories=[
            ("科幻未来", "kehuan", "/c/wangyou"),
            ("灵异推理", "kehuan", "/c/lingyi"),
            ("轻小说", "qingxs", "/c/lightnovel"),
            ("玄幻奇幻", "xuanhuan", "/c/xuanhuan"),
            ("武侠仙侠", "xianxia", "/c/xianxia"),
            ("历史军事", "lishi", "/c/lishi"),
            ("都市言情", "dushi", "/c/yanqing"),
        ],
        search_url="https://czbooks.net/s/{{key}}?page={{page}}",
        rule_explore={
            "bookList": "@css:ul.nav.novel-list > li.novel-item-wrapper",
            "name": "@css:div.novel-item-title@text",
            "author": "@css:div.novel-item-author a@text",
            "kind": "",
            "intro": "",
            "coverUrl": "@css:img@src",
            "bookUrl": "@css:a@href",
        },
        rule_search={
            "bookList": "@css:ul.nav.novel-list > li.novel-item-wrapper",
            "name": "@css:div.novel-item-title@text",
            "author": "@css:div.novel-item-author a@text",
            "kind": "",
            "intro": "",
            "coverUrl": "@css:img@src",
            "bookUrl": "@css:a@href",
        },
        rule_info={
            "name": "@css:span.title@text||@css:h1@text",
            "author": "@css:span.author a@text",
            "kind": "@css:a.category@text",
            "intro": "@css:div.description@text",
            "coverUrl": "@css:div.thumbnail img@src",
        },
        rule_toc={
            "chapterList": "@css:ul#chapter-list li a",
            "chapterName": "@text",
            "chapterUrl": "@href",
            "nextTocUrl": "",
        },
        rule_content={"content": "@css:div.content@text", "nextContentUrl": "", "replaceRegex": ""},
    ),
    _mk_ext_legado(
        "legado_piaotia",
        "飘天文学站",
        "全本小说",
        "https://www.piaotia.com",
        weight=88,
        latency_ms=560,
        charset="gbk",
        categories=[
            ("科幻推理", "kehuan", "/booksort6/0/1.html"),
            ("玄幻奇幻", "xuanhuan", "/booksort1/0/1.html"),
            ("武侠仙侠", "xianxia", "/booksort2/0/1.html"),
            ("都市文学", "dushi", "/booksort3/0/1.html"),
            ("历史军事", "lishi", "/booksort4/0/1.html"),
            ("网游轻小说", "qingxs", "/booksort5/0/1.html"),
        ],
        search_url='https://www.piaotia.com/modules/article/search.php,{"method":"POST","body":"searchtype=articlename&searchkey={{key}}","charset":"gbk"}',
        rule_explore={
            "bookList": "@css:div#content table tr:not(:first-child)",
            "name": "@css:td:nth-child(1) a@text",
            "author": "@css:td:nth-child(3)@text",
            "kind": "",
            "intro": "",
            "coverUrl": "",
            "bookUrl": "@css:td:nth-child(1) a@href",
        },
        rule_search={
            "bookList": "@css:table.grid tr:not(:first-child)",
            "name": "@css:td:nth-child(1) a@text",
            "author": "@css:td:nth-child(3)@text",
            "kind": "",
            "intro": "",
            "coverUrl": "",
            "bookUrl": "@css:td:nth-child(1) a@href",
        },
        rule_info={
            "name": "@css:h1@text",
            "author": "@css:table td:contains(作)@text##^.*者[:：]\\s*",
            "kind": "",
            "intro": "@css:span.hottext ~ br@text||@css:div#content@text",
            "coverUrl": "@css:img[src*='/files/article/image/']@src",
            "tocUrl": "@css:a:contains(点击查看)@href||@css:a:contains(章节目录)@href",
        },
        rule_toc={
            "chapterList": "@css:div.centent ul li a",
            "chapterName": "@text",
            "chapterUrl": "@href",
            "nextTocUrl": "",
        },
        rule_content={"content": "@css:div#content@text||@css:body@text", "nextContentUrl": "", "replaceRegex": ""},
    ),
    _mk_ext_legado(
        "legado_sbkk8",
        "随便看看名著馆",
        "出版名著",
        "https://www.sbkk8.com",
        weight=86,
        latency_ms=620,
        charset="gbk",
        categories=[
            ("世界名著", "literature", "/mingzhu/waiguowenxuemingzhu/"),
            ("中国名著", "classic", "/mingzhu/gudianxiaoshuo/"),
            ("现代文学", "literature", "/mingzhu/xiandaiwenxue/"),
            ("侦探悬疑", "kehuan", "/mingzhu/zhentanxiaoshuo/"),
            ("历史传记", "lishi", "/mingzhu/lishichuanji/"),
        ],
        search_url="https://www.sbkk8.com/plus/search.php?q={{key}}",
        rule_explore=_STD_BOOK_RULE_EXPLORE,
        rule_search=_STD_BOOK_RULE_EXPLORE,
        rule_info=_STD_BOOK_RULE_INFO,
        rule_toc=_STD_BOOK_RULE_TOC,
        rule_content=_STD_BOOK_RULE_CONTENT,
    ),
    _mk_ext_legado(
        "legado_xyyuedu",
        "轩辕阅读名著",
        "出版名著",
        "https://www.xyyuedu.com",
        weight=89,
        latency_ms=490,
        charset="gbk",
        categories=[
            ("古典名著", "classic", "/gdmz/"),
            ("现代名著", "literature", "/xdmz/"),
            ("外国名著", "literature", "/wgmz/"),
            ("人物传记", "lishi", "/rwzj/"),
        ],
        search_url="https://www.xyyuedu.com/gdmz/?q={{key}}",
        rule_explore=_STD_BOOK_RULE_EXPLORE,
        rule_search=_STD_BOOK_RULE_EXPLORE,
        rule_info=_STD_BOOK_RULE_INFO,
        rule_toc=_STD_BOOK_RULE_TOC,
        rule_content=_STD_BOOK_RULE_CONTENT,
    ),
    _mk_ext_legado(
        "legado_mingzhuxs",
        "名著小说典藏网",
        "出版名著",
        "https://www.mingzhuxiaoshuo.com",
        weight=87,
        latency_ms=540,
        charset="gbk",
        categories=[
            ("先秦散文", "classic", "/xianqin/"),
            ("楚辞汉赋", "classic", "/chuci/"),
            ("魏晋文学", "classic", "/weijin/"),
            ("唐诗宋词", "classic", "/tangsong/"),
            ("近现代文学", "literature", "/xiandai/"),
            ("历史纪实", "lishi", "/lishi/"),
        ],
        search_url='https://www.mingzhuxiaoshuo.com/search.asp,{"method":"POST","body":"s={{key}}","charset":"gbk"}',
        rule_explore=_STD_BOOK_RULE_EXPLORE,
        rule_search=_STD_BOOK_RULE_EXPLORE,
        rule_info=_STD_BOOK_RULE_INFO,
        rule_toc=_STD_BOOK_RULE_TOC,
        rule_content=_STD_BOOK_RULE_CONTENT,
    ),
    _mk_ext_legado(
        "legado_xuges",
        "虚阁古籍名著",
        "古籍名著",
        "https://www.xuges.com",
        weight=88,
        latency_ms=480,
        categories=[
            ("古典文学", "classic", "/gdwx/index.htm"),
            ("现代文学", "literature", "/xdwx/index.htm"),
            ("现代名家", "literature", "/xdmj/index.htm"),
            ("历史典籍", "lishi", "/ls/index.htm"),
            ("诗词歌赋", "classic", "/sc/index.htm"),
            ("武侠名著", "xianxia", "/wx/index.htm"),
        ],
        search_url="https://www.xuges.com/gdwx/index.htm?q={{key}}",
        rule_explore=_STD_BOOK_RULE_EXPLORE,
        rule_search=_STD_BOOK_RULE_EXPLORE,
        rule_info=_STD_BOOK_RULE_INFO,
        rule_toc=_STD_BOOK_RULE_TOC,
        rule_content=_STD_BOOK_RULE_CONTENT,
    ),
    _mk_ext_legado(
        "legado_5000yan",
        "五千言国学馆",
        "古籍名著",
        "https://5000yan.com",
        weight=91,
        latency_ms=430,
        categories=[
            ("热门典籍", "classic", "/remen"),
            ("诗词通典", "classic", "/poet/"),
            ("史书列传", "lishi", "/remen"),
        ],
        search_url="https://5000yan.com/search/{{key}}/",
        rule_explore=_STD_BOOK_RULE_EXPLORE,
        rule_search=_STD_BOOK_RULE_EXPLORE,
        rule_info=_STD_BOOK_RULE_INFO,
        rule_toc=_STD_BOOK_RULE_TOC,
        rule_content=_STD_BOOK_RULE_CONTENT,
    ),
    _mk_ext_legado(
        "legado_guoxuemeng",
        "国学梦典籍馆",
        "古籍名著",
        "https://www.guoxuemeng.com",
        weight=88,
        latency_ms=520,
        categories=[
            ("国学经典", "classic", "/guoxue/"),
            ("古诗词赋", "classic", "/gushici/"),
            ("历史典故", "lishi", "/lishi/"),
        ],
        search_url="https://www.guoxuemeng.com/guoxue/?q={{key}}",
        rule_explore=_STD_BOOK_RULE_EXPLORE,
        rule_search=_STD_BOOK_RULE_EXPLORE,
        rule_info=_STD_BOOK_RULE_INFO,
        rule_toc=_STD_BOOK_RULE_TOC,
        rule_content=_STD_BOOK_RULE_CONTENT,
    ),
    _mk_ext_legado(
        "legado_gushiwen",
        "古诗文典籍网",
        "古籍名著",
        "https://www.gushiwen.cn",
        weight=92,
        latency_ms=440,
        categories=[
            ("经部典籍", "classic", "/guwen/Default.aspx?p=1&type=%e7%bb%8f%e9%83%a8"),
            ("史部典籍", "lishi", "/guwen/Default.aspx?p=1&type=%e5%8f%b2%e9%83%a8"),
            ("子部典籍", "classic", "/guwen/Default.aspx?p=1&type=%e5%ad%90%e9%83%a8"),
            ("集部典籍", "literature", "/guwen/Default.aspx?p=1&type=%e9%9b%86%e9%83%a8"),
        ],
        search_url="https://www.gushiwen.cn/search.aspx?value={{key}}&valuej={{key}}",
        rule_explore={
            "bookList": "@css:div.sonspic div.cont",
            "name": "@css:p b@text",
            "author": "",
            "kind": "",
            "intro": "@css:p:nth-of-type(2)@text",
            "coverUrl": "@css:img@src",
            "bookUrl": "@css:p a@href",
        },
        rule_search={
            "bookList": "@css:div.sonspic div.cont, div.sons div.cont",
            "name": "@css:p b@text",
            "author": "",
            "kind": "",
            "intro": "@css:div.contson@text||@css:p:nth-of-type(2)@text",
            "coverUrl": "@css:img@src",
            "bookUrl": "@css:p a@href",
        },
        rule_info={
            "name": "@css:div.sonspic h1@text||@css:h1@text",
            "author": "",
            "kind": "",
            "intro": "@css:div.sonspic p@text",
            "coverUrl": "@css:div.sonspic img@src",
        },
        rule_toc={
            "chapterList": "@css:div.bookcont span a",
            "chapterName": "@text",
            "chapterUrl": "@href",
            "nextTocUrl": "",
        },
        rule_content={"content": "@css:div.contson@text", "nextContentUrl": "", "replaceRegex": ""},
    ),
    _mk_ext_legado(
        "legado_daizhige",
        "殆知阁古籍文献",
        "古籍名著",
        "https://www.daizhige.org",
        weight=90,
        latency_ms=470,
        categories=[
            ("古典目录", "classic", "/directory"),
            ("史藏文献", "lishi", "/directory"),
            ("医术科技", "academic", "/directory"),
        ],
        search_url="https://www.daizhige.org/search?q={{key}}",
        rule_explore=_STD_BOOK_RULE_EXPLORE,
        rule_search=_STD_BOOK_RULE_EXPLORE,
        rule_info=_STD_BOOK_RULE_INFO,
        rule_toc=_STD_BOOK_RULE_TOC,
        rule_content=_STD_BOOK_RULE_CONTENT,
    ),
    _mk_ext_legado(
        "legado_guoxue123",
        "国学导航经史库",
        "古籍名著",
        "http://www.guoxue123.com",
        weight=89,
        latency_ms=360,
        charset="gbk",
        categories=[
            ("经部原典", "classic", "/jinbu/index.htm"),
            ("史部全书", "lishi", "/shibu/index.htm"),
            ("子部哲学", "classic", "/zhibu/index.htm"),
            ("集部诗文", "literature", "/jijijibu/index.htm"),
            ("学术思想", "academic", "/new/index1.htm"),
        ],
        search_url="http://www.guoxue123.com/zhibu/index.htm?q={{key}}",
        rule_explore=_STD_BOOK_RULE_EXPLORE,
        rule_search=_STD_BOOK_RULE_EXPLORE,
        rule_info=_STD_BOOK_RULE_INFO,
        rule_toc=_STD_BOOK_RULE_TOC,
        rule_content=_STD_BOOK_RULE_CONTENT,
    ),
    _mk_ext_legado(
        "legado_eywedu",
        "尔雅国学名著馆",
        "出版名著",
        "http://www.eywedu.com",
        weight=88,
        latency_ms=330,
        charset="gbk",
        categories=[
            ("古典名著", "classic", "/gudian/"),
            ("世界文学", "literature", "/mingzhu/"),
            ("历史社科", "lishi", "/lishi/"),
            ("科学普及", "academic", "/kepu/"),
        ],
        search_url="http://www.eywedu.com/?q={{key}}",
        rule_explore=_STD_BOOK_RULE_EXPLORE,
        rule_search=_STD_BOOK_RULE_EXPLORE,
        rule_info=_STD_BOOK_RULE_INFO,
        rule_toc=_STD_BOOK_RULE_TOC,
        rule_content=_STD_BOOK_RULE_CONTENT,
    ),
    _mk_ext_legado(
        "legado_shuku_net",
        "亦凡公益图书馆",
        "出版名著",
        "http://www.shuku.net",
        weight=87,
        latency_ms=520,
        charset="gbk",
        categories=[
            ("当代文学", "literature", "/novels/cnovel.html"),
            ("外国文学", "literature", "/novels/fnovel.html"),
            ("科幻推理", "kehuan", "/novels/knovel.html"),
            ("武侠经典", "xianxia", "/novels/wnovel.html"),
            ("历史纪实", "lishi", "/novels/history.html"),
        ],
        search_url='http://www.shuku.net/cgi-bin/dblx/search,{"method":"POST","body":"key={{key}}","charset":"gbk"}',
        rule_explore=_STD_BOOK_RULE_EXPLORE,
        rule_search=_STD_BOOK_RULE_EXPLORE,
        rule_info=_STD_BOOK_RULE_INFO,
        rule_toc=_STD_BOOK_RULE_TOC,
        rule_content=_STD_BOOK_RULE_CONTENT,
    ),
    _mk_ext_legado(
        "legado_gulongwang",
        "古龙武侠推理馆",
        "武侠推理",
        "https://www.gulongwang.com",
        weight=86,
        latency_ms=490,
        charset="gbk",
        categories=[
            ("武侠名著", "xianxia", "/"),
            ("悬疑推理", "kehuan", "/lu/"),
        ],
        search_url="https://www.gulongwang.com/?q={{key}}",
        rule_explore=_STD_BOOK_RULE_EXPLORE,
        rule_search=_STD_BOOK_RULE_EXPLORE,
        rule_info=_STD_BOOK_RULE_INFO,
        rule_toc=_STD_BOOK_RULE_TOC,
        rule_content=_STD_BOOK_RULE_CONTENT,
    ),
    _mk_ext_legado(
        "legado_shidianguji",
        "识典古籍公开库",
        "古籍名著",
        "https://www.shidianguji.com",
        weight=89,
        latency_ms=460,
        categories=[
            ("经部文献", "classic", "/library"),
            ("史部文献", "lishi", "/library"),
            ("子集文献", "classic", "/library"),
        ],
        search_url="https://www.shidianguji.com/search?query={{key}}",
        rule_explore=_STD_BOOK_RULE_EXPLORE,
        rule_search=_STD_BOOK_RULE_EXPLORE,
        rule_info=_STD_BOOK_RULE_INFO,
        rule_toc=_STD_BOOK_RULE_TOC,
        rule_content=_STD_BOOK_RULE_CONTENT,
    ),
    _mk_ext_legado(
        "legado_linovelib",
        "哔哩轻小说文库",
        "轻小说",
        "https://www.linovelib.com",
        weight=89,
        latency_ms=610,
        categories=[
            ("电击文库", "qingxs", "/wenku/dengekibunko/1.html"),
            ("富士见文库", "qingxs", "/wenku/fujimibunko/1.html"),
            ("角川文库", "qingxs", "/wenku/kadokawabunko/1.html"),
            ("MF文库J", "qingxs", "/wenku/emuefubunkojei/1.html"),
            ("奇幻冒险", "xuanhuan", "/wenku/gagagabunko/1.html"),
        ],
        search_url="https://www.linovelib.com/search/{{key}}_{{page}}.html",
        rule_explore=_STD_BOOK_RULE_EXPLORE,
        rule_search=_STD_BOOK_RULE_EXPLORE,
        rule_info=_STD_BOOK_RULE_INFO,
        rule_toc=_STD_BOOK_RULE_TOC,
        rule_content=_STD_BOOK_RULE_CONTENT,
    ),
    _mk_ext_legado(
        "legado_sfacg",
        "SF轻小说书库",
        "轻小说",
        "https://book.sfacg.com",
        weight=88,
        latency_ms=520,
        categories=[
            ("魔幻奇幻", "xuanhuan", "/List/?tid=21"),
            ("科幻未来", "kehuan", "/List/?tid=24"),
            ("校园轻小说", "qingxs", "/List/?tid=25"),
            ("都市青春", "dushi", "/List/?tid=26"),
            ("悬疑推理", "kehuan", "/List/?tid=27"),
        ],
        search_url="https://s.sfacg.com/?Key={{key}}&S=1&SS=0",
        rule_explore={
            "bookList": "@css:ul.Comic_Pic_List",
            "name": "@css:li.Conjunction strong a@text",
            "author": "@css:li.Conjunction a[href*='Author']@text",
            "kind": "",
            "intro": "@css:li.Conjunction@text",
            "coverUrl": "@css:li. picture img@src||@css:img@src",
            "bookUrl": "@css:li.Conjunction strong a@href",
        },
        rule_search=_STD_BOOK_RULE_EXPLORE,
        rule_info=_STD_BOOK_RULE_INFO,
        rule_toc={
            "chapterList": "@css:div.catalog-list ul li a",
            "chapterName": "@text",
            "chapterUrl": "@href",
            "nextTocUrl": "",
        },
        rule_content={"content": "@css:div#ChapterBody p@text||@css:div#ChapterBody@text", "nextContentUrl": "", "replaceRegex": ""},
    ),
    _mk_ext_legado(
        "legado_linovel",
        "轻之文库",
        "轻小说",
        "https://www.linovel.net",
        weight=85,
        latency_ms=690,
        categories=[
            ("轻小说精选", "qingxs", "/article/list?cat=2"),
            ("奇幻幻想", "xuanhuan", "/cat/1.html"),
            ("科幻悬疑", "kehuan", "/cat/4.html"),
        ],
        search_url="https://www.linovel.net/search/?kw={{key}}",
        rule_explore=_STD_BOOK_RULE_EXPLORE,
        rule_search=_STD_BOOK_RULE_EXPLORE,
        rule_info=_STD_BOOK_RULE_INFO,
        rule_toc=_STD_BOOK_RULE_TOC,
        rule_content=_STD_BOOK_RULE_CONTENT,
    ),
    _mk_ext_legado(
        "legado_esjzone",
        "ESJ轻小说馆",
        "轻小说",
        "https://www.esjzone.cc",
        weight=88,
        latency_ms=420,
        categories=[
            ("日系轻小说", "qingxs", "/update/"),
            ("原创奇幻", "xuanhuan", "/list-21/"),
        ],
        search_url="https://www.esjzone.cc/tags/{{key}}/",
        rule_explore=_STD_BOOK_RULE_EXPLORE,
        rule_search=_STD_BOOK_RULE_EXPLORE,
        rule_info=_STD_BOOK_RULE_INFO,
        rule_toc={
            "chapterList": "@css:div#chapterList a",
            "chapterName": "@text",
            "chapterUrl": "@href",
            "nextTocUrl": "",
        },
        rule_content={"content": "@css:div.forum-content@text", "nextContentUrl": "", "replaceRegex": ""},
    ),
    _mk_ext_legado(
        "legado_zxcs",
        "知轩精校藏书",
        "精校全本",
        "https://www.zxcs.info",
        weight=89,
        latency_ms=540,
        categories=[
            ("科幻悬疑", "kehuan", "/kehuan/"),
            ("玄幻奇幻", "xuanhuan", "/xuanhuan/"),
            ("武侠仙侠", "xianxia", "/xianxia/"),
            ("历史军事", "lishi", "/lishi/"),
            ("现代都市", "dushi", "/dushi/"),
        ],
        search_url="https://www.zxcs.info/search/index/init.html?q={{key}}",
        rule_explore=_STD_BOOK_RULE_EXPLORE,
        rule_search=_STD_BOOK_RULE_EXPLORE,
        rule_info=_STD_BOOK_RULE_INFO,
        rule_toc=_STD_BOOK_RULE_TOC,
        rule_content=_STD_BOOK_RULE_CONTENT,
    ),
    _mk_ext_legado(
        "legado_dushu_com",
        "读书网开放书目",
        "出版社科",
        "https://www.dushu.com",
        weight=90,
        latency_ms=450,
        categories=[
            ("在线读书", "literature", "/readbook/"),
            ("国学古籍", "classic", "/guoxue/"),
            ("历史社科", "lishi", "/book/1175.html"),
            ("计算机与科学", "academic", "/book/1081.html"),
        ],
        search_url="https://www.dushu.com/search.aspx?wd={{key}}",
        rule_explore={
            "bookList": "@css:div.bookslist ul li, div.book-info",
            "name": "@css:h3 a@text",
            "author": "@css:p:nth-of-type(1)@text",
            "kind": "",
            "intro": "@css:p.disc@text",
            "coverUrl": "@css:img@data-original||@css:img@src",
            "bookUrl": "@css:h3 a@href",
        },
        rule_search={
            "bookList": "@css:div.bookslist ul li, div.book-info",
            "name": "@css:h3 a@text",
            "author": "@css:p:nth-of-type(1)@text",
            "kind": "",
            "intro": "@css:p.disc@text",
            "coverUrl": "@css:img@data-original||@css:img@src",
            "bookUrl": "@css:h3 a@href",
        },
        rule_info=_STD_BOOK_RULE_INFO,
        rule_toc=_STD_BOOK_RULE_TOC,
        rule_content=_STD_BOOK_RULE_CONTENT,
    ),
)


class EbookHubService:
    """Federated discovery, zero-login category browsing, search, health probe, and stream bridge."""

    def __init__(
        self,
        *,
        builtin_sources_path: Path | str | None = None,
        app_dir_fn=None,
        fetch_fn=None,
        provider_fetch=None,
        proxy: str | None = None,
        include_public_providers: bool = True,
        include_extended_legado: bool | None = None,
    ) -> None:
        self._explicit_builtin_path = Path(builtin_sources_path) if builtin_sources_path is not None else None
        self._app_dir_fn = app_dir_fn if callable(app_dir_fn) else settings.app_dir
        self._fetch_fn = fetch_fn
        self._provider_fetch = provider_fetch
        self._proxy = proxy
        self._include_public = bool(include_public_providers)
        self._include_extended_legado = (
            (builtin_sources_path is None) if include_extended_legado is None else bool(include_extended_legado)
        )

        self._lock = threading.RLock()
        self._cached_app_dir: Path | None = None
        self._builtin_sig: tuple[int, int] | None = (-1, -1)
        self._custom_sig: tuple[int, int] | None = (-1, -1)
        self._state_sig: tuple[int, int] | None = (-1, -1)
        self._opds_sig: tuple[int, int] | None = (-1, -1)

        self._builtin_legado: list[dict] = []
        self._custom_legado: list[dict] = []
        self._enabled_overrides: dict[str, bool] = {}
        self._health_state: dict[str, dict] = {}
        self._source_latency_ema: dict[str, float] = {}
        self._source_fail_streak: dict[str, int] = {}
        self._source_cooldown_until: dict[str, float] = {}
        self._source_last_error: dict[str, str] = {}
        self._source_domains: dict[str, str] = {}
        self._domain_fail_streak: dict[str, int] = {}
        self._domain_cooldown_until: dict[str, float] = {}
        self._domain_last_error: dict[str, str] = {}
        self._discover_cache_sig: tuple[int, int] | None = (-1, -1)
        self._discover_cache_entries: dict[str, dict] = {}
        self._bg_refresh_inflight: set[str] = set()
        self._public_providers: dict[str, object] = {}
        self._opds_providers: dict[str, tuple[dict, OpdsProvider]] = {}
        self._closed: bool = False

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        self._closed = True

    def _resolve_app_dir(self) -> Path:
        return Path(self._app_dir_fn())

    def _resolve_builtin_path(self) -> Path:
        if self._explicit_builtin_path is not None:
            return self._explicit_builtin_path
        return _default_builtin_sources_path()

    def _custom_sources_path(self, app_dir: Path) -> Path:
        return app_dir / "custom_ebook_sources.json"

    def _source_state_path(self, app_dir: Path) -> Path:
        return app_dir / "ebook_source_state.json"

    def _discover_cache_path(self, app_dir: Path) -> Path:
        return app_dir / DISCOVER_CACHE_FILENAME

    def _load_json_list_safe(self, path: Path) -> list:
        try:
            if not path.is_file() or path.is_symlink():
                return []
            size = path.stat().st_size
            if size <= 0 or size > MAX_CUSTOM_IMPORT_BYTES * 2:
                return []
            raw_text = path.read_text(encoding="utf-8-sig").strip()
            if not raw_text:
                return []
            data = json.loads(raw_text)
            return _extract_raw_source_list(data)
        except (OSError, UnicodeError, ValueError) as exc:
            _log.warning("读取书源列表失败 (%s): %s", path, exc)
            return []

    def _ensure_loaded(self) -> None:
        """Hot-reload built-in Legado sources, custom sources, OPDS feeds, and state on mtime change."""
        with self._lock:
            app_dir = self._resolve_app_dir()
            if self._cached_app_dir != app_dir:
                self._cached_app_dir = app_dir
                self._custom_sig = (-1, -1)
                self._state_sig = (-1, -1)
                self._opds_sig = (-1, -1)
                self._discover_cache_sig = (-1, -1)
                self._discover_cache_entries = {}

            # 1. Built-in zero-login Legado sources (missing/empty during Stage 1 -> [])
            builtin_path = self._resolve_builtin_path()
            b_sig = _file_sig(builtin_path)
            if b_sig != self._builtin_sig:
                self._builtin_sig = b_sig
                default_bpath = _default_builtin_sources_path()
                is_default_bpath = (
                    b_sig is None
                    or self._explicit_builtin_path is None
                    or os.path.normcase(os.path.abspath(os.fspath(builtin_path)))
                    == os.path.normcase(os.path.abspath(os.fspath(default_bpath)))
                )
                b_cache_key = (
                    (b_sig, bool(self._include_extended_legado))
                    if is_default_bpath
                    else (
                        b_sig,
                        bool(self._include_extended_legado),
                        os.path.normcase(os.path.abspath(os.fspath(builtin_path))),
                    )
                )
                cached_builtin: list[dict] | None = None
                with _BUILTIN_LEGADO_CACHE_LOCK:
                    hit = _BUILTIN_LEGADO_TEMPLATE_CACHE.get(b_cache_key)
                    if hit is not None:
                        _BUILTIN_LEGADO_TEMPLATE_CACHE.move_to_end(b_cache_key)
                        cached_builtin = copy.deepcopy(hit)
                if cached_builtin is not None:
                    self._builtin_legado = cached_builtin
                else:
                    rows: list[dict] = []
                    seen_ids: set[str] = set()
                    seen_hosts: set[str] = set()
                    if b_sig is not None and b_sig[1] > 0:
                        for raw_entry in self._load_json_list_safe(builtin_path):
                            norm, _ = _normalize_legado_entry(raw_entry, builtin=True, strict=False)
                            if norm is not None and norm["source_id"] not in seen_ids:
                                seen_ids.add(norm["source_id"])
                                h = (urlsplit(norm["bookSourceUrl"]).hostname or "").lower().removeprefix("www.")
                                if h:
                                    seen_hosts.add(h)
                                rows.append(norm)
                    if self._include_extended_legado:
                        for ext_entry in _EXTENDED_BUILTIN_LEGADO_SOURCES:
                            norm, _ = _normalize_legado_entry(ext_entry, builtin=True, strict=True)
                            if norm is None or norm["source_id"] in seen_ids:
                                continue
                            h = (urlsplit(norm["bookSourceUrl"]).hostname or "").lower().removeprefix("www.")
                            if h and h in seen_hosts:
                                continue
                            seen_ids.add(norm["source_id"])
                            if h:
                                seen_hosts.add(h)
                            rows.append(norm)
                    with _BUILTIN_LEGADO_CACHE_LOCK:
                        _BUILTIN_LEGADO_TEMPLATE_CACHE[b_cache_key] = copy.deepcopy(rows)
                        _BUILTIN_LEGADO_TEMPLATE_CACHE.move_to_end(b_cache_key)
                        while len(_BUILTIN_LEGADO_TEMPLATE_CACHE) > _BUILTIN_LEGADO_CACHE_MAX:
                            _BUILTIN_LEGADO_TEMPLATE_CACHE.popitem(last=False)
                    self._builtin_legado = rows

            # 2. User-imported custom Legado sources
            custom_path = self._custom_sources_path(app_dir)
            c_sig = _file_sig(custom_path)
            if c_sig != self._custom_sig:
                self._custom_sig = c_sig
                c_rows: list[dict] = []
                c_seen: set[str] = set()
                if c_sig is not None and c_sig[1] > 0:
                    for raw_entry in self._load_json_list_safe(custom_path)[:MAX_CUSTOM_SOURCES]:
                        norm, _ = _normalize_legado_entry(raw_entry, builtin=False, strict=False)
                        if norm is not None and norm["source_id"] not in c_seen:
                            c_seen.add(norm["source_id"])
                            c_rows.append(norm)
                self._custom_legado = c_rows

            # 3. Persisted enabled overrides & health probe snapshots
            state_path = self._source_state_path(app_dir)
            s_sig = _file_sig(state_path)
            if s_sig != self._state_sig:
                self._state_sig = s_sig
                enabled_map: dict[str, bool] = {}
                health_map: dict[str, dict] = {}
                if s_sig is not None and s_sig[1] > 0:
                    res = durable.read_json(state_path, expect=dict)
                    if isinstance(res.data, dict):
                        raw_en = res.data.get("enabled")
                        if isinstance(raw_en, dict):
                            for k, v in raw_en.items():
                                if isinstance(k, str) and isinstance(v, bool):
                                    enabled_map[k] = v
                        raw_hl = res.data.get("health")
                        if isinstance(raw_hl, dict):
                            for k, v in raw_hl.items():
                                if isinstance(k, str) and isinstance(v, dict):
                                    health_map[k] = dict(v)
                self._enabled_overrides = enabled_map
                self._health_state = health_map

            # 4. Built-in public-domain providers + custom OPDS feeds from SourceStore
            if self._include_public and not self._public_providers:
                self._init_public_providers_locked()

            if self._include_public:
                agg_path = app_dir / "aggregation_sources.json"
                o_sig = _file_sig(agg_path)
                if o_sig != self._opds_sig:
                    self._opds_sig = o_sig
                    self._reload_opds_providers_locked(app_dir, o_sig)

            self._refresh_source_domains_locked()

    def _refresh_source_domains_locked(self) -> None:
        domains: dict[str, str] = {}
        for cfg in self._all_legado_configs_locked():
            sid = str(cfg.get("source_id") or "").strip()
            dom = _canonical_domain(str(cfg.get("bookSourceUrl") or ""))
            if sid and dom:
                domains[sid] = dom
        for sid, prov in self._public_providers.items():
            homepage = str(getattr(getattr(prov, "info", None), "homepage", "") or "")
            dom = _canonical_domain(homepage)
            if sid and dom:
                domains[sid] = dom
        for sid, (_row, prov) in self._opds_providers.items():
            dom = _canonical_domain(str(getattr(prov, "feed_url", "") or ""))
            if sid and dom:
                domains[sid] = dom
        self._source_domains = domains

    def _source_domain_locked(self, sid: str) -> str:
        dom = self._source_domains.get(sid, "")
        if dom:
            return dom
        for cfg in self._all_legado_configs_locked():
            if cfg.get("source_id") == sid:
                dom = _canonical_domain(str(cfg.get("bookSourceUrl") or ""))
                if dom:
                    self._source_domains[sid] = dom
                return dom
        prov = self._public_providers.get(sid)
        if prov is not None:
            dom = _canonical_domain(str(getattr(getattr(prov, "info", None), "homepage", "") or ""))
            if dom:
                self._source_domains[sid] = dom
            return dom
        opds_entry = self._opds_providers.get(sid)
        if opds_entry is not None:
            dom = _canonical_domain(str(getattr(opds_entry[1], "feed_url", "") or ""))
            if dom:
                self._source_domains[sid] = dom
            return dom
        return ""

    def _init_public_providers_locked(self) -> None:
        pfetch = self._provider_fetch
        net_fetch = pfetch if pfetch is not None else _runtime_fetch_document
        live_mode = (pfetch is None) and not bool(os.environ.get("PYTEST_CURRENT_TEST"))
        if pfetch is not None:
            gutenberg_fetch = pfetch
        else:
            def _gutenberg_runtime_fetch(url, **kwargs):
                if live_mode and fetch_document is _DEFAULT_FETCH_DOCUMENT:
                    from .book_providers import _PGLAF_RDF_RE, _fetch_pglaf_rdf

                    if _PGLAF_RDF_RE.fullmatch(str(url or "")):
                        return _fetch_pglaf_rdf(
                            url,
                            cancel=kwargs.get("cancel"),
                            timeout=kwargs.get("timeout", 10.0),
                            proxy=kwargs.get("proxy"),
                        )
                return _runtime_fetch_document(url, **kwargs)

            gutenberg_fetch = _gutenberg_runtime_fetch
        providers: dict[str, object] = {}
        try:
            wikisource_cls = _resolve_lazy_export("WikisourceProvider")
            standard_cls = _resolve_lazy_export("StandardEbooksProvider")
            gutenberg_cls = _resolve_lazy_export("GutenbergProvider")
            archive_cls = _resolve_lazy_export("ArchiveBooksProvider")
            doab_cls = _resolve_lazy_export("DoabBooksProvider")
            arxiv_cls = _resolve_lazy_export("ArxivBooksProvider")
            providers["wikisource_zh"] = wikisource_cls(
                fetch=net_fetch,
                provider_id="wikisource_zh",
                name="维基文库 · 中文",
                language="zh",
            )
            providers["wikisource_en"] = wikisource_cls(
                fetch=net_fetch,
                provider_id="wikisource_en",
                name="Wikisource · English",
                language="en",
            )
            providers["standard_ebooks"] = standard_cls(
                fetch=net_fetch,
                retry_transient=live_mode,
            )
            providers["gutenberg"] = gutenberg_cls(
                fetch=gutenberg_fetch,
                allow_fallback=live_mode,
            )
            providers["archive_books"] = archive_cls(
                fetch=net_fetch,
                retry_transient=live_mode,
            )
            providers["doab_books"] = doab_cls(fetch=net_fetch)
            providers["arxiv_books"] = arxiv_cls(fetch=net_fetch)
            providers["openlibrary"] = _OpenLibraryCatalogProvider(fetch=pfetch)
            providers["openstax_books"] = _OpenStaxCatalogProvider(fetch=pfetch)
            providers["ctext_classics"] = _CtextClassicsProvider(fetch=pfetch)
            providers["shuge_classics"] = _ShugeClassicsProvider(fetch=pfetch)
            providers["wikibooks_zh"] = _WikibooksProvider(
                fetch=pfetch,
                provider_id="wikibooks_zh",
                name="维基教科书 · 中文开源技术",
                language="zh",
            )
            providers["wikibooks_en"] = _WikibooksProvider(
                fetch=pfetch,
                provider_id="wikibooks_en",
                name="Wikibooks · Open Computing",
                language="en",
            )
            providers["gutendex_mirror"] = _GutendexMirrorProvider(fetch=pfetch)
            providers["aozora_bunko"] = _AozoraBunkoProvider(fetch=pfetch)
        except Exception as exc:
            _log.warning("初始化公版书源提供器异常: %s", exc)
        self._public_providers = providers

    def _reload_opds_providers_locked(self, app_dir: Path, sig: tuple[int, int] | None) -> None:
        opds_map: dict[str, tuple[dict, OpdsProvider]] = {}
        if sig is not None and sig[1] > 0:
            try:
                from .aggregation_sources import SourceStore

                for row in SourceStore(app_dir).load():
                    if (
                        row.get("kind") != "ebooks"
                        or row.get("provider") != "opds"
                        or row.get("deleted")
                    ):
                        continue
                    cfg = row.get("config") if isinstance(row.get("config"), dict) else {}
                    sid = str(row.get("id") or "").strip().lower()
                    if not sid:
                        continue
                    opds_cls = _resolve_lazy_export("OpdsProvider")
                    prov = opds_cls(
                        fetch=self._provider_fetch if self._provider_fetch is not None else _runtime_fetch_document,
                        feed_url=str(cfg.get("feed_url") or ""),
                        name=str(row.get("name") or "OPDS"),
                        provider_id=sid,
                        contact=str(cfg.get("contact") or ""),
                        search_template=str(cfg.get("search_template") or ""),
                        public_acquisition=bool(cfg.get("public_acquisition", False)),
                    )
                    opds_map[sid] = (dict(row), prov)
            except Exception as exc:
                _log.debug("读取自定义 OPDS 书源跳过: %s", exc)
        self._opds_providers = opds_map

    def _persist_state_locked(self) -> None:
        app_dir = self._resolve_app_dir()
        state_path = self._source_state_path(app_dir)
        payload = {
            "schema": "cozone.ebook-source-state.v1",
            "enabled": self._enabled_overrides,
            "health": self._health_state,
        }
        durable.atomic_write_text(
            state_path,
            json.dumps(payload, ensure_ascii=False, indent=2),
            retries=durable.BACKGROUND_RETRIES,
            max_wait=durable.BACKGROUND_MAX_WAIT,
        )
        self._state_sig = _file_sig(state_path)

    def _canonical_source_id(self, source_id: str) -> str:
        sid = (source_id or "").strip()
        return _PROVIDER_ALIAS.get(sid, sid)

    def _is_enabled_locked(self, source_id: str, default: bool = True) -> bool:
        if source_id in self._enabled_overrides:
            return bool(self._enabled_overrides[source_id])
        return bool(default)

    def _all_legado_configs_locked(self) -> list[dict]:
        merged: list[dict] = []
        seen: set[str] = set()
        for row in (*self._builtin_legado, *self._custom_legado):
            sid = row["source_id"]
            if sid not in seen:
                seen.add(sid)
                merged.append(row)
        return merged

    def _make_legado_engine(self, source_cfg: dict):
        from .ebook_legado_engine import LegadoSourceEngine

        return LegadoSourceEngine(source_cfg, fetch_fn=self._fetch_fn, proxy=self._proxy)

    def _make_interactive_legado_engine(
        self,
        source_cfg: dict,
        *,
        cancel_fn=None,
        deadline_mono: float | None = None,
        connect_timeout: float = FAST_CONNECT_TIMEOUT_S,
        read_timeout: float = FAST_READ_TIMEOUT_S,
    ):
        engine = self._make_legado_engine(source_cfg)
        if (
            self._fetch_fn is None
            and deadline_mono is not None
            and getattr(engine, "_fetch_fn", None) is None
            and type(engine).__name__ == "LegadoSourceEngine"
        ):
            eff_read = max(0.3, float(read_timeout))
            eff_conn = min(max(0.25, float(connect_timeout)), eff_read)
            engine._fetch_fn = _make_interactive_legado_fetch_fn(
                connect_timeout=eff_conn,
                read_timeout=eff_read,
                cancel_fn=cancel_fn,
                deadline_mono=deadline_mono,
            )
        return engine

    def _is_live_mode(self) -> bool:
        return (
            self._fetch_fn is None
            and self._provider_fetch is None
            and not os.environ.get("PYTEST_CURRENT_TEST")
        )

    def _detach_probe_fetch_fn(self, engine):
        """Clear transient open/rescue deadline-bound fetch_fn before handing engine to a long-lived session."""
        if (
            self._fetch_fn is None
            and type(engine).__name__ == "LegadoSourceEngine"
            and getattr(engine, "_fetch_fn", None) is not None
        ):
            engine._fetch_fn = None
        return engine

    def _resolve_fast_budget_s(self, fast_budget_s: float | None, *, default_live_s: float) -> float | None:
        if fast_budget_s is not None:
            val = float(fast_budget_s)
            return max(0.05, val) if val > 0.0 else None
        if self._is_live_mode():
            return float(default_live_s)
        return None

    def _record_source_timing(
        self,
        sid: str,
        elapsed_ms: float,
        *,
        ok: bool,
        timed_out: bool = False,
        http_status: int = 0,
        error_reason: str = "",
        domain: str = "",
    ) -> None:
        if not sid:
            return
        clamped = max(1.0, min(20000.0, float(elapsed_ms)))
        is_hard_http_fail = int(http_status) >= 400 or error_reason == "antibot_challenge"
        if ok and not is_hard_http_fail:
            sample = clamped
        elif timed_out:
            sample = max(clamped, 9500.0)
        elif int(http_status) in (404, 410, 403, 451) or error_reason == "antibot_challenge":
            sample = max(clamped, 8500.0)
        else:
            sample = max(clamped, 7000.0)

        now_mono = _mono()
        with self._lock:
            dom = _canonical_domain(domain) if domain else self._source_domain_locked(sid)
            prev = self._source_latency_ema.get(sid)
            if prev is None:
                ema = sample
            else:
                alpha = 0.50 if not (ok and not is_hard_http_fail) else 0.35
                ema = (1.0 - alpha) * prev + alpha * sample
            self._source_latency_ema[sid] = round(ema, 2)
            if ok and not is_hard_http_fail:
                self._source_fail_streak.pop(sid, None)
                self._source_cooldown_until.pop(sid, None)
                self._source_last_error.pop(sid, None)
                if dom:
                    self._domain_fail_streak.pop(dom, None)
                    self._domain_cooldown_until.pop(dom, None)
                    self._domain_last_error.pop(dom, None)
            else:
                streak = min(10, self._source_fail_streak.get(sid, 0) + 1)
                self._source_fail_streak[sid] = streak
                is_4xx_or_ab = int(http_status) in (404, 410, 403, 451) or error_reason == "antibot_challenge"
                if is_4xx_or_ab:
                    reason = error_reason or f"http_{int(http_status)}"
                    cd_s = min(COOLDOWN_MAX_SECONDS, COOLDOWN_HTTP_404_SECONDS * streak)
                elif timed_out:
                    reason = error_reason or "timeout"
                    cd_s = min(COOLDOWN_MAX_SECONDS, COOLDOWN_BASE_SECONDS * max(1, streak))
                else:
                    reason = error_reason or (f"http_{int(http_status)}" if http_status else "transport_error")
                    cd_s = min(COOLDOWN_MAX_SECONDS, COOLDOWN_BASE_SECONDS * streak)

                domain_until = 0.0
                if dom:
                    d_streak = min(10, self._domain_fail_streak.get(dom, 0) + 1)
                    self._domain_fail_streak[dom] = d_streak
                    self._domain_last_error[dom] = reason
                    if d_streak >= DOMAIN_COOLDOWN_FAIL_THRESHOLD:
                        mult = d_streak - DOMAIN_COOLDOWN_FAIL_THRESHOLD + 1
                        dom_cd_s = min(COOLDOWN_MAX_SECONDS, DOMAIN_COOLDOWN_SECONDS * mult)
                        domain_until = max(
                            self._domain_cooldown_until.get(dom, 0.0),
                            now_mono + dom_cd_s,
                        )
                        self._domain_cooldown_until[dom] = domain_until

                if streak >= DOMAIN_COOLDOWN_FAIL_THRESHOLD:
                    mult = streak - DOMAIN_COOLDOWN_FAIL_THRESHOLD + 1
                    cd_s = max(cd_s, min(COOLDOWN_MAX_SECONDS, DOMAIN_COOLDOWN_SECONDS * mult))

                self._source_cooldown_until[sid] = max(
                    self._source_cooldown_until.get(sid, 0.0),
                    now_mono + cd_s,
                    domain_until,
                )
                self._source_last_error[sid] = reason

    def _domain_cooldown_remaining_locked(self, dom: str, now_mono: float) -> float:
        if not dom:
            return 0.0
        until = self._domain_cooldown_until.get(dom, 0.0)
        if until <= 0.0:
            return 0.0
        if now_mono >= until:
            self._domain_cooldown_until.pop(dom, None)
            return 0.0
        return until - now_mono

    def is_domain_in_cooldown(self, domain_or_url: str) -> bool:
        """Return True if ``domain_or_url`` is under automatic 10-minute domain cooldown."""
        dom = _canonical_domain(domain_or_url)
        if not dom:
            return False
        now_mono = _mono()
        with self._lock:
            return self._domain_cooldown_remaining_locked(dom, now_mono) > 0.0

    def get_domain_cooldown_remaining(self, domain_or_url: str) -> float:
        """Return remaining automatic cooldown seconds for ``domain_or_url`` (0.0 if active/healthy)."""
        dom = _canonical_domain(domain_or_url)
        if not dom:
            return 0.0
        now_mono = _mono()
        with self._lock:
            return round(self._domain_cooldown_remaining_locked(dom, now_mono), 2)

    def get_domain_runtime_metrics(self, domain_or_url: str) -> dict[str, Any]:
        """Return failure streak and automatic 10-minute cooldown state for ``domain_or_url``."""
        dom = _canonical_domain(domain_or_url)
        now_mono = _mono()
        with self._lock:
            rem = self._domain_cooldown_remaining_locked(dom, now_mono)
            return {
                "domain": dom,
                "fail_streak": self._domain_fail_streak.get(dom, 0) if dom else 0,
                "in_cooldown": rem > 0.0,
                "cooldown_remaining_s": round(rem, 2),
                "last_error": self._domain_last_error.get(dom, "") if dom else "",
            }

    def is_source_in_cooldown(self, source_id: str) -> bool:
        """Return True if ``source_id`` or its domain is currently in circuit-breaker cooldown."""
        sid = self._canonical_source_id(source_id)
        if not sid:
            return False
        now_mono = _mono()
        with self._lock:
            until = self._source_cooldown_until.get(sid, 0.0)
            src_active = False
            if until > 0.0:
                if now_mono >= until:
                    self._source_cooldown_until.pop(sid, None)
                else:
                    src_active = True
            dom = self._source_domain_locked(sid)
            dom_active = self._domain_cooldown_remaining_locked(dom, now_mono) > 0.0
            return src_active or dom_active

    def get_source_runtime_metrics(self, source_id: str) -> dict[str, Any]:
        """Return EWMA latency, fail streak, and source/domain cooldown state for ``source_id``."""
        sid = self._canonical_source_id(source_id)
        now_mono = _mono()
        with self._lock:
            until = self._source_cooldown_until.get(sid, 0.0)
            src_rem = max(0.0, until - now_mono) if until > now_mono else 0.0
            if until > 0.0 and src_rem <= 0.0:
                self._source_cooldown_until.pop(sid, None)
            dom = self._source_domain_locked(sid)
            dom_rem = self._domain_cooldown_remaining_locked(dom, now_mono)
            eff_rem = max(src_rem, dom_rem)
            return {
                "source_id": sid,
                "domain": dom,
                "ema_ms": self._source_latency_ema.get(sid),
                "fail_streak": self._source_fail_streak.get(sid, 0),
                "domain_fail_streak": self._domain_fail_streak.get(dom, 0) if dom else 0,
                "in_cooldown": eff_rem > 0.0,
                "domain_in_cooldown": dom_rem > 0.0,
                "cooldown_remaining_s": round(eff_rem, 2),
                "domain_cooldown_remaining_s": round(dom_rem, 2),
                "last_error": self._source_last_error.get(sid, "") or (self._domain_last_error.get(dom, "") if dom else ""),
            }

    def _source_exec_sort_key_locked(
        self,
        sid: str,
        *,
        weight: int = 50,
        preset_latency_ms: int | None = None,
        default_ms: float = 1800.0,
    ) -> tuple[int, float, int]:
        now_mono = _mono()
        fails = self._source_fail_streak.get(sid, 0)
        cooldown_until = self._source_cooldown_until.get(sid, 0.0)
        dom = self._source_domain_locked(sid)
        dom_cooling = self._domain_cooldown_remaining_locked(dom, now_mono) > 0.0
        in_cooldown = (cooldown_until > now_mono) or dom_cooling
        hl = self._health_state.get(sid)
        hl_status = str(hl.get("status") or "").lower() if isinstance(hl, dict) else ""
        hl_lat = hl.get("latency_ms") if isinstance(hl, dict) else None
        ema = self._source_latency_ema.get(sid)
        if ema is not None:
            score_ms = ema + fails * 1600.0
        elif isinstance(hl_lat, (int, float)) and not isinstance(hl_lat, bool) and hl_lat >= 0:
            score_ms = float(hl_lat)
        elif isinstance(preset_latency_ms, (int, float)) and not isinstance(preset_latency_ms, bool) and preset_latency_ms >= 0:
            score_ms = float(preset_latency_ms)
        else:
            score_ms = float(default_ms)
        tier = 0
        if in_cooldown:
            tier = 3
        elif fails >= 2 or hl_status == "offline":
            tier = 2
        elif fails == 1 or hl_status == "degraded":
            tier = 1
        return (tier, score_ms, -int(weight))

    @staticmethod
    def _partition_ranked_search_waves(
        ranked_entries: list[tuple[tuple[int, float, int], str, Any, str, bool]],
        *,
        target_sid: str = "",
        wave_a_limit: int = WAVE_A_SOURCE_COUNT,
        low_latency_ms: float = WAVE_A_LOW_LATENCY_MS,
    ) -> tuple[list[tuple[str, Any, str]], list[tuple[str, Any, str]], list[str]]:
        """Split ranked sources into (wave_a_fast, wave_b_slow, cooldown_skipped_sids).

        - Healthy low-latency sources (tier == 0 and score_ms <= low_latency_ms) run first in Wave-A.
        - Slower healthy / degraded / single-fail probe sources run concurrently in Wave-B.
        - Domains under automatic 10-minute cooldown are skipped during federated searches (never deleted),
          falling back to Wave-B probes only if every configured source is cooling or explicitly targeted.
        """
        cap_a = max(1, int(wave_a_limit or WAVE_A_SOURCE_COUNT))
        lat_cap = max(50.0, float(low_latency_ms or WAVE_A_LOW_LATENCY_MS))

        cooldown_skipped: list[str] = []
        active_entries: list[tuple[tuple[int, float, int], str, Any, str, bool]] = []
        for entry in ranked_entries:
            if not target_sid and entry[4]:
                cooldown_skipped.append(entry[3])
            else:
                active_entries.append(entry)

        if not active_entries and ranked_entries:
            active_entries = list(ranked_entries)
            cooldown_skipped = []

        wave_a: list[tuple[str, Any, str]] = []
        wave_a_sids: set[str] = set()

        fast_healthy = [e for e in active_entries if e[0][0] == 0 and e[0][1] <= lat_cap]
        fast_legado = [e for e in fast_healthy if e[1] == "legado"]
        fast_public = [e for e in fast_healthy if e[1] == "public"]

        if fast_legado and fast_public:
            pub_reserve = min(2, max(1, cap_a // 3), len(fast_public))
            leg_quota = max(1, cap_a - pub_reserve)
            for e in fast_legado[:leg_quota]:
                wave_a.append((e[1], e[2], e[3]))
                wave_a_sids.add(e[3])
            for e in fast_public[:pub_reserve]:
                if e[3] not in wave_a_sids:
                    wave_a.append((e[1], e[2], e[3]))
                    wave_a_sids.add(e[3])
        for e in fast_healthy:
            if len(wave_a) >= cap_a:
                break
            if e[3] not in wave_a_sids:
                wave_a.append((e[1], e[2], e[3]))
                wave_a_sids.add(e[3])

        # Fallback only if zero low-latency healthy sources exist (e.g. brand-new cold pool without latency hints)
        if not wave_a:
            fallback_cap = min(cap_a, WAVE1_SOURCE_COUNT)
            non_cool = [e for e in active_entries if e[0][0] < 3]
            fb_legado = [e for e in non_cool if e[1] == "legado"]
            fb_public = [e for e in non_cool if e[1] == "public"]
            if fb_legado and fb_public:
                for e in fb_legado[: max(1, fallback_cap - 2)]:
                    wave_a.append((e[1], e[2], e[3]))
                    wave_a_sids.add(e[3])
                for e in fb_public[: max(1, fallback_cap - len(wave_a))]:
                    if e[3] not in wave_a_sids:
                        wave_a.append((e[1], e[2], e[3]))
                        wave_a_sids.add(e[3])
            for e in non_cool:
                if len(wave_a) >= fallback_cap:
                    break
                if e[3] not in wave_a_sids:
                    wave_a.append((e[1], e[2], e[3]))
                    wave_a_sids.add(e[3])
            if not wave_a:
                for e in active_entries[:fallback_cap]:
                    wave_a.append((e[1], e[2], e[3]))
                    wave_a_sids.add(e[3])

        wave_b: list[tuple[str, Any, str]] = [
            (e[1], e[2], e[3]) for e in active_entries if e[3] not in wave_a_sids
        ]
        return wave_a, wave_b, cooldown_skipped

    def plan_search_waves(
        self,
        *,
        source_id: str = "",
        wave_a_limit: int = WAVE_A_SOURCE_COUNT,
        low_latency_ms: float = WAVE_A_LOW_LATENCY_MS,
    ) -> dict[str, list[str]]:
        """Inspect tiered Wave-A / Wave-B / domain-cooldown scheduling for enabled search sources."""
        self._ensure_loaded()
        target_sid = self._canonical_source_id(source_id)
        spec_weight_by_id = {row[0]: int(row[6]) for row in _ALL_PUBLIC_PROVIDER_SPECS}
        now_mono = _mono()
        ranked_entries: list[tuple[tuple[int, float, int], str, Any, str, bool]] = []
        with self._lock:
            for cfg in self._all_legado_configs_locked():
                sid = cfg["source_id"]
                if target_sid and sid != target_sid:
                    continue
                if not self._is_enabled_locked(sid, bool(cfg.get("enabled", True))):
                    continue
                if not str(cfg.get("searchUrl") or "").strip():
                    continue
                skey = self._source_exec_sort_key_locked(
                    sid,
                    weight=int(c_w if (c_w := cfg.get("weight")) is not None else 50),
                    preset_latency_ms=cfg.get("preset_latency_ms", cfg.get("latency_ms")),
                )
                dom = self._source_domain_locked(sid)
                dom_cool = self._domain_cooldown_remaining_locked(dom, now_mono) > 0.0
                ranked_entries.append((skey, "legado", cfg, sid, dom_cool))
            if self._include_public:
                for sid, *_ in _ALL_PUBLIC_PROVIDER_SPECS:
                    if target_sid and sid != target_sid:
                        continue
                    if sid in self._public_providers and self._is_enabled_locked(sid, True):
                        skey = self._source_exec_sort_key_locked(
                            sid,
                            weight=spec_weight_by_id.get(sid, 75),
                            preset_latency_ms=_OPEN_CATALOG_PRESET_LATENCY_MS.get(sid),
                            default_ms=950.0,
                        )
                        dom = self._source_domain_locked(sid)
                        dom_cool = self._domain_cooldown_remaining_locked(dom, now_mono) > 0.0
                        ranked_entries.append((skey, "public", sid, sid, dom_cool))
                for sid, (row, _) in self._opds_providers.items():
                    if target_sid and sid != target_sid:
                        continue
                    if self._is_enabled_locked(sid, bool(row.get("enabled", True))):
                        skey = self._source_exec_sort_key_locked(
                            sid,
                            weight=65,
                            preset_latency_ms=None,
                            default_ms=1100.0,
                        )
                        dom = self._source_domain_locked(sid)
                        dom_cool = self._domain_cooldown_remaining_locked(dom, now_mono) > 0.0
                        ranked_entries.append((skey, "public", sid, sid, dom_cool))
        ranked_entries.sort(key=lambda entry: entry[0])
        wave_a, wave_b, skipped = self._partition_ranked_search_waves(
            ranked_entries,
            target_sid=target_sid,
            wave_a_limit=wave_a_limit,
            low_latency_ms=low_latency_ms,
        )
        return {
            "wave_a": [sid for _, _, sid in wave_a],
            "wave_b": [sid for _, _, sid in wave_b],
            "cooldown_skipped": skipped,
        }

    @staticmethod
    def _discover_cache_key(cat_key: str, target_sid: str, page: int) -> str:
        return f"{cat_key}|{target_sid}|{int(page)}"

    def _load_discover_cache_locked(self) -> None:
        app_dir = self._resolve_app_dir()
        cache_path = self._discover_cache_path(app_dir)
        sig = _file_sig(cache_path)
        if sig == self._discover_cache_sig:
            return
        self._discover_cache_sig = sig
        entries: dict[str, dict] = {}
        if sig is not None and sig[1] > 0:
            res = durable.read_json(cache_path, expect=dict)
            if isinstance(res.data, dict):
                raw_entries = res.data.get("entries")
                if isinstance(raw_entries, dict):
                    for k, v in raw_entries.items():
                        if isinstance(k, str) and isinstance(v, dict) and isinstance(v.get("items"), list):
                            entries[k] = v
        self._discover_cache_entries = entries

    def _filter_cached_items_for_enabled_locked(self, items: list[dict], target_sid: str) -> list[dict]:
        out: list[dict] = []
        for raw in items:
            if not isinstance(raw, dict):
                continue
            sid = str(raw.get("source_id") or "").strip()
            if target_sid and sid != target_sid:
                continue
            if sid and not self._is_enabled_locked(sid, True):
                continue
            card = dict(raw)
            raw_alts = card.get("alternative_hits")
            if isinstance(raw_alts, list):
                card["alternative_hits"] = [
                    dict(a)
                    for a in raw_alts
                    if isinstance(a, dict) and self._is_enabled_locked(str(a.get("source_id") or ""), True)
                ]
                card["source_count"] = 1 + len(card["alternative_hits"])
            out.append(card)
        return out

    def _read_discover_cache_entry(
        self,
        cat_key: str,
        target_sid: str,
        page: int,
        *,
        allow_stale: bool = False,
    ) -> tuple[list[dict], float] | None:
        self._ensure_loaded()
        key = self._discover_cache_key(cat_key, target_sid, page)
        now = time.time()
        with self._lock:
            self._load_discover_cache_locked()
            entry = self._discover_cache_entries.get(key)
            if not isinstance(entry, dict):
                return None
            raw_ts = entry.get("updated_at")
            if not isinstance(raw_ts, (int, float)) or isinstance(raw_ts, bool):
                return None
            age = max(0.0, now - float(raw_ts))
            if not allow_stale and age > DISCOVER_CACHE_TTL_SECONDS:
                return None
            if allow_stale and age > DISCOVER_CACHE_TTL_SECONDS * 24:
                return None
            raw_items = entry.get("items")
            if not isinstance(raw_items, list) or not raw_items:
                return None
            filtered = self._filter_cached_items_for_enabled_locked(raw_items, target_sid)
            if not filtered:
                return None
            return filtered, age

    def get_cached_category(
        self,
        category_key: str = "all",
        *,
        source_id: str = "",
        page: int = 1,
        allow_stale: bool = False,
    ) -> list[dict] | None:
        """Read warm SWR disk category cache (< 50ms) without making any network requests."""
        raw_cat = (category_key or "all").strip().lower()
        cat_key = raw_cat if raw_cat in CATEGORY_LABELS else normalize_category_key(raw_cat)
        target_sid = self._canonical_source_id(source_id)
        safe_page = max(1, int(page or 1))
        hit = self._read_discover_cache_entry(cat_key, target_sid, safe_page, allow_stale=allow_stale)
        return hit[0] if hit is not None else None

    def _write_discover_cache_entry(
        self,
        cat_key: str,
        target_sid: str,
        page: int,
        items: list[dict],
    ) -> None:
        if not items:
            return
        sanitized: list[dict] = []
        for card in items[:DISCOVER_CACHE_MAX_ITEMS]:
            clean = _sanitize_cache_card(card, include_alts=True)
            if clean is not None:
                sanitized.append(clean)
        if not sanitized:
            return
        key = self._discover_cache_key(cat_key, target_sid, page)
        now = time.time()
        with self._lock:
            self._load_discover_cache_locked()
            self._discover_cache_entries[key] = {
                "updated_at": now,
                "items": sanitized,
            }
            # Trim oldest entries above cap and prune stale entries
            if len(self._discover_cache_entries) > DISCOVER_CACHE_MAX_ENTRIES:
                ordered = sorted(
                    self._discover_cache_entries.items(),
                    key=lambda kv: float(kv[1].get("updated_at") or 0.0),
                    reverse=True,
                )
                self._discover_cache_entries = dict(ordered[:DISCOVER_CACHE_MAX_ENTRIES])
            app_dir = self._resolve_app_dir()
            cache_path = self._discover_cache_path(app_dir)
            payload = {
                "schema": "cozone.ebook-discover-cache.v1",
                "entries": self._discover_cache_entries,
            }
            try:
                durable.atomic_write_json(
                    cache_path,
                    payload,
                    retries=durable.BACKGROUND_RETRIES,
                    max_wait=durable.BACKGROUND_MAX_WAIT,
                )
                self._discover_cache_sig = _file_sig(cache_path)
            except OSError as exc:
                _log.debug("写入分类发现缓存跳过: %s", exc)

    def _schedule_category_swr_refresh(
        self,
        cat_key: str,
        target_sid: str,
        safe_page: int,
        cap_sources: int,
        fast_budget_s: float | None,
    ) -> None:
        key = self._discover_cache_key(cat_key, target_sid, safe_page)
        with self._lock:
            if key in self._bg_refresh_inflight:
                return
            self._bg_refresh_inflight.add(key)

        def _refresh() -> None:
            try:
                self.browse_category(
                    cat_key,
                    source_id=target_sid,
                    page=safe_page,
                    max_sources=cap_sources,
                    fast_budget_s=fast_budget_s,
                    use_cache=False,
                    swr_refresh=False,
                )
            except Exception as exc:
                _log.debug("分类后台 SWR 刷新跳过: %s", exc)
            finally:
                with self._lock:
                    self._bg_refresh_inflight.discard(key)

        threading.Thread(target=_refresh, name="ebook-swr-refresh", daemon=True).start()

    def list_categories(self) -> list[tuple[str, str]]:
        """Return canonical category ``(key, display_label)`` pairs."""
        return list(STANDARD_CATEGORIES)

    def _resolve_source_health_locked(
        self,
        sid: str,
        *,
        enabled: bool,
        preset_latency_ms: int | None,
        now_ts: int | float,
    ) -> dict:
        hl = self._health_state.get(sid)
        if not isinstance(hl, dict):
            hl = {}
        raw_checked = hl.get("checked_at")
        checked_at: int | float | None = (
            raw_checked
            if isinstance(raw_checked, (int, float)) and not isinstance(raw_checked, bool) and raw_checked > 0
            else None
        )
        raw_last_ok = hl.get("last_success_at")
        last_success_at: int | float | None = (
            raw_last_ok
            if isinstance(raw_last_ok, (int, float)) and not isinstance(raw_last_ok, bool) and raw_last_ok > 0
            else None
        )
        raw_lat = hl.get("latency_ms")
        measured_latency: int | None = (
            int(round(raw_lat))
            if isinstance(raw_lat, (int, float)) and not isinstance(raw_lat, bool) and raw_lat >= 0
            else None
        )
        raw_status = str(hl.get("status") or "").strip().lower()
        error = str(hl.get("error") or "")

        if not enabled:
            status = "disabled"
            latency_ms = None
        elif checked_at is None or raw_status not in ("online", "offline", "degraded", "expired"):
            status = "untested"
            latency_ms = None
        elif (now_ts - checked_at) > HEALTH_TTL_SECONDS or raw_status == "expired":
            status = "expired"
            latency_ms = None
        elif raw_status == "offline":
            status = "offline"
            latency_ms = None
        else:
            status = raw_status
            latency_ms = measured_latency

        return {
            "status": status,
            "latency_ms": latency_ms,
            "latency": latency_ms,
            "preset_latency_ms": preset_latency_ms,
            "checked_at": checked_at,
            "last_success_at": last_success_at,
            "error": error,
        }

    def list_sources(self) -> list[dict]:
        """Return status, category count, latency, group, and enabled flag for all sources."""
        self._ensure_loaded()
        out: list[dict] = []
        now_ts = time.time()
        with self._lock:
            for cfg in self._all_legado_configs_locked():
                sid = cfg["source_id"]
                enabled = self._is_enabled_locked(sid, bool(cfg.get("enabled", True)))
                cats = cfg.get("categories") if isinstance(cfg.get("categories"), list) else []
                cat_keys = list(dict.fromkeys(
                    str(c.get("standard_cat") or "literature")
                    for c in cats
                    if isinstance(c, dict)
                ))
                raw_preset = cfg.get("preset_latency_ms", cfg.get("latency_ms"))
                preset_lat = (
                    int(round(raw_preset))
                    if isinstance(raw_preset, (int, float)) and not isinstance(raw_preset, bool) and raw_preset >= 0
                    else None
                )
                resolved = self._resolve_source_health_locked(
                    sid,
                    enabled=enabled,
                    preset_latency_ms=preset_lat,
                    now_ts=now_ts,
                )
                out.append({
                    "source_id": sid,
                    "name": cfg["bookSourceName"],
                    "source_name": cfg["bookSourceName"],
                    "kind": "legado",
                    "group": cfg["bookSourceGroup"],
                    "url": cfg["bookSourceUrl"],
                    "enabled": enabled,
                    "builtin": bool(cfg.get("builtin", False)),
                    "category_count": len(cats),
                    "categories": cat_keys,
                    **resolved,
                    "weight": int(cfg.get("weight", 50)),
                    "formats": list(LEGADO_DEFAULT_FORMATS),
                })

            if self._include_public:
                for sid, disp_name, group, cat_tuple, fmts, _, weight in _PUBLIC_PROVIDER_SPECS:
                    prov = self._public_providers.get(sid)
                    if prov is None:
                        continue
                    enabled = self._is_enabled_locked(sid, True)
                    resolved = self._resolve_source_health_locked(
                        sid,
                        enabled=enabled,
                        preset_latency_ms=None,
                        now_ts=now_ts,
                    )
                    out.append({
                        "source_id": sid,
                        "name": disp_name,
                        "source_name": disp_name,
                        "kind": "public_provider",
                        "group": group,
                        "url": getattr(prov.info, "homepage", ""),
                        "enabled": enabled,
                        "builtin": True,
                        "category_count": len(cat_tuple),
                        "categories": list(cat_tuple),
                        **resolved,
                        "weight": weight,
                        "formats": list(fmts),
                    })

                for sid, disp_name, group, cat_tuple, fmts, _, weight in _OPEN_CATALOG_PROVIDER_SPECS:
                    prov = self._public_providers.get(sid)
                    if prov is None:
                        continue
                    enabled = self._is_enabled_locked(sid, True)
                    preset_lat = _OPEN_CATALOG_PRESET_LATENCY_MS.get(sid)
                    resolved = self._resolve_source_health_locked(
                        sid,
                        enabled=enabled,
                        preset_latency_ms=preset_lat,
                        now_ts=now_ts,
                    )
                    out.append({
                        "source_id": sid,
                        "name": disp_name,
                        "source_name": disp_name,
                        "kind": "opds",
                        "group": group,
                        "url": getattr(prov.info, "homepage", ""),
                        "enabled": enabled,
                        "builtin": True,
                        "category_count": len(cat_tuple),
                        "categories": list(cat_tuple),
                        **resolved,
                        "weight": weight,
                        "formats": list(fmts),
                    })

                for sid, (row, prov) in self._opds_providers.items():
                    enabled = self._is_enabled_locked(sid, bool(row.get("enabled", True)))
                    resolved = self._resolve_source_health_locked(
                        sid,
                        enabled=enabled,
                        preset_latency_ms=None,
                        now_ts=now_ts,
                    )
                    out.append({
                        "source_id": sid,
                        "name": prov.info.name,
                        "source_name": prov.info.name,
                        "kind": "opds",
                        "group": "OPDS 订阅源",
                        "url": prov.feed_url,
                        "enabled": enabled,
                        "builtin": False,
                        "category_count": 2,
                        "categories": ["literature", "academic"],
                        **resolved,
                        "weight": 65,
                        "formats": ["EPUB", "PDF"],
                    })
        return out

    def set_source_enabled(self, source_id: str, enabled: bool) -> None:
        """Enable or disable a built-in Legado source, custom Legado source, or public provider."""
        sid = self._canonical_source_id(source_id)
        if not sid:
            raise ValueError("书源 ID 不能为空")
        self._ensure_loaded()
        with self._lock:
            self._enabled_overrides[sid] = bool(enabled)
            self._persist_state_locked()

    def _legado_hit_to_card(self, hit, src_cfg: dict, *, fallback_cat_key: str = "") -> dict | None:
        title = str(getattr(hit, "title", "") or "").strip()
        book_url = str(getattr(hit, "book_url", "") or "").strip()
        if not title or not book_url or _is_noise_title(title):
            return None
        author = str(getattr(hit, "author", "") or "").strip() or "佚名"
        raw_kind = str(getattr(hit, "kind", "") or "").strip()
        if raw_kind:
            cat_key = normalize_category_key(raw_kind)
        elif fallback_cat_key and fallback_cat_key != "all" and fallback_cat_key in CATEGORY_LABELS:
            cat_key = fallback_cat_key
        else:
            cat_key = "literature"
        return {
            "title": title,
            "author": author,
            "category": CATEGORY_LABELS.get(cat_key, raw_kind or "出版名著"),
            "category_key": cat_key,
            "intro": str(getattr(hit, "intro", "") or "").strip(),
            "cover_url": str(getattr(hit, "cover_url", "") or "").strip(),
            "book_url": book_url,
            "source_id": str(src_cfg["source_id"]),
            "source_name": str(src_cfg["bookSourceName"]),
            "formats": list(LEGADO_DEFAULT_FORMATS),
            "kind": "legado",
            "latest_chapter": str(getattr(hit, "latest_chapter", "") or "").strip(),
            "weight": int(src_cfg.get("weight", 50)),
            "alternative_hits": [],
        }

    def _catalog_item_to_card(
        self,
        item: CatalogItem,
        *,
        source_id: str,
        source_name: str,
        default_formats: tuple[str, ...],
        fallback_cat_key: str = "literature",
        weight: int = 70,
    ) -> dict | None:
        if not isinstance(item, CatalogItem) or _is_noise_title(item.title):
            return None
        author = "、".join(item.creators) if item.creators else "佚名"
        if source_id in ("doab_books", "arxiv_books", "openstax_books", "wikibooks_zh", "wikibooks_en"):
            cat_key = "academic"
        elif source_id in ("ctext_classics", "shuge_classics"):
            cat_key = "classic"
        elif source_id in ("wikisource_zh", "aozora_bunko") and fallback_cat_key in ("all", "classic"):
            cat_key = "classic"
        elif fallback_cat_key != "all" and fallback_cat_key in CATEGORY_LABELS:
            cat_key = fallback_cat_key
        else:
            cat_key = "literature"
        fmts = [str(f).upper() for f in (item.formats or default_formats) if f]
        if not fmts:
            fmts = ["EPUB"]
        return {
            "title": item.title.strip(),
            "author": author,
            "authors": list(item.creators),
            "category": CATEGORY_LABELS.get(cat_key, "出版名著"),
            "category_key": cat_key,
            "intro": (item.description or "").strip(),
            "cover_url": (item.artwork_url or "").strip(),
            "book_url": (item.source_url or "").strip(),
            "source_id": source_id,
            "source_name": source_name,
            "formats": fmts,
            "kind": "public",
            "item_id": item.item_id,
            "year": item.year,
            "language": item.language,
            "isbn": item.isbn,
            "license": item.license,
            "catalog_item": item.to_dict(),
            "weight": weight,
            "alternative_hits": [],
        }

    def _merge_cards_by_identity(self, cards: list[dict]) -> list[dict]:
        """Deduplicate cards by ``(normalized_title, primary_author)``, attaching ``alternative_hits``."""
        merged_by_key: dict[tuple[str, str], dict] = {}
        ordered_keys: list[tuple[str, str]] = []

        for card in cards:
            key = _dedup_book_key(card.get("title", ""), card.get("author", ""))
            if not key[0]:
                continue
            snapshot = {k: v for k, v in card.items() if k != "alternative_hits"}
            existing = merged_by_key.get(key)
            if existing is None:
                primary = dict(card)
                primary["alternative_hits"] = []
                primary["source_count"] = 1
                merged_by_key[key] = primary
                ordered_keys.append(key)
                continue

            # Backfill cover_url and intro from sibling sources when primary lacks them
            if not existing.get("cover_url") and snapshot.get("cover_url"):
                existing["cover_url"] = snapshot["cover_url"]
            if len(existing.get("intro") or "") < 20 and len(snapshot.get("intro") or "") > len(
                existing.get("intro") or ""
            ):
                existing["intro"] = snapshot["intro"]

            # Avoid adding duplicate alternative hits from the exact same (source_id, book_url)
            same_primary = (
                existing.get("source_id") == snapshot.get("source_id")
                and existing.get("book_url") == snapshot.get("book_url")
            )
            already_alt = any(
                alt.get("source_id") == snapshot.get("source_id")
                and alt.get("book_url") == snapshot.get("book_url")
                for alt in existing["alternative_hits"]
            )
            if not same_primary and not already_alt:
                existing["alternative_hits"].append(snapshot)
                existing["source_count"] = 1 + len(existing["alternative_hits"])

        return [merged_by_key[k] for k in ordered_keys]

    def browse_category(
        self,
        category_key: str = "all",
        *,
        source_id: str = "",
        page: int = 1,
        max_sources: int = 6,
        cancel=None,
        on_partial: Callable[[list[dict], dict[str, int], int, int], None] | None = None,
        fast_budget_s: float | None = None,
        use_cache: bool = True,
        swr_refresh: bool = True,
    ) -> list[dict]:
        """Click-to-browse category discovery without login or search keywords."""
        cancel_fn = _make_cancel_fn(cancel)
        if _is_cancelled(cancel_fn):
            return []

        self._ensure_loaded()
        raw_cat = (category_key or "all").strip().lower()
        cat_key = raw_cat if raw_cat in CATEGORY_LABELS else normalize_category_key(raw_cat)
        target_sid = self._canonical_source_id(source_id)
        safe_page = max(1, int(page or 1))
        cap_sources = max(1, min(int(max_sources or 6), 24))

        # Warm SWR disk cache fast-path (< 50ms) with optional background revalidation
        if use_cache:
            cached_hit = self._read_discover_cache_entry(cat_key, target_sid, safe_page, allow_stale=False)
            if cached_hit is not None:
                cached_items, age_s = cached_hit
                if on_partial is not None and not _is_cancelled(cancel_fn):
                    counts: dict[str, int] = {}
                    for it in cached_items:
                        sid = str(it.get("source_id") or "").strip()
                        if sid:
                            counts[sid] = counts.get(sid, 0) + 1
                    try:
                        on_partial(cached_items, counts, len(counts), len(counts))
                    except Exception as exc:
                        _log.debug("分类缓存 on_partial 回调跳过: %s", exc)
                if swr_refresh and age_s >= DISCOVER_CACHE_REVALIDATE_AFTER_S:
                    self._schedule_category_swr_refresh(cat_key, target_sid, safe_page, cap_sources, fast_budget_s)
                return cached_items

        effective_budget = self._resolve_fast_budget_s(fast_budget_s, default_live_s=FAST_BROWSE_BUDGET_S)
        deadline_mono = (_mono() + effective_budget) if effective_budget is not None else None
        per_source_timeout = FAST_READ_TIMEOUT_S if deadline_mono is not None else 8.0

        legado_tasks: list[tuple[int, dict, str, str]] = []
        now_browse_mono = _mono()
        with self._lock:
            enabled_legado = [
                cfg
                for cfg in self._all_legado_configs_locked()
                if self._is_enabled_locked(cfg["source_id"], bool(cfg.get("enabled", True)))
                and (not target_sid or cfg["source_id"] == target_sid)
            ]
            if not target_sid:
                non_dom_cooled = [
                    cfg
                    for cfg in enabled_legado
                    if self._domain_cooldown_remaining_locked(
                        self._source_domain_locked(cfg["source_id"]), now_browse_mono
                    )
                    <= 0.0
                ]
                if non_dom_cooled:
                    enabled_legado = non_dom_cooled
            enabled_legado.sort(
                key=lambda c: self._source_exec_sort_key_locked(
                    c["source_id"],
                    weight=int(c.get("weight", 50)),
                    preset_latency_ms=c.get("preset_latency_ms", c.get("latency_ms")),
                )
            )

            for idx, cfg in enumerate(enabled_legado):
                cats = cfg.get("categories") if isinstance(cfg.get("categories"), list) else []
                if not cats:
                    continue
                chosen_cat: dict | None = None
                if cat_key == "all":
                    # Spread across genres across top-ranked sources so "全部精选" is diverse
                    chosen_cat = cats[idx % len(cats)] if isinstance(cats[idx % len(cats)], dict) else None
                else:
                    for c in cats:
                        if not isinstance(c, dict):
                            continue
                        sc = str(c.get("standard_cat") or "").strip().lower()
                        if sc == cat_key or normalize_category_key(str(c.get("name") or "")) == cat_key:
                            chosen_cat = c
                            break
                if chosen_cat and str(chosen_cat.get("url") or "").strip():
                    legado_tasks.append((
                        len(legado_tasks),
                        cfg,
                        str(chosen_cat["url"]).strip(),
                        str(chosen_cat.get("standard_cat") or cat_key),
                    ))
                    if len(legado_tasks) >= cap_sources:
                        break

        collected_cards: list[dict] = []
        if legado_tasks:
            workers = min(24, max(1, len(legado_tasks)))
            ordered_results: dict[int, list[dict]] = {}
            source_counts: dict[str, int] = {cfg["source_id"]: 0 for _, cfg, _, _ in legado_tasks}
            wave_cancel_ev = threading.Event()

            def effective_cancel() -> bool:
                return wave_cancel_ev.is_set() or _is_cancelled(cancel_fn)

            started_at: dict[str, float] = {}
            started_lock = threading.Lock()
            finished_sids: set[str] = set()
            responded_count = 0
            total_tasks = len(legado_tasks)
            last_partial_ts = _mono()
            last_partial_hits = -1
            last_partial_responded = -1
            first_partial_sent = False

            def _interleave_results() -> list[dict]:
                buckets = [ordered_results[i] for i in sorted(ordered_results) if ordered_results[i]]
                interleaved: list[dict] = []
                max_len = max((len(b) for b in buckets), default=0)
                for row_i in range(max_len):
                    for b in buckets:
                        if row_i < len(b):
                            interleaved.append(b[row_i])
                return interleaved

            def _maybe_emit_browse_partial(*, force: bool = False) -> None:
                nonlocal last_partial_ts, last_partial_hits, last_partial_responded, first_partial_sent
                if on_partial is None or _is_cancelled(cancel_fn):
                    return
                now = _mono()
                total_raw_hits = sum(source_counts.values())
                has_new_data = (
                    total_raw_hits != last_partial_hits
                    or responded_count != last_partial_responded
                )
                if not has_new_data and not force:
                    return
                should_emit = force
                if not should_emit and not first_partial_sent and total_raw_hits >= PARTIAL_MIN_FIRST_HITS:
                    should_emit = True
                elif not should_emit and (now - last_partial_ts) >= PARTIAL_EMIT_INTERVAL_S and responded_count > 0:
                    should_emit = True
                if not should_emit:
                    return
                merged_snap = self._merge_cards_by_identity(_interleave_results())
                last_partial_ts = now
                last_partial_hits = total_raw_hits
                last_partial_responded = responded_count
                if merged_snap:
                    first_partial_sent = True
                try:
                    on_partial(merged_snap, dict(source_counts), responded_count, total_tasks)
                except Exception as exc:
                    _log.debug("分类浏览 on_partial 回调跳过: %s", exc)

            def _explore_one(order_idx: int, src_cfg: dict, url: str, std_cat: str) -> tuple[int, str, list[dict]]:
                sid = src_cfg["source_id"]
                if effective_cancel():
                    return order_idx, sid, []
                t_start = time.perf_counter()
                with started_lock:
                    started_at[sid] = t_start
                try:
                    engine = self._make_interactive_legado_engine(
                        src_cfg,
                        cancel_fn=effective_cancel,
                        deadline_mono=deadline_mono,
                    )
                    hits = engine.explore(url, page=safe_page, cancel=effective_cancel, timeout=per_source_timeout)
                    cards: list[dict] = []
                    for h in hits or ():
                        card = self._legado_hit_to_card(h, src_cfg, fallback_cat_key=std_cat)
                        if card is not None:
                            cards.append(card)
                    dt_ms = (time.perf_counter() - t_start) * 1000.0
                    err_code = int(getattr(engine, "last_status_code", 0) or 0)
                    err_kind = str(getattr(engine, "last_error_kind", "") or "")
                    if err_code >= 400 or err_kind == "antibot_challenge":
                        self._record_source_timing(
                            sid,
                            dt_ms,
                            ok=False,
                            http_status=err_code,
                            error_reason=err_kind,
                        )
                    else:
                        self._record_source_timing(sid, dt_ms, ok=True)
                    return order_idx, sid, cards
                except InterruptedError:
                    return order_idx, sid, []
                except Exception as exc:
                    dt_ms = (time.perf_counter() - t_start) * 1000.0
                    if not _is_cancelled(cancel_fn):
                        is_to = wave_cancel_ev.is_set() or isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower()
                        self._record_source_timing(sid, dt_ms, ok=False, timed_out=is_to, error_reason=type(exc).__name__)
                    raise

            pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ebook-browse")
            try:
                fut_to_meta = {
                    pool.submit(_explore_one, order_idx, cfg, url, std_cat): (order_idx, cfg["source_id"])
                    for order_idx, cfg, url, std_cat in legado_tasks
                }
                pending = set(fut_to_meta.keys())
                while pending:
                    if _is_cancelled(cancel_fn):
                        wave_cancel_ev.set()
                        break
                    if deadline_mono is not None:
                        rem = deadline_mono - _mono()
                        if rem <= 0.0:
                            wave_cancel_ev.set()
                            break
                        wait_slice = min(rem, 0.08)
                    else:
                        wait_slice = 0.12 if cancel_fn is not None else None

                    done_futs, pending = futures_wait(
                        pending,
                        timeout=wait_slice,
                        return_when=FIRST_COMPLETED,
                    )
                    for fut in done_futs:
                        order_idx, sid = fut_to_meta[fut]
                        finished_sids.add(sid)
                        responded_count += 1
                        try:
                            _, _, cards = fut.result()
                            ordered_results[order_idx] = cards
                            source_counts[sid] = len(cards)
                        except Exception as exc:
                            _log.debug("分类浏览单源失败 (%s): %s", sid, exc)
                            ordered_results[order_idx] = []
                            source_counts[sid] = 0
                    if done_futs or responded_count > 0:
                        _maybe_emit_browse_partial(force=False)
                if responded_count > 0 and not first_partial_sent and sum(source_counts.values()) > 0:
                    _maybe_emit_browse_partial(force=True)
            finally:
                wave_cancel_ev.set()
                if deadline_mono is not None and not _is_cancelled(cancel_fn):
                    now_pc = time.perf_counter()
                    with started_lock:
                        unfinished = [
                            (sid, (now_pc - st) * 1000.0)
                            for sid, st in started_at.items()
                            if sid not in finished_sids
                        ]
                    for sid, dt_ms in unfinished:
                        self._record_source_timing(sid, dt_ms, ok=False, timed_out=True)
                pool.shutdown(wait=False, cancel_futures=True)

            # Interleave hits round-robin across top sources so one site never monopolizes page 1
            collected_cards.extend(_interleave_results())

        # Curated public-domain query fallback for classic / academic / literature (or explicit public source_id)
        need_public_fallback = (
            self._include_public
            and not collected_cards
            and (
                cat_key in ("classic", "academic", "literature", "kehuan", "lishi", "all")
                or target_sid in self._public_providers
                or target_sid in self._opds_providers
            )
        )
        if need_public_fallback and not _is_cancelled(cancel_fn):
            rem_pub = (deadline_mono - _mono()) if deadline_mono is not None else None
            if rem_pub is None or rem_pub >= 0.25:
                collected_cards.extend(
                    self._browse_public_fallback(
                        cat_key,
                        target_sid=target_sid,
                        page=safe_page,
                        max_sources=cap_sources,
                        cancel_fn=cancel_fn,
                        deadline_mono=deadline_mono,
                    )
                )

        merged = self._merge_cards_by_identity(collected_cards)
        if merged and not _is_cancelled(cancel_fn):
            self._write_discover_cache_entry(cat_key, target_sid, safe_page, merged)
        return merged

    def _browse_public_fallback(
        self,
        cat_key: str,
        *,
        target_sid: str,
        page: int,
        max_sources: int,
        cancel_fn,
        deadline_mono: float | None = None,
    ) -> list[dict]:
        spec_by_id = {row[0]: row for row in _ALL_PUBLIC_PROVIDER_SPECS}
        queries: list[tuple[str, str]] = []
        with self._lock:
            if target_sid:
                if target_sid in self._public_providers and self._is_enabled_locked(target_sid, True):
                    default_q = spec_by_id[target_sid][5] if target_sid in spec_by_id else "classic"
                    queries.append((target_sid, default_q))
                elif target_sid in self._opds_providers:
                    row, _ = self._opds_providers[target_sid]
                    if self._is_enabled_locked(target_sid, bool(row.get("enabled", True))):
                        queries.append((target_sid, ""))
            else:
                for sid, q in _CURATED_PUBLIC_QUERIES.get(cat_key, ()):
                    if sid in self._public_providers and self._is_enabled_locked(sid, True):
                        queries.append((sid, q))
                        if len(queries) >= max_sources:
                            break

        if not queries:
            return []

        if deadline_mono is not None:
            rem_now = max(0.3, deadline_mono - _mono())
            timeout_s = min(FAST_READ_TIMEOUT_S, rem_now)
        else:
            timeout_s = 4.5 if self._provider_fetch is None else 8.0
        workers = min(8, len(queries))
        results_by_idx: dict[int, list[dict]] = {}
        wave_cancel_ev = threading.Event()

        def effective_cancel() -> bool:
            return wave_cancel_ev.is_set() or _is_cancelled(cancel_fn)

        def _run_pub(idx: int, sid: str, kw: str) -> tuple[int, list[dict]]:
            if effective_cancel():
                return idx, []
            t_start = time.perf_counter()
            try:
                cards = self._query_single_public_provider(
                    sid,
                    kw,
                    page=page,
                    limit=12,
                    fallback_cat_key=cat_key,
                    timeout=timeout_s,
                    cancel_fn=effective_cancel,
                )
                self._record_source_timing(sid, (time.perf_counter() - t_start) * 1000.0, ok=True)
                return idx, cards
            except Exception:
                if not _is_cancelled(cancel_fn):
                    self._record_source_timing(
                        sid,
                        (time.perf_counter() - t_start) * 1000.0,
                        ok=False,
                        timed_out=wave_cancel_ev.is_set(),
                    )
                raise

        pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ebook-pub-browse")
        try:
            fut_to_idx = {pool.submit(_run_pub, i, sid, kw): i for i, (sid, kw) in enumerate(queries)}
            pending = set(fut_to_idx.keys())
            while pending:
                if _is_cancelled(cancel_fn):
                    wave_cancel_ev.set()
                    break
                if deadline_mono is not None:
                    rem = deadline_mono - _mono()
                    if rem <= 0.0:
                        wave_cancel_ev.set()
                        break
                    wait_slice = min(rem, 0.08)
                else:
                    wait_slice = 0.12 if cancel_fn is not None else None
                done_futs, pending = futures_wait(
                    pending,
                    timeout=wait_slice,
                    return_when=FIRST_COMPLETED,
                )
                for fut in done_futs:
                    try:
                        idx, cards = fut.result()
                        results_by_idx[idx] = cards
                    except Exception as exc:
                        _log.debug("公版分类回退查询跳过: %s", exc)
        finally:
            wave_cancel_ev.set()
            pool.shutdown(wait=False, cancel_futures=True)

        out: list[dict] = []
        for i in sorted(results_by_idx):
            out.extend(results_by_idx[i])
        return out

    def _query_single_public_provider(
        self,
        sid: str,
        query: str,
        *,
        page: int = 1,
        limit: int = 15,
        fallback_cat_key: str = "literature",
        timeout: float = 8.5,
        cancel_fn=None,
    ) -> list[dict]:
        spec_by_id = {row[0]: row for row in _ALL_PUBLIC_PROVIDER_SPECS}
        with self._lock:
            prov = self._public_providers.get(sid)
            opds_entry = self._opds_providers.get(sid)

        if prov is not None and sid in spec_by_id:
            _, disp_name, _, _, fmts, _, weight = spec_by_id[sid]
            cursor = ""
            if page > 1:
                if sid in ("archive_books", "openlibrary"):
                    cursor = str(page)
                elif sid == "arxiv_books":
                    cursor = str((page - 1) * limit)
                else:
                    return []
            search_page = prov.search(
                query,
                cursor=cursor,
                limit=limit,
                cancel=cancel_fn,
                timeout=timeout,
                proxy=self._proxy,
            )
            out: list[dict] = []
            for item in getattr(search_page, "items", ()):
                card = self._catalog_item_to_card(
                    item,
                    source_id=sid,
                    source_name=disp_name,
                    default_formats=fmts,
                    fallback_cat_key=fallback_cat_key,
                    weight=weight,
                )
                if card is not None:
                    out.append(card)
            return out

        if opds_entry is not None:
            _, opds_prov = opds_entry
            if page > 1:
                return []
            search_page = opds_prov.search(
                query,
                cursor="",
                limit=limit,
                cancel=cancel_fn,
                timeout=timeout,
                proxy=self._proxy,
            )
            out = []
            for item in getattr(search_page, "items", ()):
                card = self._catalog_item_to_card(
                    item,
                    source_id=sid,
                    source_name=opds_prov.info.name,
                    default_formats=("EPUB", "PDF"),
                    fallback_cat_key=fallback_cat_key,
                    weight=65,
                )
                if card is not None:
                    out.append(card)
            return out

        return []

    def search_all(
        self,
        query: str,
        *,
        source_id: str = "",
        format_pref: str = "",
        page: int = 1,
        max_workers: int = DEFAULT_SEARCH_MAX_WORKERS,
        cancel=None,
        on_partial: Callable[[list[dict], dict[str, int], int, int], None] | None = None,
        fast_budget_s: float | None = None,
        wave_a_timeout_s: float = WAVE_A_TIMEOUT_S,
        wave_b_timeout_s: float = WAVE_B_TIMEOUT_S,
    ) -> dict:
        """Fan out tiered Wave-A (fast healthy) / Wave-B (slower) search concurrently across enabled sources."""
        t0 = time.perf_counter()
        cancel_fn = _make_cancel_fn(cancel)
        cleaned_query = " ".join(str(query or "").replace("\x00", "").split())
        if not cleaned_query or any(ord(c) < 32 or ord(c) == 127 for c in cleaned_query) or _is_cancelled(cancel_fn):
            return {"items": [], "source_counts": {}, "elapsed_ms": 0}

        self._ensure_loaded()
        target_sid = self._canonical_source_id(source_id)
        fmt_pref_norm = (format_pref or "").strip().lower().lstrip(".")
        safe_page = max(1, int(page or 1))
        pool_workers = max(1, min(int(max_workers or DEFAULT_SEARCH_MAX_WORKERS), 24))

        eff_wave_a_to = max(0.3, float(wave_a_timeout_s or WAVE_A_TIMEOUT_S))
        eff_wave_b_to = max(eff_wave_a_to, float(wave_b_timeout_s or WAVE_B_TIMEOUT_S))
        effective_budget = self._resolve_fast_budget_s(fast_budget_s, default_live_s=FAST_SEARCH_BUDGET_S)
        deadline_mono = (_mono() + effective_budget) if effective_budget is not None else None

        spec_weight_by_id = {row[0]: int(row[6]) for row in _ALL_PUBLIC_PROVIDER_SPECS}
        legado_targets: list[dict] = []
        public_targets: list[str] = []
        legado_keys: dict[str, tuple[int, float, int]] = {}
        public_keys: dict[str, tuple[int, float, int]] = {}
        domain_cooled_sids: set[str] = set()
        now_plan_mono = _mono()

        with self._lock:
            for cfg in self._all_legado_configs_locked():
                sid = cfg["source_id"]
                if target_sid and sid != target_sid:
                    continue
                if not self._is_enabled_locked(sid, bool(cfg.get("enabled", True))):
                    continue
                if not str(cfg.get("searchUrl") or "").strip():
                    continue
                legado_targets.append(cfg)
                legado_keys[sid] = self._source_exec_sort_key_locked(
                    sid,
                    weight=int(c_w if (c_w := cfg.get("weight")) is not None else 50),
                    preset_latency_ms=cfg.get("preset_latency_ms", cfg.get("latency_ms")),
                )
                dom = self._source_domain_locked(sid)
                if self._domain_cooldown_remaining_locked(dom, now_plan_mono) > 0.0:
                    domain_cooled_sids.add(sid)

            if self._include_public:
                for sid, *_ in _ALL_PUBLIC_PROVIDER_SPECS:
                    if target_sid and sid != target_sid:
                        continue
                    if sid in self._public_providers and self._is_enabled_locked(sid, True):
                        public_targets.append(sid)
                        public_keys[sid] = self._source_exec_sort_key_locked(
                            sid,
                            weight=spec_weight_by_id.get(sid, 75),
                            preset_latency_ms=_OPEN_CATALOG_PRESET_LATENCY_MS.get(sid),
                            default_ms=950.0,
                        )
                        dom = self._source_domain_locked(sid)
                        if self._domain_cooldown_remaining_locked(dom, now_plan_mono) > 0.0:
                            domain_cooled_sids.add(sid)
                for sid, (row, _) in self._opds_providers.items():
                    if target_sid and sid != target_sid:
                        continue
                    if self._is_enabled_locked(sid, bool(row.get("enabled", True))):
                        public_targets.append(sid)
                        public_keys[sid] = self._source_exec_sort_key_locked(
                            sid,
                            weight=65,
                            preset_latency_ms=None,
                            default_ms=1100.0,
                        )
                        dom = self._source_domain_locked(sid)
                        if self._domain_cooldown_remaining_locked(dom, now_plan_mono) > 0.0:
                            domain_cooled_sids.add(sid)

            # Rank fast healthy sources first via EWMA latency & cooldown tier (never delete sources)
            legado_targets.sort(key=lambda c: legado_keys[c["source_id"]])
            public_targets.sort(key=lambda sid: public_keys[sid])

        total_configured = len(legado_targets) + len(public_targets)
        if total_configured == 0:
            return {
                "items": [],
                "source_counts": {},
                "elapsed_ms": int(round((time.perf_counter() - t0) * 1000)),
                "wave_schedule": {
                    "wave_a": [],
                    "wave_b": [],
                    "cooldown_skipped": [],
                    "wave_a_timeout_s": eff_wave_a_to,
                    "wave_b_timeout_s": eff_wave_b_to,
                    "wave_a_elapsed_ms": 0,
                },
            }

        source_counts: dict[str, int] = {
            **{cfg["source_id"]: 0 for cfg in legado_targets},
            **{sid: 0 for sid in public_targets},
        }
        cards_by_source: dict[str, list[dict]] = {}

        # Order raw cards preferring higher-weight sources first so merged primary card comes from best source
        ordered_sids = [
            *(cfg["source_id"] for cfg in sorted(legado_targets, key=lambda c: -int(c.get("weight", 50)))),
            *public_targets,
        ]
        q_norm = _norm_title_key(cleaned_query)

        def _relevance_key(card: dict) -> tuple[int, int, int]:
            t_norm = _norm_title_key(card.get("title", ""))
            a_norm = _norm_author_key(card.get("author", ""))
            if q_norm and t_norm == q_norm:
                tier = 0
            elif q_norm and t_norm.startswith(q_norm):
                tier = 1
            elif q_norm and q_norm in t_norm:
                tier = 2
            elif q_norm and a_norm and q_norm in a_norm:
                tier = 3
            else:
                tier = 4
            return (
                tier,
                -int(card.get("source_count", 1)),
                -int(card.get("weight", 50)),
            )

        def _build_merged_snapshot() -> list[dict]:
            raw_cards: list[dict] = []
            for sid in ordered_sids:
                raw_cards.extend(cards_by_source.get(sid, ()))
            merged_now = self._merge_cards_by_identity(raw_cards)
            if fmt_pref_norm:
                merged_now = self._filter_and_prioritize_format(merged_now, fmt_pref_norm)
            merged_now.sort(key=_relevance_key)
            return merged_now

        # Tiered Two-Wave schedule:
        # - Wave-A: healthy low-latency sources run first with timeout=2.2s and zero queue contention
        # - Wave-B: slower / degraded / single-fail probe sources dispatch concurrently right behind Wave-A
        # - Repeatedly failing domains (>= 2 consecutive failures) are bypassed automatically for 10 minutes
        all_ranked: list[tuple[tuple[int, float, int], str, Any, str, bool]] = [
            *(
                (legado_keys[cfg["source_id"]], "legado", cfg, cfg["source_id"], cfg["source_id"] in domain_cooled_sids)
                for cfg in legado_targets
            ),
            *(
                (public_keys[sid], "public", sid, sid, sid in domain_cooled_sids)
                for sid in public_targets
            ),
        ]
        all_ranked.sort(key=lambda entry: entry[0])

        wave_a_tasks, wave_b_tasks, cooldown_skipped = self._partition_ranked_search_waves(
            all_ranked,
            target_sid=target_sid,
            wave_a_limit=WAVE_A_SOURCE_COUNT,
            low_latency_ms=WAVE_A_LOW_LATENCY_MS,
        )
        wave_a_sids = [sid for _, _, sid in wave_a_tasks]
        wave_b_sids = [sid for _, _, sid in wave_b_tasks]
        total_tasks = len(wave_a_tasks) + len(wave_b_tasks)

        wave_cancel_ev = threading.Event()

        def effective_cancel() -> bool:
            return wave_cancel_ev.is_set() or _is_cancelled(cancel_fn)

        started_at: dict[str, float] = {}
        recorded_sids: set[str] = set()
        started_lock = threading.Lock()
        finished_sids: set[str] = set()
        responded_count = 0
        wave_a_done_count = 0
        wave_a_elapsed_ms: int | None = None
        search_start_mono = _mono()
        last_partial_ts = search_start_mono
        last_partial_hits = -1
        last_partial_responded = -1
        first_partial_sent = False

        def _mark_recorded(sid: str) -> None:
            with started_lock:
                recorded_sids.add(sid)

        def _resolve_wave_timeout(wave: str, in_cd: bool) -> tuple[float, float | None]:
            if wave == "A":
                base_to = eff_wave_a_to
                if deadline_mono is not None and effective_budget is not None and effective_budget < base_to:
                    eff_to = min(base_to, max(0.25, deadline_mono - _mono()))
                else:
                    eff_to = base_to
                wave_dl = _mono() + eff_to
                eff_dl = min(deadline_mono, wave_dl) if deadline_mono is not None else wave_dl
                return eff_to, eff_dl

            base_to = min(eff_wave_b_to, 1.15) if in_cd else eff_wave_b_to
            if deadline_mono is not None:
                rem = max(0.25, deadline_mono - _mono())
                eff_to = min(base_to, rem)
                return eff_to, deadline_mono
            return base_to, None

        def _maybe_emit_partial(*, force: bool = False) -> None:
            nonlocal last_partial_ts, last_partial_hits, last_partial_responded, first_partial_sent
            if on_partial is None or _is_cancelled(cancel_fn):
                return
            now = _mono()
            total_raw_hits = sum(source_counts.values())
            has_new_data = (
                total_raw_hits != last_partial_hits
                or responded_count != last_partial_responded
            )
            if not has_new_data and not force:
                return
            should_emit = force
            if not should_emit and not first_partial_sent and total_raw_hits > 0:
                if (
                    total_raw_hits >= PARTIAL_MIN_FIRST_HITS
                    or (now - search_start_mono) >= PARTIAL_FIRST_DEADLINE_S
                    or (len(wave_a_tasks) > 0 and wave_a_done_count >= len(wave_a_tasks))
                ):
                    should_emit = True
            elif not should_emit and (now - last_partial_ts) >= PARTIAL_EMIT_INTERVAL_S and responded_count > 0:
                should_emit = True
            if not should_emit:
                return
            snap = _build_merged_snapshot()
            last_partial_ts = now
            last_partial_hits = total_raw_hits
            last_partial_responded = responded_count
            if snap:
                first_partial_sent = True
            try:
                on_partial(snap, dict(source_counts), responded_count, total_tasks)
            except Exception as exc:
                _log.debug("并发检索 on_partial 回调跳过: %s", exc)

        def _search_legado(cfg: dict, wave: str) -> tuple[str, list[dict]]:
            sid = cfg["source_id"]
            if effective_cancel():
                return sid, []
            t_start = time.perf_counter()
            with started_lock:
                started_at[sid] = t_start
            try:
                in_cd = self.is_source_in_cooldown(sid)
                src_to, task_dl = _resolve_wave_timeout(wave, in_cd)
                engine = self._make_interactive_legado_engine(
                    cfg,
                    cancel_fn=effective_cancel,
                    deadline_mono=task_dl,
                    connect_timeout=min(FAST_CONNECT_TIMEOUT_S, src_to),
                    read_timeout=src_to,
                )
                hits = engine.search(
                    cleaned_query,
                    page=safe_page,
                    cancel=effective_cancel,
                    timeout=src_to,
                )
                out: list[dict] = []
                for h in hits or ():
                    card = self._legado_hit_to_card(h, cfg)
                    if card is not None:
                        out.append(card)
                dt_ms = (time.perf_counter() - t_start) * 1000.0
                err_code = int(getattr(engine, "last_status_code", 0) or 0)
                err_kind = str(getattr(engine, "last_error_kind", "") or "")
                _mark_recorded(sid)
                if err_code >= 400 or err_kind == "antibot_challenge":
                    self._record_source_timing(
                        sid,
                        dt_ms,
                        ok=False,
                        http_status=err_code,
                        error_reason=err_kind,
                    )
                else:
                    self._record_source_timing(sid, dt_ms, ok=True)
                return sid, out
            except InterruptedError:
                return sid, []
            except Exception as exc:
                if not _is_cancelled(cancel_fn):
                    is_to = (
                        wave_cancel_ev.is_set()
                        or isinstance(exc, TimeoutError)
                        or "timeout" in type(exc).__name__.lower()
                    )
                    _mark_recorded(sid)
                    self._record_source_timing(
                        sid,
                        (time.perf_counter() - t_start) * 1000.0,
                        ok=False,
                        timed_out=is_to,
                        error_reason=type(exc).__name__,
                    )
                raise

        def _search_public(sid: str, wave: str) -> tuple[str, list[dict]]:
            if effective_cancel():
                return sid, []
            t_start = time.perf_counter()
            with started_lock:
                started_at[sid] = t_start
            try:
                in_cd = self.is_source_in_cooldown(sid)
                rem_to, _ = _resolve_wave_timeout(wave, in_cd)
                out = self._query_single_public_provider(
                    sid,
                    cleaned_query,
                    page=safe_page,
                    limit=15,
                    timeout=rem_to,
                    cancel_fn=effective_cancel,
                )
                _mark_recorded(sid)
                self._record_source_timing(sid, (time.perf_counter() - t_start) * 1000.0, ok=True)
                return sid, out
            except Exception as exc:
                if not _is_cancelled(cancel_fn):
                    is_to = (
                        wave_cancel_ev.is_set()
                        or isinstance(exc, TimeoutError)
                        or "timeout" in type(exc).__name__.lower()
                    )
                    _mark_recorded(sid)
                    self._record_source_timing(
                        sid,
                        (time.perf_counter() - t_start) * 1000.0,
                        ok=False,
                        timed_out=is_to,
                        error_reason=type(exc).__name__,
                    )
                raise

        pool = ThreadPoolExecutor(
            max_workers=max(1, min(pool_workers, total_tasks)),
            thread_name_prefix="ebook-search",
        )
        try:
            fut_to_meta: dict[Any, tuple[str, str]] = {}

            def _submit_wave(wave_items: list[tuple[str, Any, str]], wave_tag: str) -> set[Any]:
                submitted: set[Any] = set()
                for kind, task_payload, sid in wave_items:
                    if kind == "legado":
                        fut = pool.submit(_search_legado, task_payload, wave_tag)
                    else:
                        fut = pool.submit(_search_public, task_payload, wave_tag)
                    fut_to_meta[fut] = (sid, wave_tag)
                    submitted.add(fut)
                return submitted

            def _drain_completed(done_futs: set[Any]) -> None:
                nonlocal responded_count, wave_a_done_count, wave_a_elapsed_ms
                for fut in done_futs:
                    sid, wave_tag = fut_to_meta[fut]
                    finished_sids.add(sid)
                    responded_count += 1
                    if wave_tag == "A":
                        wave_a_done_count += 1
                        if wave_a_elapsed_ms is None and wave_a_done_count >= len(wave_a_tasks):
                            wave_a_elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
                    try:
                        _, cards = fut.result()
                        source_counts[sid] = len(cards)
                        cards_by_source[sid] = cards
                    except Exception as exc:
                        _log.debug("并发检索源 %s 失败: %s", sid, exc)
                        source_counts[sid] = 0
                        cards_by_source[sid] = []

            # Wave-A: Healthy low-latency sources get immediate priority headstart with timeout=2.2s
            pending = _submit_wave(wave_a_tasks, "A")
            if wave_b_tasks and pending and not _is_cancelled(cancel_fn):
                headstart_s = WAVE_A_HEADSTART_S
                if deadline_mono is not None:
                    headstart_s = min(headstart_s, max(0.01, (deadline_mono - _mono()) * 0.18))
                done_wa, pending = futures_wait(
                    pending,
                    timeout=headstart_s,
                    return_when=FIRST_COMPLETED,
                )
                if done_wa:
                    _drain_completed(done_wa)
                    _maybe_emit_partial(force=False)

            # Wave-B: Dispatch slower sources concurrently right behind Wave-A
            if wave_b_tasks and not _is_cancelled(cancel_fn):
                if deadline_mono is None or _mono() < deadline_mono:
                    pending.update(_submit_wave(wave_b_tasks, "B"))

            while pending:
                if _is_cancelled(cancel_fn):
                    wave_cancel_ev.set()
                    break
                if deadline_mono is not None:
                    rem = deadline_mono - _mono()
                    if rem <= 0.0:
                        wave_cancel_ev.set()
                        break
                    wait_slice = min(rem, 0.04)
                else:
                    wait_slice = 0.04 if (cancel_fn is not None or on_partial is not None) else None

                done_futs, pending = futures_wait(
                    pending,
                    timeout=wait_slice,
                    return_when=FIRST_COMPLETED,
                )
                if done_futs:
                    _drain_completed(done_futs)
                if done_futs or responded_count > 0:
                    _maybe_emit_partial(force=False)
            if responded_count > 0 and not first_partial_sent and sum(source_counts.values()) > 0:
                _maybe_emit_partial(force=True)
        finally:
            wave_cancel_ev.set()
            if deadline_mono is not None and not _is_cancelled(cancel_fn):
                now_pc = time.perf_counter()
                with started_lock:
                    unfinished = [
                        (sid, (now_pc - st) * 1000.0)
                        for sid, st in started_at.items()
                        if sid not in finished_sids and sid not in recorded_sids
                    ]
                for sid, dt_ms in unfinished:
                    self._record_source_timing(sid, dt_ms, ok=False, timed_out=True)
            pool.shutdown(wait=False, cancel_futures=True)

        merged = _build_merged_snapshot()
        elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
        return {
            "items": merged,
            "source_counts": source_counts,
            "elapsed_ms": elapsed_ms,
            "wave_schedule": {
                "wave_a": wave_a_sids,
                "wave_b": wave_b_sids,
                "cooldown_skipped": cooldown_skipped,
                "wave_a_timeout_s": eff_wave_a_to,
                "wave_b_timeout_s": eff_wave_b_to,
                "wave_a_elapsed_ms": wave_a_elapsed_ms if wave_a_elapsed_ms is not None else elapsed_ms,
            },
        }

    @staticmethod
    def _filter_and_prioritize_format(items: list[dict], fmt_pref: str) -> list[dict]:
        target_upper = "在线全本" if fmt_pref in ("online", "stream", "在线", "在线全本") else fmt_pref.upper()
        matched: list[dict] = []
        for item in items:
            fmts_upper = {str(f).upper() for f in (item.get("formats") or ())}
            if target_upper in fmts_upper:
                matched.append(item)
            elif item.get("kind") == "legado" and fmt_pref in ("mobi", "azw3", "md", "html", "fb2"):
                # Legado full-book streams can export offline to all 8 formats
                matched.append(item)
        return matched

    match_chapter_index = staticmethod(match_chapter_index)

    def find_alternate_book_sources(
        self,
        title: str,
        author: str = "",
        current_chapter_title: str = "",
        current_chapter_idx: int = 0,
        exclude_source_id: str = "",
        *,
        pre_attached: Sequence[dict[str, Any]] = (),
        include_public: bool | None = None,
        resolve_toc: bool = False,
        max_results: int = 16,
        max_workers: int = DEFAULT_SEARCH_MAX_WORKERS,
        fast_budget_s: float | None = None,
        cancel: Any = None,
    ) -> list[dict[str, Any]]:
        """Concurrently search active alternate sources across the 91-source pool for mid-chapter switching.

        Matches normalized Traditional/Simplified title + author, excludes ``exclude_source_id``,
        respects active/enabled flags and domain cooldowns without deleting any configured source,
        and aligns the current chapter via ``match_chapter_index`` when TOC data is available or requested.
        """
        cancel_fn = _make_cancel_fn(cancel)
        clean_title = " ".join(str(title or "").replace("\x00", "").split())
        if not clean_title or _is_cancelled(cancel_fn):
            return []

        self._ensure_loaded()
        clean_author = str(author or "").strip()
        clean_ch_title = str(current_chapter_title or "").strip()
        safe_ch_idx = max(0, int(current_chapter_idx or 0))
        excl_sid = self._canonical_source_id(exclude_source_id)
        target_t = _norm_title_key(clean_title)
        target_a = _norm_author_key(clean_author)
        if not target_t:
            return []

        folded_title = _fold_tc_to_sc(clean_title).strip()
        primary_query = folded_title if (folded_title and folded_title != clean_title) else clean_title
        secondary_query = clean_title if primary_query != clean_title else ""

        eff_include_public = (
            bool(include_public)
            if include_public is not None
            else bool(self._include_public and (self._provider_fetch is not None or self._fetch_fn is None))
        )
        effective_budget = self._resolve_fast_budget_s(fast_budget_s, default_live_s=2.8)
        deadline_mono = (_mono() + effective_budget) if effective_budget is not None else None
        pool_workers = max(1, min(int(max_workers or DEFAULT_SEARCH_MAX_WORKERS), 24))
        result_cap = max(1, int(max_results or 16))

        spec_weight_by_id = {row[0]: int(row[6]) for row in _ALL_PUBLIC_PROVIDER_SPECS}
        now_plan_mono = _mono()
        legado_by_id: dict[str, dict] = {}
        ranked_entries: list[tuple[tuple[int, float, int], str, Any, str, bool]] = []
        sort_keys_by_sid: dict[str, tuple[int, float, int]] = {}

        with self._lock:
            for cfg in self._all_legado_configs_locked():
                sid = cfg["source_id"]
                legado_by_id[sid] = cfg
                if excl_sid and sid == excl_sid:
                    continue
                if not self._is_enabled_locked(sid, bool(cfg.get("enabled", True))):
                    continue
                if not str(cfg.get("searchUrl") or "").strip():
                    continue
                skey = self._source_exec_sort_key_locked(
                    sid,
                    weight=int(c_w if (c_w := cfg.get("weight")) is not None else 50),
                    preset_latency_ms=cfg.get("preset_latency_ms", cfg.get("latency_ms")),
                )
                sort_keys_by_sid[sid] = skey
                dom = self._source_domain_locked(sid)
                dom_cool = self._domain_cooldown_remaining_locked(dom, now_plan_mono) > 0.0
                ranked_entries.append((skey, "legado", cfg, sid, dom_cool))

            if eff_include_public:
                for sid, *_ in _ALL_PUBLIC_PROVIDER_SPECS:
                    if excl_sid and sid == excl_sid:
                        continue
                    if sid in self._public_providers and self._is_enabled_locked(sid, True):
                        skey = self._source_exec_sort_key_locked(
                            sid,
                            weight=spec_weight_by_id.get(sid, 75),
                            preset_latency_ms=_OPEN_CATALOG_PRESET_LATENCY_MS.get(sid),
                            default_ms=950.0,
                        )
                        sort_keys_by_sid[sid] = skey
                        dom = self._source_domain_locked(sid)
                        dom_cool = self._domain_cooldown_remaining_locked(dom, now_plan_mono) > 0.0
                        ranked_entries.append((skey, "public", sid, sid, dom_cool))
                for sid, (row, _) in self._opds_providers.items():
                    if excl_sid and sid == excl_sid:
                        continue
                    if self._is_enabled_locked(sid, bool(row.get("enabled", True))):
                        skey = self._source_exec_sort_key_locked(
                            sid,
                            weight=65,
                            preset_latency_ms=None,
                            default_ms=1100.0,
                        )
                        sort_keys_by_sid[sid] = skey
                        dom = self._source_domain_locked(sid)
                        dom_cool = self._domain_cooldown_remaining_locked(dom, now_plan_mono) > 0.0
                        ranked_entries.append((skey, "public", sid, sid, dom_cool))

        best_by_sid: dict[str, dict[str, Any]] = {}
        best_lock = threading.Lock()

        def _consider_candidate(entry: dict[str, Any]) -> None:
            sid = self._canonical_source_id(str(entry.get("source_id") or entry.get("provider_id") or ""))
            b_url = str(entry.get("book_url") or entry.get("source_url") or "").strip()
            if not sid or (excl_sid and sid == excl_sid) or not b_url:
                return
            kind = str(entry.get("kind") or "legado").strip().lower()
            if kind != "legado" and not eff_include_public:
                return
            ok, score = _match_alternate_title_author(
                str(entry.get("title") or clean_title),
                str(entry.get("author") or ""),
                target_t,
                target_a,
            )
            if not ok:
                return
            cand = dict(entry)
            cand["source_id"] = sid
            cand["book_url"] = b_url
            cand["kind"] = kind or "legado"
            cand["match_score"] = int(score)
            cand["current_chapter_title"] = clean_ch_title
            cand["current_chapter_idx"] = safe_ch_idx
            metrics = self.get_source_runtime_metrics(sid)
            ema_ms = metrics.get("ema_ms")
            if isinstance(ema_ms, (int, float)):
                cand["latency_ms"] = int(round(ema_ms))
            elif sid in legado_by_id:
                preset_lat = legado_by_id[sid].get("preset_latency_ms")
                if isinstance(preset_lat, (int, float)):
                    cand["latency_ms"] = int(round(preset_lat))
            existing_toc = cand.get("toc") or cand.get("chapters")
            if isinstance(existing_toc, Sequence) and not isinstance(existing_toc, (str, bytes, bytearray)) and existing_toc:
                m_idx = match_chapter_index(existing_toc, clean_ch_title, safe_ch_idx)
                cand["matched_chapter_idx"] = m_idx
                cand["matched_chapter_title"] = _toc_entry_title(existing_toc[m_idx])
                cand["total_chapters"] = len(existing_toc)
            with best_lock:
                prev = best_by_sid.get(sid)
                if prev is None or int(cand["match_score"]) > int(prev.get("match_score", 0)):
                    best_by_sid[sid] = cand

        for pre in pre_attached or ():
            if isinstance(pre, dict):
                _consider_candidate(pre)

        ranked_entries.sort(key=lambda entry: entry[0])
        wave_a_tasks, wave_b_tasks, _skipped = self._partition_ranked_search_waves(
            ranked_entries,
            target_sid="",
            wave_a_limit=WAVE_A_SOURCE_COUNT,
            low_latency_ms=WAVE_A_LOW_LATENCY_MS,
        )
        all_tasks = [*wave_a_tasks, *wave_b_tasks]

        if all_tasks and not _is_cancelled(cancel_fn):
            wave_cancel_ev = threading.Event()

            def eff_cancel() -> bool:
                return wave_cancel_ev.is_set() or _is_cancelled(cancel_fn)

            def _search_alt_task(kind: str, payload: Any, sid: str, wave_tag: str) -> None:
                if eff_cancel():
                    return
                if deadline_mono is not None and _mono() >= deadline_mono:
                    return
                base_to = WAVE_A_TIMEOUT_S if wave_tag == "A" else WAVE_B_TIMEOUT_S
                if deadline_mono is not None:
                    src_to = min(base_to, max(0.25, deadline_mono - _mono()))
                else:
                    src_to = base_to
                t_start = time.perf_counter()
                if kind == "legado":
                    cfg = payload
                    try:
                        engine = self._make_interactive_legado_engine(
                            cfg,
                            cancel_fn=eff_cancel,
                            deadline_mono=deadline_mono,
                            connect_timeout=min(FAST_CONNECT_TIMEOUT_S, src_to),
                            read_timeout=src_to,
                        )
                        hits = _call_with_supported_kwargs(
                            engine.search,
                            primary_query,
                            page=1,
                            cancel=eff_cancel,
                            timeout=src_to,
                        )
                        matched_any = False
                        for h in hits or ():
                            card = self._legado_hit_to_card(h, cfg)
                            if card is None:
                                continue
                            ok_m, _ = _match_alternate_title_author(
                                str(card.get("title") or ""),
                                str(card.get("author") or ""),
                                target_t,
                                target_a,
                            )
                            if ok_m:
                                matched_any = True
                                _consider_candidate(card)
                        if not matched_any and secondary_query and not eff_cancel():
                            rem_s = (deadline_mono - _mono()) if deadline_mono is not None else src_to
                            if rem_s > 0.15:
                                hits2 = _call_with_supported_kwargs(
                                    engine.search,
                                    secondary_query,
                                    page=1,
                                    cancel=eff_cancel,
                                    timeout=min(src_to, max(0.25, rem_s)),
                                )
                                for h in hits2 or ():
                                    card = self._legado_hit_to_card(h, cfg)
                                    if card is not None:
                                        _consider_candidate(card)
                        dt_ms = max(1.0, (time.perf_counter() - t_start) * 1000.0)
                        err_code = int(getattr(engine, "last_status_code", 0) or 0)
                        err_kind = str(getattr(engine, "last_error_kind", "") or "")
                        if err_code >= 400 or err_kind == "antibot_challenge":
                            self._record_source_timing(
                                sid,
                                dt_ms,
                                ok=False,
                                http_status=err_code,
                                error_reason=err_kind,
                            )
                        else:
                            self._record_source_timing(sid, dt_ms, ok=True)
                    except InterruptedError:
                        return
                    except Exception as exc:
                        if not _is_cancelled(cancel_fn):
                            is_to = isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower()
                            self._record_source_timing(
                                sid,
                                max(1.0, (time.perf_counter() - t_start) * 1000.0),
                                ok=False,
                                timed_out=is_to,
                                error_reason=type(exc).__name__,
                            )
                        _log.debug("换源并发检索 %s 失败: %s", sid, exc)
                else:
                    try:
                        cards = self._query_single_public_provider(
                            sid,
                            primary_query,
                            page=1,
                            limit=8,
                            timeout=src_to,
                            cancel_fn=eff_cancel,
                        )
                        for card in cards or ():
                            _consider_candidate(card)
                        self._record_source_timing(
                            sid,
                            max(1.0, (time.perf_counter() - t_start) * 1000.0),
                            ok=True,
                        )
                    except Exception as exc:
                        if not _is_cancelled(cancel_fn):
                            is_to = isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower()
                            self._record_source_timing(
                                sid,
                                max(1.0, (time.perf_counter() - t_start) * 1000.0),
                                ok=False,
                                timed_out=is_to,
                                error_reason=type(exc).__name__,
                            )
                        _log.debug("换源公版源检索 %s 失败: %s", sid, exc)

            pool = ThreadPoolExecutor(
                max_workers=max(1, min(pool_workers, len(all_tasks))),
                thread_name_prefix="ebook-alt-switch",
            )
            try:
                pending = {
                    pool.submit(_search_alt_task, k, p, s, "A") for k, p, s in wave_a_tasks
                }
                if wave_b_tasks and pending and not _is_cancelled(cancel_fn):
                    hs = WAVE_A_HEADSTART_S
                    if deadline_mono is not None:
                        hs = min(hs, max(0.01, (deadline_mono - _mono()) * 0.18))
                    _done_a, pending = futures_wait(pending, timeout=hs, return_when=FIRST_COMPLETED)
                if wave_b_tasks and not _is_cancelled(cancel_fn):
                    if deadline_mono is None or _mono() < deadline_mono:
                        pending.update(
                            pool.submit(_search_alt_task, k, p, s, "B") for k, p, s in wave_b_tasks
                        )
                while pending:
                    if _is_cancelled(cancel_fn):
                        wave_cancel_ev.set()
                        break
                    if deadline_mono is not None:
                        rem = deadline_mono - _mono()
                        if rem <= 0.0:
                            wave_cancel_ev.set()
                            break
                        wait_s = min(rem, 0.04)
                    else:
                        wait_s = 0.04 if cancel_fn is not None else None
                    _done, pending = futures_wait(pending, timeout=wait_s, return_when=FIRST_COMPLETED)
            finally:
                wave_cancel_ev.set()
                pool.shutdown(wait=False, cancel_futures=True)

        with best_lock:
            candidates = list(best_by_sid.values())

        def _rank_key(cand: dict[str, Any]) -> tuple[int, int, int, float, int]:
            sid = str(cand.get("source_id") or "")
            is_legado = 0 if str(cand.get("kind") or "legado").lower() == "legado" else 1
            m_score = int(cand.get("match_score") or 0)
            skey = sort_keys_by_sid.get(sid, (1, 1800.0, -int(cand.get("weight", 50))))
            return (is_legado, -m_score, skey[0], skey[1], -int(cand.get("weight", 50)))

        candidates.sort(key=_rank_key)
        ranked_out = candidates[:result_cap]

        if resolve_toc and ranked_out and not _is_cancelled(cancel_fn):
            toc_targets = [
                c
                for c in ranked_out
                if str(c.get("kind") or "legado").lower() == "legado"
                and not c.get("toc")
                and c.get("source_id") in legado_by_id
            ][:8]
            if toc_targets:
                toc_budget_s = 2.6 if self._is_live_mode() else 8.0
                toc_deadline = _mono() + toc_budget_s
                toc_cancel_ev = threading.Event()

                def toc_cancel_fn() -> bool:
                    return toc_cancel_ev.is_set() or _is_cancelled(cancel_fn)

                def _resolve_one_toc(cand: dict[str, Any]) -> None:
                    sid = str(cand.get("source_id") or "")
                    cfg = legado_by_id.get(sid)
                    b_url = str(cand.get("book_url") or "").strip()
                    if cfg is None or not b_url or toc_cancel_fn():
                        return
                    rem = toc_deadline - _mono()
                    if rem <= 0.05:
                        return
                    eng = (
                        self._make_interactive_legado_engine(
                            cfg,
                            cancel_fn=toc_cancel_fn,
                            deadline_mono=toc_deadline,
                            connect_timeout=min(1.2, max(0.3, rem)),
                            read_timeout=min(2.4, max(0.4, rem)),
                        )
                        if self._is_live_mode()
                        else self._make_legado_engine(cfg)
                    )
                    try:
                        _, toc_list = _call_with_supported_kwargs(
                            eng.fetch_book_info_and_toc,
                            b_url,
                            cancel=toc_cancel_fn,
                            timeout=min(2.6 if self._is_live_mode() else 8.0, max(0.4, rem)),
                        )
                        if toc_list:
                            toc_refs = list(toc_list)
                            m_idx = match_chapter_index(toc_refs, clean_ch_title, safe_ch_idx)
                            cand["toc"] = toc_refs
                            cand["total_chapters"] = len(toc_refs)
                            cand["matched_chapter_idx"] = m_idx
                            cand["matched_chapter_title"] = _toc_entry_title(toc_refs[m_idx])
                    except Exception as exc:
                        _log.debug("换源预拉取目录跳过 (%s): %s", sid, exc)

                toc_pool = ThreadPoolExecutor(
                    max_workers=max(1, min(6, len(toc_targets))),
                    thread_name_prefix="ebook-alt-toc",
                )
                try:
                    t_pending = {toc_pool.submit(_resolve_one_toc, c) for c in toc_targets}
                    while t_pending:
                        if _is_cancelled(cancel_fn):
                            toc_cancel_ev.set()
                            break
                        rem = toc_deadline - _mono()
                        if rem <= 0.0:
                            toc_cancel_ev.set()
                            break
                        _done_t, t_pending = futures_wait(
                            t_pending,
                            timeout=min(rem, 0.05),
                            return_when=FIRST_COMPLETED,
                        )
                finally:
                    toc_cancel_ev.set()
                    toc_pool.shutdown(wait=False, cancel_futures=True)

                ranked_out.sort(
                    key=lambda c: (0 if c.get("toc") else 1, *_rank_key(c))
                )

        return ranked_out

    def find_alternative_sources(
        self,
        title: str,
        author: str = "",
        exclude_source_id: str = "",
        *,
        current_chapter_title: str = "",
        current_chapter_idx: int = 0,
        cancel: Any = None,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        """Compatibility alias forwarding to ``find_alternate_book_sources``."""
        return self.find_alternate_book_sources(
            title,
            author,
            current_chapter_title,
            current_chapter_idx,
            exclude_source_id,
            cancel=cancel,
            **kwargs,
        )

    def open_online_session(
        self,
        item: dict,
        store: EbookStore,
        *,
        cancel=None,
    ) -> EbookStreamSession:
        """Create an ``EbookStreamSession`` wired with cross-source chapter healing and cover enrichment."""
        if not isinstance(item, dict):
            raise ValueError("打开在线阅读会话需要有效的书籍条目字典")

        cancel_fn = _make_cancel_fn(cancel)
        if _is_cancelled(cancel_fn):
            raise InterruptedError("打开在线阅读会话已取消")

        self._ensure_loaded()
        from .ebook_legado_engine import LegadoBookHit
        from .ebook_stream_reader import EbookStreamSession

        is_live = self._is_live_mode()

        candidates: list[dict] = [item]
        for alt in item.get("alternative_hits") or ():
            if isinstance(alt, dict):
                candidates.append(alt)

        with self._lock:
            legado_by_id = {cfg["source_id"]: cfg for cfg in self._all_legado_configs_locked()}
            other_enabled_legado = [
                cfg
                for cfg in self._all_legado_configs_locked()
                if self._is_enabled_locked(cfg["source_id"], bool(cfg.get("enabled", True)))
                and str(cfg.get("searchUrl") or "").strip()
            ]

        # Keep primary candidate first when healthy; move cooled candidates behind healthy sibling hits
        non_cooled_cands: list[dict] = []
        cooled_cands: list[dict] = []
        for cand in candidates:
            c_sid = str(cand.get("source_id") or cand.get("provider_id") or "").strip()
            if c_sid and self.is_source_in_cooldown(c_sid):
                cooled_cands.append(cand)
            else:
                non_cooled_cands.append(cand)
        ordered_candidates = non_cooled_cands + cooled_cands

        primary_engine = None
        primary_meta: BookMetadata | None = None
        primary_toc = None
        primary_sid = ""
        primary_book_url = ""
        last_error: Exception | None = None
        tried_direct_sids: set[str] = set()
        failed_direct_sids: set[str] = set()

        def _match_hit_by_key(hits_seq, target_k: tuple[str, str]):
            for h in hits_seq or ():
                h_key = _dedup_book_key(
                    str(getattr(h, "title", "") or ""),
                    str(getattr(h, "author", "") or ""),
                )
                if h_key[0] == target_k[0] and (
                    not target_k[1] or not h_key[1] or h_key[1] == target_k[1]
                ):
                    return h
            return None

        # Try direct candidates first, failing over to sibling hits and recording timing/cooldown
        for cand in ordered_candidates:
            if _is_cancelled(cancel_fn):
                raise InterruptedError("打开在线阅读会话已取消")
            sid = str(cand.get("source_id") or cand.get("provider_id") or "").strip()
            book_url = str(cand.get("book_url") or cand.get("source_url") or "").strip()
            cfg = legado_by_id.get(sid)
            if cfg is None or not book_url:
                continue
            tried_direct_sids.add(sid)
            if is_live:
                engine = self._make_interactive_legado_engine(
                    cfg,
                    cancel_fn=cancel_fn,
                    deadline_mono=_mono() + 3.6,
                    connect_timeout=1.4,
                    read_timeout=3.0,
                )
                toc_timeout = 3.6
            else:
                engine = self._make_legado_engine(cfg)
                toc_timeout = 15.0
            fb_hit = LegadoBookHit(
                source_id=sid,
                source_name=str(cfg["bookSourceName"]),
                title=str(cand.get("title") or item.get("title") or ""),
                author=str(cand.get("author") or item.get("author") or ""),
                book_url=book_url,
                cover_url=str(cand.get("cover_url") or item.get("cover_url") or ""),
                kind=str(cand.get("category") or item.get("category") or ""),
                intro=str(cand.get("intro") or item.get("intro") or ""),
                latest_chapter=str(cand.get("latest_chapter") or ""),
            )
            t_cand = _mono()
            try:
                meta, toc = _call_with_supported_kwargs(
                    engine.fetch_book_info_and_toc,
                    book_url,
                    fallback_hit=fb_hit,
                    cancel=cancel_fn,
                    timeout=toc_timeout,
                )
                dt_ms = max(1.0, (_mono() - t_cand) * 1000.0)
                err_code = int(getattr(engine, "last_status_code", 0) or 0)
                err_kind = str(getattr(engine, "last_error_kind", "") or "")
                if toc:
                    self._record_source_timing(sid, dt_ms, ok=True)
                    primary_engine = self._detach_probe_fetch_fn(engine)
                    primary_meta = meta
                    primary_toc = list(toc)
                    primary_sid = sid
                    primary_book_url = book_url
                    break
                failed_direct_sids.add(sid)
                self._record_source_timing(
                    sid,
                    dt_ms,
                    ok=False,
                    http_status=err_code,
                    error_reason=err_kind or "empty_toc",
                )
            except InterruptedError:
                if _is_cancelled(cancel_fn):
                    raise
                dt_ms = max(1.0, (_mono() - t_cand) * 1000.0)
                failed_direct_sids.add(sid)
                self._record_source_timing(sid, dt_ms, ok=False, error_reason="InterruptedError")
                last_error = InterruptedError("书源目录请求中断")
            except Exception as exc:
                if _is_cancelled(cancel_fn):
                    raise InterruptedError("打开在线阅读会话已取消") from exc
                dt_ms = max(1.0, (_mono() - t_cand) * 1000.0)
                err_code = int(getattr(engine, "last_status_code", 0) or 0)
                err_kind = str(getattr(engine, "last_error_kind", "") or "")
                is_to = isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower()
                failed_direct_sids.add(sid)
                self._record_source_timing(
                    sid,
                    dt_ms,
                    ok=False,
                    timed_out=is_to,
                    http_status=err_code,
                    error_reason=err_kind or type(exc).__name__,
                )
                last_error = exc
                _log.warning("书源 %s 获取目录失败，尝试跨源回退: %s", sid, exc)

        # Parallel Wave-A cross-source TOC rescue (bounded wall-clock budget, FIRST_COMPLETED early exit)
        if primary_engine is None and item.get("title") and other_enabled_legado and not _is_cancelled(cancel_fn):
            title_q = str(item["title"]).strip()
            folded_title_q = _fold_tc_to_sc(title_q)
            target_key = _dedup_book_key(title_q, str(item.get("author") or ""))
            if title_q:
                with self._lock:
                    ranked_rescue = sorted(
                        other_enabled_legado,
                        key=lambda c: (
                            1 if c["source_id"] in tried_direct_sids else 0,
                            self._source_exec_sort_key_locked(
                                c["source_id"],
                                weight=int(c.get("weight", 50)),
                                preset_latency_ms=c.get("preset_latency_ms", c.get("latency_ms")),
                            ),
                        ),
                    )
                non_cooled_rescue = [
                    c for c in ranked_rescue if not self.is_source_in_cooldown(c["source_id"])
                ]
                cooled_rescue = [
                    c for c in ranked_rescue if self.is_source_in_cooldown(c["source_id"])
                ]
                rescue_cfgs = (non_cooled_rescue + cooled_rescue)[:10]

                if rescue_cfgs:
                    rescue_budget_s = 2.8 if is_live else 8.0
                    rescue_deadline = _mono() + rescue_budget_s
                    rescue_cancel_ev = threading.Event()

                    def rescue_cancel_fn() -> bool:
                        return rescue_cancel_ev.is_set() or _is_cancelled(cancel_fn)

                    def _rescue_one(cfg: dict):
                        sid = cfg["source_id"]
                        if rescue_cancel_fn():
                            return None
                        rem_s = rescue_deadline - _mono()
                        if rem_s <= 0.05:
                            return None
                        if is_live:
                            eng = self._make_interactive_legado_engine(
                                cfg,
                                cancel_fn=rescue_cancel_fn,
                                deadline_mono=rescue_deadline,
                                connect_timeout=min(1.2, max(0.3, rem_s)),
                                read_timeout=min(2.4, max(0.4, rem_s)),
                            )
                            search_to = min(2.4, max(0.4, rem_s))
                        else:
                            eng = self._make_legado_engine(cfg)
                            search_to = min(6.5, max(0.4, rem_s))
                        t_w = _mono()
                        try:
                            hits = _call_with_supported_kwargs(
                                eng.search,
                                title_q,
                                page=1,
                                cancel=rescue_cancel_fn,
                                timeout=search_to,
                            )
                            chosen_hit = _match_hit_by_key(hits, target_key)
                            if (
                                chosen_hit is None
                                and folded_title_q
                                and folded_title_q != title_q
                                and not rescue_cancel_fn()
                            ):
                                rem_retry = rescue_deadline - _mono()
                                if rem_retry > 0.08:
                                    hits_sc = _call_with_supported_kwargs(
                                        eng.search,
                                        folded_title_q,
                                        page=1,
                                        cancel=rescue_cancel_fn,
                                        timeout=min(search_to, max(0.35, rem_retry)),
                                    )
                                    chosen_hit = _match_hit_by_key(hits_sc, target_key)
                            if chosen_hit is not None and not rescue_cancel_fn():
                                rem_toc = rescue_deadline - _mono()
                                if rem_toc <= 0.05:
                                    return None
                                toc_to = min(2.6 if is_live else 8.0, max(0.4, rem_toc))
                                meta, toc = _call_with_supported_kwargs(
                                    eng.fetch_book_info_and_toc,
                                    chosen_hit.book_url,
                                    fallback_hit=chosen_hit,
                                    cancel=rescue_cancel_fn,
                                    timeout=toc_to,
                                )
                                dt_ms = max(1.0, (_mono() - t_w) * 1000.0)
                                if toc:
                                    self._record_source_timing(sid, dt_ms, ok=True)
                                    return (
                                        self._detach_probe_fetch_fn(eng),
                                        meta,
                                        list(toc),
                                        sid,
                                        chosen_hit.book_url,
                                    )
                                if not rescue_cancel_fn():
                                    self._record_source_timing(
                                        sid,
                                        dt_ms,
                                        ok=False,
                                        http_status=int(getattr(eng, "last_status_code", 0) or 0),
                                        error_reason=str(getattr(eng, "last_error_kind", "") or "empty_toc"),
                                    )
                            else:
                                err_code = int(getattr(eng, "last_status_code", 0) or 0)
                                err_kind = str(getattr(eng, "last_error_kind", "") or "")
                                if (err_code >= 400 or err_kind == "antibot_challenge") and not rescue_cancel_fn():
                                    self._record_source_timing(
                                        sid,
                                        max(1.0, (_mono() - t_w) * 1000.0),
                                        ok=False,
                                        http_status=err_code,
                                        error_reason=err_kind,
                                    )
                            return None
                        except InterruptedError:
                            return None
                        except Exception as exc:
                            if not rescue_cancel_fn():
                                is_to = isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower()
                                self._record_source_timing(
                                    sid,
                                    max(1.0, (_mono() - t_w) * 1000.0),
                                    ok=False,
                                    timed_out=is_to,
                                    http_status=int(getattr(eng, "last_status_code", 0) or 0),
                                    error_reason=str(getattr(eng, "last_error_kind", "") or type(exc).__name__),
                                )
                            raise

                    rescue_pool = ThreadPoolExecutor(
                        max_workers=max(1, min(8, len(rescue_cfgs))),
                        thread_name_prefix="ebook-open-rescue",
                    )
                    try:
                        pending_rescue = {rescue_pool.submit(_rescue_one, cfg) for cfg in rescue_cfgs}
                        while pending_rescue:
                            if _is_cancelled(cancel_fn):
                                rescue_cancel_ev.set()
                                raise InterruptedError("打开在线阅读会话已取消")
                            rem_wait = rescue_deadline - _mono()
                            if rem_wait <= 0.0:
                                rescue_cancel_ev.set()
                                break
                            wait_slice = min(rem_wait, 0.05) if cancel_fn is not None else min(rem_wait, 0.25)
                            done_futs, pending_rescue = futures_wait(
                                pending_rescue,
                                timeout=wait_slice,
                                return_when=FIRST_COMPLETED,
                            )
                            for fut in done_futs:
                                try:
                                    res = fut.result()
                                except InterruptedError:
                                    if _is_cancelled(cancel_fn):
                                        rescue_cancel_ev.set()
                                        raise
                                    continue
                                except Exception as exc:
                                    last_error = exc
                                    continue
                                if res is not None:
                                    (
                                        primary_engine,
                                        primary_meta,
                                        primary_toc,
                                        primary_sid,
                                        primary_book_url,
                                    ) = res
                                    rescue_cancel_ev.set()
                                    pending_rescue.clear()
                                    break
                    finally:
                        rescue_cancel_ev.set()
                        rescue_pool.shutdown(wait=False, cancel_futures=True)

        if _is_cancelled(cancel_fn):
            raise InterruptedError("打开在线阅读会话已取消")

        if primary_engine is None or primary_meta is None or primary_toc is None:
            if last_error is not None:
                raise ValueError(f"无法打开在线章节目录：{last_error}") from last_error
            raise ValueError("未找到可用的在线章节书源或书籍地址")

        # Enrich metadata with card fields & sibling cover URLs
        best_cover_url = (primary_meta.cover_url or "").strip() or str(item.get("cover_url") or "").strip()
        if not best_cover_url:
            for cand in candidates:
                cu = str(cand.get("cover_url") or "").strip()
                if cu:
                    best_cover_url = cu
                    break

        best_desc = (primary_meta.description or "").strip() or str(item.get("intro") or "").strip()
        raw_cat = (primary_meta.category or "").strip() or str(
            item.get("category_key") or item.get("category") or ""
        ).strip()
        norm_cat = normalize_category_key(raw_cat) if raw_cat else "literature"
        active_cfg = legado_by_id.get(primary_sid, {})

        primary_meta = replace(
            primary_meta,
            title=(primary_meta.title or "").strip() or str(item.get("title") or "未命名书籍"),
            category=norm_cat,
            description=best_desc,
            source_id=primary_sid,
            source_name=(
                (primary_meta.source_name or "").strip()
                or str(active_cfg.get("bookSourceName") or primary_sid)
            ),
            source_url=(primary_meta.source_url or "").strip() or primary_book_url,
            cover_url=best_cover_url,
            format_hint="stream",
        )

        # Lazy memoized bounded-parallel cross-source backup engines provider for chapter self-healing
        alt_lock = threading.Lock()
        cached_alt_engines: list | None = None

        def _alternative_engines_fn():
            nonlocal cached_alt_engines
            if _is_cancelled(cancel_fn):
                return []
            with alt_lock:
                if cached_alt_engines is not None:
                    return list(cached_alt_engines)

                backups: list = []
                used_sids: set[str] = {primary_sid, *failed_direct_sids}

                # 1) Pre-matched alternative_hits from federated search / category browse (parallel, bounded)
                pre_items: list[tuple[str, str, dict, dict]] = []
                for cand in ordered_candidates:
                    sid = str(cand.get("source_id") or "").strip()
                    b_url = str(cand.get("book_url") or "").strip()
                    if not sid or sid in used_sids or not b_url:
                        continue
                    cfg = legado_by_id.get(sid)
                    if cfg is None:
                        continue
                    used_sids.add(sid)
                    pre_items.append((sid, b_url, cfg, cand))
                pre_items.sort(key=lambda entry: 1 if self.is_source_in_cooldown(entry[0]) else 0)

                if pre_items and not _is_cancelled(cancel_fn):
                    pre_budget_s = 2.4 if is_live else 8.0
                    pre_deadline = _mono() + pre_budget_s
                    pre_cancel_ev = threading.Event()

                    def pre_cancel_fn() -> bool:
                        return pre_cancel_ev.is_set() or _is_cancelled(cancel_fn)

                    def _load_prematched(entry: tuple[str, str, dict, dict]):
                        sid, b_url, cfg, cand = entry
                        if pre_cancel_fn():
                            return None
                        rem_s = pre_deadline - _mono()
                        if rem_s <= 0.05:
                            return None
                        if is_live:
                            eng = self._make_interactive_legado_engine(
                                cfg,
                                cancel_fn=pre_cancel_fn,
                                deadline_mono=pre_deadline,
                                connect_timeout=min(1.2, max(0.3, rem_s)),
                                read_timeout=min(2.2, max(0.4, rem_s)),
                            )
                            to = min(2.2, max(0.4, rem_s))
                        else:
                            eng = self._make_legado_engine(cfg)
                            to = min(10.0, max(0.4, rem_s))
                        fb = LegadoBookHit(
                            source_id=sid,
                            source_name=str(cfg["bookSourceName"]),
                            title=primary_meta.title,
                            author=primary_meta.primary_author,
                            book_url=b_url,
                            cover_url=str(cand.get("cover_url") or ""),
                        )
                        t_p = _mono()
                        try:
                            _, alt_toc = _call_with_supported_kwargs(
                                eng.fetch_book_info_and_toc,
                                b_url,
                                fallback_hit=fb,
                                cancel=pre_cancel_fn,
                                timeout=to,
                            )
                            if alt_toc:
                                self._record_source_timing(sid, max(1.0, (_mono() - t_p) * 1000.0), ok=True)
                                return (self._detach_probe_fetch_fn(eng), list(alt_toc))
                        except InterruptedError:
                            return None
                        except Exception as exc:
                            if not pre_cancel_fn():
                                is_to = isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower()
                                self._record_source_timing(
                                    sid,
                                    max(1.0, (_mono() - t_p) * 1000.0),
                                    ok=False,
                                    timed_out=is_to,
                                    http_status=int(getattr(eng, "last_status_code", 0) or 0),
                                    error_reason=str(getattr(eng, "last_error_kind", "") or type(exc).__name__),
                                )
                            _log.debug("备用书源 %s 目录加载跳过: %s", sid, exc)
                        return None

                    pre_pool = ThreadPoolExecutor(
                        max_workers=max(1, min(4, len(pre_items))),
                        thread_name_prefix="ebook-alt-pre",
                    )
                    try:
                        pending_pre = {pre_pool.submit(_load_prematched, entry) for entry in pre_items}
                        while pending_pre:
                            if _is_cancelled(cancel_fn):
                                pre_cancel_ev.set()
                                break
                            rem_wait = pre_deadline - _mono()
                            if rem_wait <= 0.0:
                                pre_cancel_ev.set()
                                break
                            wait_slice = min(rem_wait, 0.05) if cancel_fn is not None else min(rem_wait, 0.25)
                            done_pre, pending_pre = futures_wait(
                                pending_pre,
                                timeout=wait_slice,
                                return_when=FIRST_COMPLETED,
                            )
                            for fut in done_pre:
                                try:
                                    pair = fut.result()
                                except Exception:
                                    pair = None
                                if pair is not None:
                                    backups.append(pair)
                                    if len(backups) >= 3:
                                        pre_cancel_ev.set()
                                        pending_pre.clear()
                                        break
                    finally:
                        pre_cancel_ev.set()
                        pre_pool.shutdown(wait=False, cancel_futures=True)

                # 2) Bounded parallel on-demand discovery (top 8 healthy non-cooled sources, early exit at >= 2)
                if len(backups) < 2 and primary_meta.title and not _is_cancelled(cancel_fn):
                    raw_alt_title = str(primary_meta.title).strip()
                    folded_alt_title = _fold_tc_to_sc(raw_alt_title)
                    first_q = (
                        folded_alt_title
                        if (folded_alt_title and folded_alt_title != raw_alt_title)
                        else raw_alt_title
                    )
                    second_q = raw_alt_title if first_q != raw_alt_title else ""
                    target_k = _dedup_book_key(raw_alt_title, primary_meta.primary_author)

                    with self._lock:
                        rem_cfgs = [
                            cfg for cfg in other_enabled_legado if cfg["source_id"] not in used_sids
                        ]
                        rem_cfgs.sort(
                            key=lambda c: self._source_exec_sort_key_locked(
                                c["source_id"],
                                weight=int(c.get("weight", 50)),
                                preset_latency_ms=c.get("preset_latency_ms", c.get("latency_ms")),
                            )
                        )
                    discovery_cfgs = [
                        cfg for cfg in rem_cfgs if not self.is_source_in_cooldown(cfg["source_id"])
                    ][:8]
                    for cfg in discovery_cfgs:
                        used_sids.add(cfg["source_id"])

                    if discovery_cfgs and first_q:
                        alt_budget_s = 2.5 if is_live else 8.0
                        alt_deadline = _mono() + alt_budget_s
                        alt_cancel_ev = threading.Event()

                        def alt_cancel_fn() -> bool:
                            return alt_cancel_ev.is_set() or _is_cancelled(cancel_fn)

                        def _discover_one(cfg: dict):
                            sid = cfg["source_id"]
                            if alt_cancel_fn():
                                return None
                            rem_s = alt_deadline - _mono()
                            if rem_s <= 0.05:
                                return None
                            if is_live:
                                eng = self._make_interactive_legado_engine(
                                    cfg,
                                    cancel_fn=alt_cancel_fn,
                                    deadline_mono=alt_deadline,
                                    connect_timeout=min(1.1, max(0.3, rem_s)),
                                    read_timeout=min(2.2, max(0.4, rem_s)),
                                )
                                s_to = min(2.2, max(0.4, rem_s))
                            else:
                                eng = self._make_legado_engine(cfg)
                                s_to = min(6.0, max(0.4, rem_s))
                            t_d = _mono()
                            try:
                                hits = _call_with_supported_kwargs(
                                    eng.search,
                                    first_q,
                                    page=1,
                                    cancel=alt_cancel_fn,
                                    timeout=s_to,
                                )
                                matched = _match_hit_by_key(hits, target_k)
                                if matched is None and second_q and not alt_cancel_fn():
                                    rem_s2 = alt_deadline - _mono()
                                    if rem_s2 > 0.08:
                                        hits2 = _call_with_supported_kwargs(
                                            eng.search,
                                            second_q,
                                            page=1,
                                            cancel=alt_cancel_fn,
                                            timeout=min(s_to, max(0.35, rem_s2)),
                                        )
                                        matched = _match_hit_by_key(hits2, target_k)
                                if matched is not None and not alt_cancel_fn():
                                    rem_toc = alt_deadline - _mono()
                                    if rem_toc <= 0.05:
                                        return None
                                    toc_to = min(2.2 if is_live else 8.0, max(0.4, rem_toc))
                                    _, alt_toc = _call_with_supported_kwargs(
                                        eng.fetch_book_info_and_toc,
                                        matched.book_url,
                                        fallback_hit=matched,
                                        cancel=alt_cancel_fn,
                                        timeout=toc_to,
                                    )
                                    if alt_toc:
                                        self._record_source_timing(
                                            sid,
                                            max(1.0, (_mono() - t_d) * 1000.0),
                                            ok=True,
                                        )
                                        return (self._detach_probe_fetch_fn(eng), list(alt_toc))
                            except InterruptedError:
                                return None
                            except Exception as exc:
                                if not alt_cancel_fn():
                                    is_to = isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower()
                                    self._record_source_timing(
                                        sid,
                                        max(1.0, (_mono() - t_d) * 1000.0),
                                        ok=False,
                                        timed_out=is_to,
                                        http_status=int(getattr(eng, "last_status_code", 0) or 0),
                                        error_reason=str(getattr(eng, "last_error_kind", "") or type(exc).__name__),
                                    )
                            return None

                        alt_pool = ThreadPoolExecutor(
                            max_workers=max(1, min(6, len(discovery_cfgs))),
                            thread_name_prefix="ebook-alt-discover",
                        )
                        try:
                            pending_alt = {alt_pool.submit(_discover_one, cfg) for cfg in discovery_cfgs}
                            while pending_alt:
                                if _is_cancelled(cancel_fn):
                                    alt_cancel_ev.set()
                                    break
                                rem_wait = alt_deadline - _mono()
                                if rem_wait <= 0.0:
                                    alt_cancel_ev.set()
                                    break
                                wait_slice = min(rem_wait, 0.05) if cancel_fn is not None else min(rem_wait, 0.25)
                                done_alt, pending_alt = futures_wait(
                                    pending_alt,
                                    timeout=wait_slice,
                                    return_when=FIRST_COMPLETED,
                                )
                                for fut in done_alt:
                                    try:
                                        pair = fut.result()
                                    except Exception:
                                        pair = None
                                    if pair is not None:
                                        backups.append(pair)
                                        if len(backups) >= 2:
                                            alt_cancel_ev.set()
                                            pending_alt.clear()
                                            break
                        finally:
                            alt_cancel_ev.set()
                            alt_pool.shutdown(wait=False, cancel_futures=True)

                if not _is_cancelled(cancel_fn):
                    cached_alt_engines = backups
                return list(backups)

        session_ref: list[Any] = []

        def _cover_aborted() -> bool:
            if _is_cancelled(cancel_fn):
                return True
            if bool(getattr(self, "closed", False)) or bool(getattr(self, "_closed", False)):
                return True
            hub_ev = getattr(self, "_shutdown_event", None) or getattr(self, "_stop_event", None)
            if hub_ev is not None and callable(getattr(hub_ev, "is_set", None)) and hub_ev.is_set():
                return True
            if session_ref:
                sess_obj = session_ref[0]
                if bool(getattr(sess_obj, "closed", False)) or bool(getattr(sess_obj, "_closed", False)):
                    return True
                sess_ev = getattr(sess_obj, "_stop_event", None)
                if sess_ev is not None and callable(getattr(sess_ev, "is_set", None)) and sess_ev.is_set():
                    return True
            if store is not None and (
                bool(getattr(store, "closed", False)) or bool(getattr(store, "_closed", False))
            ):
                return True
            return False

        def _fallback_cover_finder(title_arg: object = "", primary_author: str = "") -> bytes:
            if _cover_aborted():
                return b""
            cover_deadline = _mono() + _FALLBACK_COVER_DEADLINE_S

            def _finder_cancelled() -> bool:
                return _cover_aborted() or (_mono() >= cover_deadline)

            if isinstance(title_arg, BookMetadata):
                t_val = title_arg.title
                a_val = title_arg.primary_author
            else:
                t_val = str(title_arg or primary_meta.title)
                a_val = str(primary_author or primary_meta.primary_author)

            # 1) Check pre-matched alternative Legado hits for valid cover bytes
            for cand in candidates:
                if _finder_cancelled():
                    return b""
                rem_s = cover_deadline - _mono()
                if rem_s <= 0.05:
                    return b""
                cu = str(cand.get("cover_url") or "").strip()
                sid = str(cand.get("source_id") or "").strip()
                if not cu or cu == primary_meta.cover_url:
                    continue
                cfg = legado_by_id.get(sid) or active_cfg
                if cfg and is_live:
                    eng = self._make_interactive_legado_engine(
                        cfg,
                        cancel_fn=_finder_cancelled,
                        deadline_mono=cover_deadline,
                        connect_timeout=min(1.5, max(0.25, rem_s)),
                        read_timeout=min(5.0, max(0.3, rem_s)),
                    )
                else:
                    eng = self._make_legado_engine(cfg) if cfg else primary_engine
                try:
                    raw = _call_with_supported_kwargs(
                        eng.fetch_cover_bytes,
                        cu,
                        referer=str(cfg.get("bookSourceUrl") or ""),
                        cancel=_finder_cancelled,
                        timeout=min(5.0, max(0.2, rem_s)),
                    )
                    if raw and len(raw) >= 600:
                        return raw
                except Exception:
                    if _finder_cancelled():
                        return b""
                    continue

            # 2) On-demand sibling Legado cover lookup by (title, primary_author)
            if t_val and not _finder_cancelled():
                target_k = _dedup_book_key(t_val, a_val)
                cover_q = _fold_tc_to_sc(t_val) or t_val
                with self._lock:
                    cover_cfgs = [
                        cfg
                        for cfg in other_enabled_legado
                        if cfg["source_id"] != primary_sid and cfg["source_id"] not in failed_direct_sids
                    ]
                    cover_cfgs.sort(
                        key=lambda c: self._source_exec_sort_key_locked(
                            c["source_id"],
                            weight=int(c.get("weight", 50)),
                            preset_latency_ms=c.get("preset_latency_ms", c.get("latency_ms")),
                        )
                    )
                cover_cfgs = [c for c in cover_cfgs if not self.is_source_in_cooldown(c["source_id"])][:3]
                for cfg in cover_cfgs:
                    if _finder_cancelled():
                        return b""
                    rem_s = cover_deadline - _mono()
                    if rem_s <= 0.05:
                        return b""
                    if is_live:
                        eng = self._make_interactive_legado_engine(
                            cfg,
                            cancel_fn=_finder_cancelled,
                            deadline_mono=cover_deadline,
                            connect_timeout=min(1.5, max(0.25, rem_s)),
                            read_timeout=min(4.5, max(0.3, rem_s)),
                        )
                    else:
                        eng = self._make_legado_engine(cfg)
                    try:
                        hits = _call_with_supported_kwargs(
                            eng.search,
                            cover_q,
                            page=1,
                            cancel=_finder_cancelled,
                            timeout=min(4.5, max(0.2, rem_s)),
                        )
                        for h in hits or ():
                            if _finder_cancelled():
                                return b""
                            rem_h = cover_deadline - _mono()
                            if rem_h <= 0.05:
                                return b""
                            hk = _dedup_book_key(h.title, h.author)
                            if hk[0] == target_k[0] and h.cover_url:
                                raw = _call_with_supported_kwargs(
                                    eng.fetch_cover_bytes,
                                    h.cover_url,
                                    referer=str(cfg.get("bookSourceUrl") or ""),
                                    cancel=_finder_cancelled,
                                    timeout=min(5.0, max(0.2, rem_h)),
                                )
                                if raw and len(raw) >= 600:
                                    return raw
                    except Exception:
                        if _finder_cancelled():
                            return b""
                        continue
            return b""

        session = self._construct_stream_session(
            EbookStreamSession,
            engine=primary_engine,
            toc=primary_toc,
            meta=primary_meta,
            store=store,
            alternative_engines_fn=_alternative_engines_fn,
            fallback_cover_finder=_fallback_cover_finder,
        )
        session_ref.append(session)
        ensure_fn = getattr(session, "ensure_registered", None)
        if callable(ensure_fn):
            ensure_fn()

        def _run_cover_enrich() -> None:
            if _cover_aborted():
                return
            try:
                from .ebook_stream_reader import resolve_and_cache_cover

                resolve_and_cache_cover(
                    session.metadata,
                    engine=primary_engine,
                    fallback_cover_finder=_fallback_cover_finder,
                    store=store,
                    proxy=self._proxy,
                    fetch_fn=self._fetch_fn,
                    cancel=_cover_aborted,
                    timeout=4.5,
                )
            except Exception as exc:
                _log.debug("会话启动封面异步补全跳过: %s", exc)

        if is_live:
            threading.Thread(
                target=_run_cover_enrich,
                name="ebook-cover-enrich",
                daemon=True,
            ).start()
        else:
            _run_cover_enrich()
        return session

    def _construct_stream_session(
        self,
        session_cls,
        *,
        engine,
        toc,
        meta: BookMetadata,
        store: EbookStore,
        alternative_engines_fn,
        fallback_cover_finder,
    ):
        """Bind parameters cleanly onto ``EbookStreamSession.__init__`` via inspect.signature."""
        sig = inspect.signature(session_cls.__init__)
        params = [p for name, p in sig.parameters.items() if name != "self"]
        param_names = {p.name for p in params}
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)

        alias_groups = (
            (("engine", "primary_engine", "source_engine"), engine),
            (("toc", "chapters", "chapter_refs"), toc),
            (("metadata", "meta", "book_meta"), meta),
            (("store", "ebook_store"), store),
            (("alternative_engines_fn", "alt_engines_fn", "backup_engines_fn"), alternative_engines_fn),
            (("fallback_cover_finder", "cover_finder"), fallback_cover_finder),
            (("proxy",), self._proxy),
        )
        kwargs = {}
        for names, value in alias_groups:
            for candidate_name in names:
                if candidate_name in param_names:
                    kwargs[candidate_name] = value
                    break
            else:
                if has_var_kw and names[0] in ("alternative_engines_fn", "fallback_cover_finder"):
                    kwargs[names[0]] = value
        return session_cls(**kwargs)

    def download_public_ebook(
        self,
        item: dict,
        store: EbookStore,
        *,
        format_pref: str = "",
        progress_cb=None,
        cancel=None,
    ) -> tuple[str, Path]:
        """Resolve public-domain ``DownloadOption`` and download via ``download_whole_file_book``."""
        cancel_fn = _make_cancel_fn(cancel)
        self._ensure_loaded()
        sid = self._canonical_source_id(str(item.get("source_id") or ""))
        raw_cat_item = item.get("catalog_item")
        if isinstance(raw_cat_item, dict):
            cat_item = CatalogItem.from_dict(raw_cat_item)
        else:
            cat_item = CatalogItem(
                provider_id=sid,
                item_id=str(item.get("item_id") or item.get("book_url") or item.get("title") or "item"),
                kind="ebooks",
                title=str(item.get("title") or "未命名书籍"),
                creators=tuple(item.get("authors") or ()),
                source_url=str(item.get("book_url") or ""),
                artwork_url=str(item.get("cover_url") or ""),
            )

        with self._lock:
            prov = self._public_providers.get(sid)
            if prov is None and sid in self._opds_providers:
                _, prov = self._opds_providers[sid]
        if prov is None:
            raise ValueError(f"未找到公开书源提供器: {sid}")

        is_live = self._is_live_mode()
        options = prov.detail(
            cat_item,
            cancel=cancel_fn,
            timeout=6.0 if is_live else 15.0,
            proxy=self._proxy,
        )
        public_opts = [
            opt
            for opt in (options or ())
            if getattr(opt, "availability", "") == "public" and getattr(opt, "url", "")
        ]
        if not public_opts:
            note = getattr(options[0], "note", "") if options else ""
            raise ValueError(note or "该公开书目当前没有可直接下载的开放文件")

        pref = (format_pref or "").strip().lower().lstrip(".")
        order = {"epub": 0, "pdf": 1, "azw3": 2, "mobi": 3, "txt": 4}
        public_opts.sort(
            key=lambda o: (
                0 if (pref and str(o.format or "").lower().lstrip(".") == pref) else 1,
                order.get(str(o.format or "").lower().lstrip("."), 9),
                0 if getattr(o, "is_original", True) else 1,
            )
        )
        chosen = public_opts[0]
        fmt = str(chosen.format or "epub").lower().lstrip(".")
        if fmt == "kepub.epub":
            fmt = "epub"

        from .ebook_stream_reader import download_whole_file_book

        meta = BookMetadata(
            title=cat_item.title,
            authors=cat_item.creators,
            isbn=cat_item.isbn,
            language=cat_item.language or "zh",
            pub_year=cat_item.year[:4] if cat_item.year else "",
            category=str(item.get("category_key") or "literature"),
            description=cat_item.description,
            source_id=sid,
            source_name=str(item.get("source_name") or sid),
            source_url=chosen.source_url or cat_item.source_url,
            cover_url=cat_item.artwork_url,
            format_hint=fmt,
        )
        return download_whole_file_book(
            chosen.url,
            meta,
            store,
            fmt=fmt,
            referer=chosen.source_url or cat_item.source_url,
            proxy=self._proxy,
            progress_cb=progress_cb,
            cancel=cancel_fn,
            fetch_fn=self._fetch_fn,
        )

    def probe_sources_health(
        self,
        source_ids: list[str] | None = None,
        *,
        max_workers: int = 12,
        cancel=None,
    ) -> dict[str, dict]:
        """Concurrently probe latency and availability across Legado and public-domain sources."""
        cancel_fn = _make_cancel_fn(cancel)
        self._ensure_loaded()
        wanted = (
            {self._canonical_source_id(s) for s in source_ids if isinstance(s, str) and s.strip()}
            if source_ids is not None
            else None
        )

        legado_list: list[dict] = []
        pub_list: list[tuple[str, str]] = []
        spec_by_id = {row[0]: row for row in _ALL_PUBLIC_PROVIDER_SPECS}

        with self._lock:
            for cfg in self._all_legado_configs_locked():
                sid = cfg["source_id"]
                if wanted is not None and sid not in wanted:
                    continue
                legado_list.append(cfg)

            if self._include_public:
                for sid, _, _, _, _, probe_q, _ in _ALL_PUBLIC_PROVIDER_SPECS:
                    if wanted is not None and sid not in wanted:
                        continue
                    if sid in self._public_providers:
                        pub_list.append((sid, probe_q))
                for sid in self._opds_providers:
                    if wanted is not None and sid not in wanted:
                        continue
                    pub_list.append((sid, ""))

        total = len(legado_list) + len(pub_list)
        if total == 0 or _is_cancelled(cancel_fn):
            return {}

        workers = max(1, min(int(max_workers or 12), 24, total))
        reports: dict[str, dict] = {}

        def _probe_legado(cfg: dict) -> tuple[str, dict]:
            sid = cfg["source_id"]
            t0 = time.perf_counter()
            if _is_cancelled(cancel_fn):
                return sid, {
                    "source_id": sid,
                    "name": cfg["bookSourceName"],
                    "ok": False,
                    "status": "cancelled",
                    "latency_ms": None,
                    "sample_count": 0,
                    "error": "探测已取消",
                    "checked_at": time.time(),
                }
            engine = self._make_legado_engine(cfg)
            cats = cfg.get("categories") if isinstance(cfg.get("categories"), list) else []
            try:
                if cats and isinstance(cats[0], dict) and str(cats[0].get("url") or "").strip():
                    hits = engine.explore(str(cats[0]["url"]).strip(), page=1, cancel=cancel_fn, timeout=5.5)
                else:
                    hits = engine.search("小说", page=1, cancel=cancel_fn, timeout=5.5)
                dt_ms = int(round((time.perf_counter() - t0) * 1000))
                err_code = int(getattr(engine, "last_status_code", 0) or 0)
                err_kind = str(getattr(engine, "last_error_kind", "") or "")
                if err_code >= 400 or err_kind == "antibot_challenge":
                    self._record_source_timing(
                        sid,
                        dt_ms,
                        ok=False,
                        http_status=err_code,
                        error_reason=err_kind,
                    )
                    return sid, {
                        "source_id": sid,
                        "name": cfg["bookSourceName"],
                        "ok": False,
                        "status": "offline",
                        "latency_ms": None,
                        "sample_count": 0,
                        "error": f"HTTP {err_code}" if err_code >= 400 else "站点触发验证拦截",
                        "checked_at": time.time(),
                    }
                count = len(hits or ())
                ok = count > 0
                self._record_source_timing(sid, dt_ms, ok=ok)
                return sid, {
                    "source_id": sid,
                    "name": cfg["bookSourceName"],
                    "ok": ok,
                    "status": "online" if ok else "degraded",
                    "latency_ms": dt_ms,
                    "sample_count": count,
                    "error": "" if ok else "书源响应为空",
                    "checked_at": time.time(),
                }
            except Exception as exc:
                self._record_source_timing(
                    sid,
                    (time.perf_counter() - t0) * 1000.0,
                    ok=False,
                    timed_out=isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower(),
                    error_reason=type(exc).__name__,
                )
                return sid, {
                    "source_id": sid,
                    "name": cfg["bookSourceName"],
                    "ok": False,
                    "status": "offline",
                    "latency_ms": None,
                    "sample_count": 0,
                    "error": str(exc)[:200],
                    "checked_at": time.time(),
                }

        def _probe_public(sid: str, probe_q: str) -> tuple[str, dict]:
            t0 = time.perf_counter()
            disp_name = spec_by_id[sid][1] if sid in spec_by_id else sid
            if _is_cancelled(cancel_fn):
                return sid, {
                    "source_id": sid,
                    "name": disp_name,
                    "ok": False,
                    "status": "cancelled",
                    "latency_ms": None,
                    "sample_count": 0,
                    "error": "探测已取消",
                    "checked_at": time.time(),
                }
            try:
                cards = self._query_single_public_provider(
                    sid,
                    probe_q,
                    page=1,
                    limit=2,
                    timeout=5.5,
                    cancel_fn=cancel_fn,
                )
                dt_ms = int(round((time.perf_counter() - t0) * 1000))
                count = len(cards)
                self._record_source_timing(sid, dt_ms, ok=True)
                return sid, {
                    "source_id": sid,
                    "name": disp_name,
                    "ok": True,
                    "status": "online",
                    "latency_ms": dt_ms,
                    "sample_count": count,
                    "error": "",
                    "checked_at": time.time(),
                }
            except Exception as exc:
                self._record_source_timing(
                    sid,
                    (time.perf_counter() - t0) * 1000.0,
                    ok=False,
                    timed_out=isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower(),
                    error_reason=type(exc).__name__,
                )
                return sid, {
                    "source_id": sid,
                    "name": disp_name,
                    "ok": False,
                    "status": "offline",
                    "latency_ms": None,
                    "sample_count": 0,
                    "error": str(exc)[:200],
                    "checked_at": time.time(),
                }

        pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ebook-probe")
        try:
            futs = [pool.submit(_probe_legado, cfg) for cfg in legado_list]
            futs.extend(pool.submit(_probe_public, sid, pq) for sid, pq in pub_list)
            pending = set(futs)
            while pending:
                if _is_cancelled(cancel_fn):
                    break
                wait_slice = 0.12 if cancel_fn is not None else None
                done_futs, pending = futures_wait(
                    pending,
                    timeout=wait_slice,
                    return_when=FIRST_COMPLETED,
                )
                for fut in done_futs:
                    try:
                        sid, report = fut.result()
                        reports[sid] = report
                    except Exception as exc:
                        _log.debug("探活任务异常: %s", exc)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        if reports:
            with self._lock:
                for sid, rep in reports.items():
                    if rep.get("status") != "cancelled":
                        prev = self._health_state.get(sid)
                        prev_last_ok = prev.get("last_success_at") if isinstance(prev, dict) else None
                        is_online = rep.get("status") == "online"
                        last_success_at = rep["checked_at"] if is_online else prev_last_ok
                        measured_lat = rep["latency_ms"] if rep.get("status") in ("online", "degraded") else None
                        rep["latency_ms"] = measured_lat
                        rep["last_success_at"] = last_success_at
                        self._health_state[sid] = {
                            "status": rep["status"],
                            "latency_ms": measured_lat,
                            "ok": bool(rep["ok"]),
                            "checked_at": rep["checked_at"],
                            "last_success_at": last_success_at,
                            "error": str(rep.get("error") or ""),
                        }
                try:
                    self._persist_state_locked()
                except OSError as exc:
                    _log.debug("保存探活状态失败: %s", exc)

        return reports

    def import_legado_sources_json(self, raw_text: str) -> dict:
        """Validate declarative Legado JSON rules (rejecting login/JS/unsafe entries) and persist."""
        if not isinstance(raw_text, str) or not raw_text.strip():
            raise ValueError("书源 JSON 内容不能为空")
        raw_bytes = raw_text.encode("utf-8", errors="surrogatepass")
        if len(raw_bytes) > MAX_CUSTOM_IMPORT_BYTES:
            raise ValueError("书源 JSON 超过 4 MB 大小上限")

        try:
            parsed = json.loads(
                raw_text.lstrip("\ufeff"),
                parse_constant=lambda _: (_ for _ in ()).throw(ValueError("JSON 包含非有限数值")),
            )
        except ValueError as exc:
            raise ValueError(f"书源 JSON 解析失败：{exc}") from exc

        entries = _extract_raw_source_list(parsed)
        if not entries:
            raise ValueError("未在 JSON 中找到有效的书源对象或数组")
        if len(entries) > MAX_CUSTOM_SOURCES:
            raise ValueError(f"单次导入书源数量不能超过 {MAX_CUSTOM_SOURCES} 条")

        accepted: list[dict] = []
        rejected: list[dict] = []
        batch_seen_ids: set[str] = set()

        for entry in entries:
            norm, reason = _normalize_legado_entry(entry, builtin=False, strict=True)
            if norm is None:
                raw_name = str(entry.get("bookSourceName") or "") if isinstance(entry, dict) else ""
                raw_url = str(entry.get("bookSourceUrl") or "") if isinstance(entry, dict) else ""
                rejected.append({
                    "name": raw_name[:128],
                    "url": raw_url[:256],
                    "reason": reason,
                })
                continue
            sid = norm["source_id"]
            if sid in batch_seen_ids:
                continue
            batch_seen_ids.add(sid)
            accepted.append(norm)

        self._ensure_loaded()
        with self._lock:
            app_dir = self._resolve_app_dir()
            custom_path = self._custom_sources_path(app_dir)

            # Merge by source_id & base URL, preserving existing entries not overwritten
            by_id: dict[str, dict] = {row["source_id"]: row for row in self._custom_legado}
            url_to_id: dict[str, str] = {
                row["bookSourceUrl"].rstrip("/").lower(): row["source_id"]
                for row in self._custom_legado
            }
            for row in accepted:
                norm_u = row["bookSourceUrl"].rstrip("/").lower()
                old_id = url_to_id.get(norm_u)
                if old_id and old_id != row["source_id"]:
                    by_id.pop(old_id, None)
                by_id[row["source_id"]] = row
                url_to_id[norm_u] = row["source_id"]

            if len(by_id) > MAX_CUSTOM_SOURCES:
                raise ValueError(f"自定义书源总数超出上限 ({MAX_CUSTOM_SOURCES} 条)")

            merged_list = list(by_id.values())
            if accepted or custom_path.exists():
                durable.atomic_write_text(
                    custom_path,
                    json.dumps(merged_list, ensure_ascii=False, indent=2),
                    retries=durable.BACKGROUND_RETRIES,
                    max_wait=durable.BACKGROUND_MAX_WAIT,
                )
            self._custom_legado = merged_list
            self._custom_sig = _file_sig(custom_path)

        return {
            "imported_count": len(accepted),
            "rejected_count": len(rejected),
            "total_custom_count": len(merged_list),
            "imported_ids": [row["source_id"] for row in accepted],
            "rejected": rejected,
        }

    def remove_custom_source(self, source_id: str) -> bool:
        """Remove a user-imported custom Legado source by ``source_id``."""
        sid = (source_id or "").strip()
        if not sid:
            return False
        self._ensure_loaded()
        with self._lock:
            remaining = [row for row in self._custom_legado if row["source_id"] != sid]
            if len(remaining) == len(self._custom_legado):
                return False
            app_dir = self._resolve_app_dir()
            custom_path = self._custom_sources_path(app_dir)
            durable.atomic_write_text(
                custom_path,
                json.dumps(remaining, ensure_ascii=False, indent=2),
                retries=durable.BACKGROUND_RETRIES,
                max_wait=durable.BACKGROUND_MAX_WAIT,
            )
            self._custom_legado = remaining
            self._custom_sig = _file_sig(custom_path)
            self._enabled_overrides.pop(sid, None)
            self._health_state.pop(sid, None)
            self._persist_state_locked()
            return True


_HUB_LOCK = threading.Lock()
_SHARED_HUBS: dict[str, EbookHubService] = {}


def shared_ebook_hub() -> EbookHubService:
    """Return a shared ``EbookHubService`` instance scoped to the active ``settings.app_dir()``."""
    key = os.path.normcase(os.path.abspath(os.fspath(settings.app_dir())))
    with _HUB_LOCK:
        hub = _SHARED_HUBS.get(key)
        if hub is None:
            hub = EbookHubService()
            _SHARED_HUBS[key] = hub
        return hub


__all__ = [
    "DOMAIN_COOLDOWN_FAIL_THRESHOLD",
    "DOMAIN_COOLDOWN_SECONDS",
    "EbookHubService",
    "LEGADO_DEFAULT_FORMATS",
    "MAX_CUSTOM_IMPORT_BYTES",
    "MAX_CUSTOM_SOURCES",
    "WAVE_A_LOW_LATENCY_MS",
    "WAVE_A_SOURCE_COUNT",
    "WAVE_A_TIMEOUT_S",
    "WAVE_B_TIMEOUT_S",
    "shared_ebook_hub",
]
