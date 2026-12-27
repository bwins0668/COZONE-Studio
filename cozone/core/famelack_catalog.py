"""Global Live TV, Radio & Webcam catalog powered by Famelack public data.

Provides instant offline access to the bundled global catalog snapshot
(``cozone/resources/famelack_catalog.json.gz`` — 37,702 channels across
29 TV categories, 29 Radio categories, and 20 Webcam categories covering
230+ countries/regions) plus bounded, SSRF-validated online sync against
``https://data.famelack.com/{tv|radio|webcams}/categories/{slug}.json``.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import functools
import gzip
import json
import lzma
from pathlib import Path
import sys
from urllib.parse import urlsplit

from .aggregation_http import fetch_document
from .live_catalog import (
    LiveCatalogError,
    LiveChannel,
    PublicHTTPURLError,
    localize_channel_name,
    normalize_region_name,
    validate_public_http_url,
)

_DEFAULT_FETCH_DOCUMENT = fetch_document

FAMELACK_DATA_ROOT = "https://data.famelack.com"
FAMELACK_WEB_ROOT = "https://famelack.com"
MAX_FAMELACK_BYTES = 12 * 1024 * 1024
_USER_AGENT = "COZONE-Live/1.2 (+https://github.com/iptv-org/iptv)"


def _runtime_fetch_document(url: str, **kwargs):
    """Dispatch catalog fetches via in-process pooled HTTP unless fetch_document was monkeypatched."""
    if fetch_document is not _DEFAULT_FETCH_DOCUMENT:
        return fetch_document(url, **kwargs)
    try:
        from .public_pooled_http import fetch_pooled_document
    except ImportError:
        fetch_pooled_document = None
    if callable(fetch_pooled_document):
        return fetch_pooled_document(url, **kwargs)
    return _DEFAULT_FETCH_DOCUMENT(url, **kwargs)


@dataclass(frozen=True)
class FamelackModeSpec:
    key: str
    label: str
    short_label: str
    all_label: str
    data_dir: str
    icon: str
    description: str


@dataclass(frozen=True)
class FamelackCategorySpec:
    mode: str
    slug: str
    label: str
    source_key: str

    @property
    def api_url(self) -> str:
        return f"{FAMELACK_DATA_ROOT}/{self.mode}/categories/{self.slug}.json"


FAMELACK_MODES: tuple[FamelackModeSpec, ...] = (
    FamelackModeSpec(
        key="tv",
        label="全球电视",
        short_label="电视",
        all_label="全部电视",
        data_dir="tv",
        icon="tv",
        description="全球 175 国公开电视频道，涵盖综合、新闻、电影、剧集、体育、纪录片、动漫等 29 大分类。",
    ),
    FamelackModeSpec(
        key="radio",
        label="全球电台",
        short_label="电台",
        all_label="全部电台",
        data_dir="radio",
        icon="headphones",
        description="全球 227 国公开广播电台，涵盖流行、热歌、新闻谈话、摇滚、爵士、古典、轻音乐等 29 大分类。",
    ),
    FamelackModeSpec(
        key="webcams",
        label="实景镜头",
        short_label="实景",
        all_label="全部实景",
        data_dir="webcams",
        icon="globe",
        description="全球 93 国实时实景摄像头，涵盖自然风光、城市街景、海滩、港口、动物、铁路、太空等 20 大分类。",
    ),
)

FAMELACK_MODE_MAP: dict[str, FamelackModeSpec] = {m.key: m for m in FAMELACK_MODES}

# Ordered by practical user browse priority while covering 100% of upstream slugs (29 TV + 29 Radio + 20 Webcams = 78).
_RAW_TV_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("general", "综合"),
    ("news", "新闻"),
    ("top-news", "头条新闻"),
    ("movies", "电影"),
    ("series", "剧集"),
    ("entertainment", "娱乐"),
    ("sports", "体育"),
    ("music", "音乐"),
    ("kids", "少儿"),
    ("animation", "动漫"),
    ("documentary", "纪录片"),
    ("science", "科学"),
    ("education", "教育"),
    ("culture", "文化"),
    ("business", "财经商业"),
    ("lifestyle", "生活"),
    ("comedy", "喜剧"),
    ("show", "综艺脱口秀"),
    ("classic", "经典怀旧"),
    ("family", "家庭"),
    ("cooking", "美食"),
    ("travel", "旅游"),
    ("outdoor", "户外"),
    ("auto", "汽车"),
    ("relax", "治愈放松"),
    ("weather", "气象"),
    ("legislative", "议会政务"),
    ("religious", "宗教"),
    ("shop", "购物"),
)

_RAW_RADIO_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("pop", "流行"),
    ("hits", "热歌榜"),
    ("talk", "谈话"),
    ("news", "新闻"),
    ("rock", "摇滚"),
    ("electronic", "电子"),
    ("oldies", "经典老歌"),
    ("chill", "轻音乐 Chill"),
    ("easy-listening", "轻松抒情"),
    ("jazz", "爵士"),
    ("classical", "古典"),
    ("indie", "独立音乐"),
    ("folk", "民谣"),
    ("latin", "拉丁"),
    ("soul", "灵魂乐"),
    ("hip-hop", "嘻哈说唱"),
    ("country", "乡村"),
    ("blues", "蓝调"),
    ("reggae", "雷鬼"),
    ("metal", "金属"),
    ("80s", "80年代"),
    ("90s", "90年代"),
    ("70s", "70年代"),
    ("schlager", "欧洲轻流行"),
    ("sports", "体育"),
    ("religious", "宗教"),
    ("christmas", "圣诞节日"),
    ("lgbtq", "LGBTQ"),
    ("politics", "政治"),
)

_RAW_WEBCAM_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("nature", "自然风光"),
    ("city", "城市街景"),
    ("beach", "海滩海岸"),
    ("harbor", "港口码头"),
    ("mountain", "山峰雪山"),
    ("animals", "动物萌宠"),
    ("train", "铁路火车"),
    ("traffic", "交通路况"),
    ("river", "河流溪谷"),
    ("landmark", "地标名胜"),
    ("ski", "滑雪场"),
    ("airport", "机场航空"),
    ("lake", "湖泊"),
    ("park", "公园"),
    ("weather", "实时天气"),
    ("sports", "运动场馆"),
    ("volcano", "火山观测"),
    ("construction", "工程建设"),
    ("underwater", "水下世界"),
    ("space", "太空视角"),
)


def _build_category_specs(mode: str, raw: tuple[tuple[str, str], ...]) -> tuple[FamelackCategorySpec, ...]:
    return tuple(
        FamelackCategorySpec(mode=mode, slug=slug, label=label, source_key=f"fl-{mode}-{slug}")
        for slug, label in raw
    )


FAMELACK_CATEGORIES: dict[str, tuple[FamelackCategorySpec, ...]] = {
    "tv": _build_category_specs("tv", _RAW_TV_CATEGORIES),
    "radio": _build_category_specs("radio", _RAW_RADIO_CATEGORIES),
    "webcams": _build_category_specs("webcams", _RAW_WEBCAM_CATEGORIES),
}

FAMELACK_CATEGORY_LABEL_MAP: dict[tuple[str, str], str] = {
    (spec.mode, spec.slug): spec.label
    for specs in FAMELACK_CATEGORIES.values()
    for spec in specs
}

# Preferred country ordering for Chinese users (prioritized in country dropdowns before count-sorted tail).
PRIORITY_COUNTRY_ORDER: tuple[str, ...] = (
    "中国大陆",
    "台湾",
    "香港",
    "澳门",
    "日本",
    "韩国",
    "新加坡",
    "马来西亚",
    "美国",
    "英国",
    "德国",
    "法国",
    "加拿大",
    "澳大利亚",
    "俄罗斯",
    "意大利",
    "西班牙",
    "泰国",
    "越南",
    "印度",
    "巴西",
)

# Full ISO-3166-1 alpha-2 Chinese localization covering all 246 Famelack countries/territories.
# Region names strictly honor COZONE's normalize_region_name conventions (cn->中国大陆, tw->台湾, hk->香港, mo->澳门, gb/uk->英国).
FAMELACK_COUNTRY_NAMES: dict[str, str] = {
    "ad": "安道尔", "ae": "阿联酋", "af": "阿富汗", "ag": "安提瓜和巴布达", "ai": "安圭拉",
    "al": "阿尔巴尼亚", "am": "亚美尼亚", "ao": "安哥拉", "aq": "南极洲", "ar": "阿根廷",
    "as": "美属萨摩亚", "at": "奥地利", "au": "澳大利亚", "aw": "阿鲁巴", "ax": "奥兰群岛",
    "az": "阿塞拜疆", "ba": "波黑", "bb": "巴巴多斯", "bd": "孟加拉国", "be": "比利时",
    "bf": "布基纳法索", "bg": "保加利亚", "bh": "巴林", "bi": "布隆迪", "bj": "贝宁",
    "bl": "圣巴泰勒米", "bm": "百慕大", "bn": "文莱", "bo": "玻利维亚", "bq": "博奈尔",
    "br": "巴西", "bs": "巴哈马", "bt": "不丹", "bv": "布韦岛", "bw": "博茨瓦纳",
    "by": "白俄罗斯", "bz": "伯利兹", "ca": "加拿大", "cc": "科科斯群岛", "cd": "刚果(金)",
    "cf": "中非", "cg": "刚果(布)", "ch": "瑞士", "ci": "科特迪瓦", "ck": "库克群岛",
    "cl": "智利", "cm": "喀麦隆", "cn": "中国大陆", "co": "哥伦比亚", "cr": "哥斯达黎加",
    "cu": "古巴", "cv": "佛得角", "cw": "库拉索", "cx": "圣诞岛", "cy": "塞浦路斯",
    "cz": "捷克", "de": "德国", "dj": "吉布提", "dk": "丹麦", "dm": "多米尼克",
    "do": "多米尼加", "dz": "阿尔及利亚", "ec": "厄瓜多尔", "ee": "爱沙尼亚", "eg": "埃及",
    "eh": "西撒哈拉", "er": "厄立特里亚", "es": "西班牙", "et": "埃塞俄比亚", "fi": "芬兰",
    "fj": "斐济", "fk": "福克兰群岛", "fm": "密克罗尼西亚", "fo": "法罗群岛", "fr": "法国",
    "ga": "加蓬", "gb": "英国", "gd": "格林纳达", "ge": "格鲁吉亚", "gf": "法属圭亚那",
    "gg": "根西岛", "gh": "加纳", "gi": "直布罗陀", "gl": "格陵兰", "gm": "冈比亚",
    "gn": "几内亚", "gp": "瓜德罗普", "gq": "赤道几内亚", "gr": "希腊", "gs": "南乔治亚岛",
    "gt": "危地马拉", "gu": "关岛", "gw": "几内亚比绍", "gy": "圭亚那", "hk": "香港",
    "hm": "赫德岛", "hn": "洪都拉斯", "hr": "克罗地亚", "ht": "海地", "hu": "匈牙利",
    "id": "印度尼西亚", "ie": "爱尔兰", "il": "以色列", "im": "马恩岛", "in": "印度",
    "io": "英属印度洋领地", "iq": "伊拉克", "ir": "伊朗", "is": "冰岛", "it": "意大利",
    "je": "泽西岛", "jm": "牙买加", "jo": "约旦", "jp": "日本", "ke": "肯尼亚",
    "kg": "吉尔吉斯斯坦", "kh": "柬埔寨", "ki": "基里巴斯", "km": "科摩罗", "kn": "圣基茨和尼维斯",
    "kp": "朝鲜", "kr": "韩国", "kw": "科威特", "ky": "开曼群岛", "kz": "哈萨克斯坦",
    "la": "老挝", "lb": "黎巴嫩", "lc": "圣卢西亚", "li": "列支敦士登", "lk": "斯里兰卡",
    "lr": "利比里亚", "ls": "莱索托", "lt": "立陶宛", "lu": "卢森堡", "lv": "拉脱维亚",
    "ly": "利比亚", "ma": "摩洛哥", "mc": "摩纳哥", "md": "摩尔多瓦", "me": "黑山",
    "mf": "法属圣马丁", "mg": "马达加斯加", "mh": "马绍尔群岛", "mk": "北马其顿", "ml": "马里",
    "mm": "缅甸", "mn": "蒙古", "mo": "澳门", "mp": "北马里亚纳群岛", "mq": "马提尼克",
    "mr": "毛里塔尼亚", "ms": "蒙特塞拉特", "mt": "马耳他", "mu": "毛里求斯", "mv": "马尔代夫",
    "mw": "马拉维", "mx": "墨西哥", "my": "马来西亚", "mz": "莫桑比克", "na": "纳米比亚",
    "nc": "新喀里多尼亚", "ne": "尼日尔", "nf": "诺福克岛", "ng": "尼日利亚", "ni": "尼加拉瓜",
    "nl": "荷兰", "no": "挪威", "np": "尼泊尔", "nr": "瑙鲁", "nu": "纽埃",
    "nz": "新西兰", "om": "阿曼", "pa": "巴拿马", "pe": "秘鲁", "pf": "法属波利尼西亚",
    "pg": "巴布亚新几内亚", "ph": "菲律宾", "pk": "巴基斯坦", "pl": "波兰", "pm": "圣皮埃尔和密克隆",
    "pn": "皮特凯恩群岛", "pr": "波多黎各", "ps": "巴勒斯坦", "pt": "葡萄牙", "pw": "帕劳",
    "py": "巴拉圭", "qa": "卡塔尔", "re": "留尼汪", "ro": "罗马尼亚", "rs": "塞尔维亚",
    "ru": "俄罗斯", "rw": "卢旺达", "sa": "沙特阿拉伯", "sb": "所罗门群岛", "sc": "塞舌尔",
    "sd": "苏丹", "se": "瑞典", "sg": "新加坡", "sh": "圣赫勒拿", "si": "斯洛文尼亚",
    "sj": "斯瓦尔巴和扬马延", "sk": "斯洛伐克", "sl": "塞拉利昂", "sm": "圣马力诺", "sn": "塞内加尔",
    "so": "索马里", "sr": "苏里南", "ss": "南苏丹", "st": "圣多美和普林西比", "sv": "萨尔瓦多",
    "sx": "荷属圣马丁", "sy": "叙利亚", "sz": "斯威士兰", "tc": "特克斯和凯科斯群岛", "td": "乍得",
    "tf": "法属南部领地", "tg": "多哥", "th": "泰国", "tj": "塔吉克斯坦", "tk": "托克劳",
    "tl": "东帝汶", "tm": "土库曼斯坦", "tn": "突尼斯", "to": "汤加", "tr": "土耳其",
    "tt": "特立尼达和多巴哥", "tv": "图瓦卢", "tw": "台湾", "tz": "坦桑尼亚", "ua": "乌克兰",
    "ug": "乌干达", "uk": "英国", "um": "美国本土外小岛屿", "us": "美国", "uy": "乌拉圭",
    "uz": "乌兹别克斯坦", "va": "梵蒂冈", "vc": "圣文森特和格林纳丁斯", "ve": "委内瑞拉",
    "vg": "英属维尔京群岛", "vi": "美属维尔京群岛", "vn": "越南", "vu": "瓦努阿图",
    "wf": "瓦利斯和富图纳", "ws": "萨摩亚", "xk": "科索沃", "ye": "阿拉伯也门", "yt": "马约特",
    "za": "南非", "zm": "赞比亚", "zw": "津巴布韦",
}

FAMELACK_LANGUAGE_NAMES: dict[str, str] = {
    "eng": "英语", "spa": "西班牙语", "deu": "德语", "fra": "法语", "rus": "俄语",
    "zho": "中文", "cmn": "普通话", "yue": "粤语", "nan": "闽南语", "por": "葡萄牙语",
    "ita": "意大利语", "ell": "希腊语", "nld": "荷兰语", "hin": "印地语", "ara": "阿拉伯语",
    "pol": "波兰语", "tur": "土耳其语", "ron": "罗马尼亚语", "ind": "印尼语", "tgl": "他加禄语",
    "tam": "泰米尔语", "srp": "塞尔维亚语", "hun": "匈牙利语", "ukr": "乌克兰语", "ces": "捷克语",
    "kor": "韩语", "cat": "加泰罗尼亚语", "urd": "乌尔都语", "fas": "波斯语", "mal": "马拉雅拉姆语",
    "hrv": "克罗地亚语", "ben": "孟加拉语", "heb": "希伯来语", "jpn": "日语", "pan": "旁遮普语",
    "swe": "瑞典语", "vie": "越南语", "slk": "斯洛伐克语", "dan": "丹麦语", "swa": "斯瓦希里语",
    "bul": "保加利亚语", "nor": "挪威语", "fin": "芬兰语", "tha": "泰语", "bos": "波斯尼亚语",
    "kin": "卢旺达语", "tel": "泰卢固语", "est": "爱沙尼亚语", "aze": "阿塞拜疆语", "kur": "库尔德语",
    "slv": "斯洛文尼亚语", "kan": "卡纳达语", "lav": "拉脱维亚语", "lit": "立陶宛语", "msa": "马来语",
    "mar": "马拉地语", "guj": "古吉拉特语", "sqi": "阿尔巴尼亚语", "kat": "格鲁吉亚语", "hye": "亚美尼亚语",
    "kaz": "哈萨克语", "uzb": "乌兹别克语", "mon": "蒙古语", "mya": "缅甸语", "khm": "高棉语",
    "lao": "老挝语", "nep": "尼泊尔语", "sin": "僧伽罗语", "amh": "阿姆哈拉语", "som": "索马里语",
    "afr": "南非荷兰语", "isl": "冰岛语", "gle": "爱尔兰语", "cym": "威尔士语", "eus": "巴斯克语",
    "glg": "加利西亚语", "mkd": "马其顿语", "bel": "白俄罗斯语", "mlt": "马耳他语", "ltz": "卢森堡语",
}


def localize_famelack_country(code: str) -> str:
    raw = str(code or "").strip().lower()
    if not raw:
        return "国际"
    mapped = FAMELACK_COUNTRY_NAMES.get(raw)
    if mapped:
        return mapped
    return normalize_region_name(raw) or raw.upper()


def localize_famelack_languages(codes: Sequence[str] | None) -> str:
    if not codes:
        return "未知"
    out: list[str] = []
    seen: set[str] = set()
    for code in codes:
        c = str(code or "").strip().lower()
        if not c:
            continue
        lbl = FAMELACK_LANGUAGE_NAMES.get(c, c.upper())
        if lbl not in seen:
            seen.add(lbl)
            out.append(lbl)
        if len(out) >= 3:
            break
    return " / ".join(out) if out else "未知"


def _catalog_resource_path() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        mp_dir = Path(meipass) / "cozone" / "resources"
        for name in ("famelack_catalog.json.xz", "famelack_catalog.json.gz"):
            bundled = mp_dir / name
            if bundled.is_file():
                return bundled
    res_dir = Path(__file__).resolve().parents[1] / "resources"
    xz_path = res_dir / "famelack_catalog.json.xz"
    if xz_path.is_file():
        return xz_path
    return res_dir / "famelack_catalog.json.gz"


def _validate_public_url_fast(url: str) -> str:
    try:
        return validate_public_http_url(url, resolve_dns=False)
    except PublicHTTPURLError:
        return ""


def _build_channel_from_fields(
    *,
    mode: str,
    nanoid: str,
    raw_name: str,
    country_code: str,
    lang_codes: Sequence[str],
    streams: Sequence[str],
    youtube: Sequence[str],
    is_geo_blocked: bool,
    category_slugs: Sequence[str],
    fallback_slug: str = "",
) -> LiveChannel | None:
    valid_streams = [u for u in (_validate_public_url_fast(s) for s in (streams or ())) if u]
    valid_yt = [u for u in (_validate_public_url_fast(y) for y in (youtube or ())) if u]
    if not valid_streams and not valid_yt:
        return None

    mode_spec = FAMELACK_MODE_MAP.get(mode)
    mode_label = mode_spec.label if mode_spec is not None else "全球直播"
    country = localize_famelack_country(country_code)
    clean_name = " ".join(str(raw_name or "").split())[:256] or "未命名频道"
    name = localize_channel_name(clean_name, country) or clean_name
    language = localize_famelack_languages(lang_codes)

    slugs = [str(s).strip().lower() for s in (category_slugs or ()) if str(s).strip()]
    if fallback_slug and fallback_slug != "all" and fallback_slug not in slugs:
        slugs.insert(0, fallback_slug)
    cat_labels: list[str] = []
    for s in slugs:
        lbl = FAMELACK_CATEGORY_LABEL_MAP.get((mode, s))
        if lbl and lbl not in cat_labels:
            cat_labels.append(lbl)
    if not cat_labels:
        default_cat = {
            "tv": "综合",
            "radio": "广播电台",
            "webcams": "实景镜头",
        }.get(mode, "综合")
        primary_cat = default_cat
        group_str = default_cat
    else:
        primary_cat = cat_labels[0]
        group_str = ";".join(cat_labels)

    if valid_streams:
        primary_url = valid_streams[0]
        backup_urls = tuple(dict.fromkeys(valid_streams[1:]))
        low = primary_url.lower()
        parsed_path = (urlsplit(primary_url).path or "").lower()
        source_type = "hls" if (".m3u8" in low or "manifest" in parsed_path or "/hls/" in parsed_path) else "stream"
    else:
        primary_url = valid_yt[0]
        backup_urls = ()
        source_type = "youtube_live"

    notes_parts: list[str] = []
    if mode == "webcams":
        notes_parts.append("实景摄像头直播（原生播放器直连观看）")
    elif source_type == "youtube_live":
        notes_parts.append("YouTube 直播源（原生播放器直连观看）")
    elif mode == "radio":
        notes_parts.append("全球广播音频流（支持纯音频后台陪伴）")
    if backup_urls:
        notes_parts.append(f"含 {len(backup_urls) + 1} 条公开线路")
    if is_geo_blocked:
        notes_parts.append("可能存在地区限制（需代理）")
    if name != clean_name:
        notes_parts.append(f"原名: {clean_name}")
    if country_code:
        notes_parts.append(f"地区码: {country_code.upper()}")
    if slugs:
        notes_parts.append("标签: " + "/".join(slugs[:4]))

    key_id = str(nanoid or "").strip() or str(abs(hash(primary_url)))
    return LiveChannel(
        key=f"fl-{mode}-{key_id}",
        name=name,
        provider=f"{mode_label} · {primary_cat}",
        country=country,
        language=language,
        category=primary_cat,
        url=primary_url,
        source_type=source_type,
        group=group_str,
        availability="proxy_recommended" if is_geo_blocked else "unknown",
        notes=" | ".join(notes_parts),
        backup_urls=backup_urls,
    )


def _load_bundled_raw() -> dict:
    path = _catalog_resource_path()
    if not path.is_file():
        return {"v": 1, "modes": {}}
    opener = lzma.open if path.suffix.lower() == ".xz" else gzip.open
    with opener(path, "rb") as fh:
        data = json.loads(fh.read().decode("utf-8"))
    if not isinstance(data, dict):
        return {"v": 1, "modes": {}}
    return data


# Keep lru_cache-compatible attributes without permanently pinning ~23 MiB of raw JSON in RAM.
_load_bundled_raw.cache_clear = lambda: None  # type: ignore[attr-defined]
_load_bundled_raw.__wrapped__ = _load_bundled_raw  # type: ignore[attr-defined]


def _row_has_candidate_source(row: object) -> bool:
    if not isinstance(row, (list, tuple)) or len(row) < 8:
        return False
    streams = row[4]
    if isinstance(streams, (list, tuple)):
        for s in streams:
            if isinstance(s, str) and s.startswith(("http://", "https://")):
                return True
    youtube = row[5]
    if isinstance(youtube, (list, tuple)):
        for y in youtube:
            if isinstance(y, str) and y.startswith(("http://", "https://")):
                return True
    return False


@functools.lru_cache(maxsize=4)
def _load_lightweight_counts_cached(
    path_key: str,
    mtime_ns: int,
    size_bytes: int,
) -> tuple[dict[str, int], dict[str, dict[str, int]]]:
    """Compute summary & per-category counts directly from raw catalog without building LiveChannel objects."""
    del path_key, mtime_ns, size_bytes
    raw = _load_bundled_raw()
    modes_blob = raw.get("modes") or {}
    per_mode_counts: dict[str, dict[str, int]] = {}
    summary: dict[str, int] = {}
    total = 0
    for mode in ("tv", "radio", "webcams"):
        blob = modes_blob.get(mode) or {}
        cats = list(blob.get("cats") or ())
        items = blob.get("items") or ()
        cat_counts: dict[str, int] = {"all": 0}
        valid_slugs = {spec.slug for spec in FAMELACK_CATEGORIES.get(mode, ())}
        for spec in FAMELACK_CATEGORIES.get(mode, ()):
            cat_counts[spec.slug] = 0
        mode_total = 0
        for row in items:
            if not _row_has_candidate_source(row):
                continue
            mode_total += 1
            cat_idxs = row[7]
            if cat_idxs:
                for idx in cat_idxs:
                    if isinstance(idx, int) and 0 <= idx < len(cats):
                        slug = cats[idx]
                        if slug in valid_slugs:
                            cat_counts[slug] += 1
        cat_counts["all"] = mode_total
        per_mode_counts[mode] = cat_counts
        summary[mode] = mode_total
        total += mode_total
    summary["total"] = total
    summary["categories"] = sum(len(v) for v in FAMELACK_CATEGORIES.values())
    return summary, per_mode_counts


def _get_lightweight_counts() -> tuple[dict[str, int], dict[str, dict[str, int]]]:
    path = _catalog_resource_path()
    try:
        st = path.stat()
        key = (str(path), int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        key = (str(path), 0, 0)
    return _load_lightweight_counts_cached(*key)


@functools.lru_cache(maxsize=4)
def _load_mode_index(mode: str) -> tuple[tuple[LiveChannel, ...], dict[str, tuple[LiveChannel, ...]]]:
    """Build and cache ``(all_channels, by_slug_channels)`` for one Famelack mode."""
    raw = _load_bundled_raw()
    mode_blob = (raw.get("modes") or {}).get(mode) or {}
    cats = list(mode_blob.get("cats") or ())
    items = mode_blob.get("items") or ()
    all_channels: list[LiveChannel] = []
    by_slug: dict[str, list[LiveChannel]] = {spec.slug: [] for spec in FAMELACK_CATEGORIES.get(mode, ())}
    for row in items:
        if not isinstance(row, (list, tuple)) or len(row) < 8:
            continue
        nid, raw_name, cc, langs, streams, yt, geo, cat_idxs = row[:8]
        slugs = [cats[i] for i in (cat_idxs or ()) if isinstance(i, int) and 0 <= i < len(cats)]
        ch = _build_channel_from_fields(
            mode=mode,
            nanoid=str(nid or ""),
            raw_name=str(raw_name or ""),
            country_code=str(cc or ""),
            lang_codes=langs or (),
            streams=streams or (),
            youtube=yt or (),
            is_geo_blocked=bool(geo),
            category_slugs=slugs,
        )
        if ch is None:
            continue
        all_channels.append(ch)
        for s in slugs:
            if s in by_slug:
                by_slug[s].append(ch)
    return tuple(all_channels), {slug: tuple(chs) for slug, chs in by_slug.items()}


def get_famelack_channels(mode: str, category_slug: str = "all") -> tuple[LiveChannel, ...]:
    """Return offline bundled LiveChannel tuple for ``(mode, category_slug)`` instantaneously."""
    norm_mode = str(mode or "").strip().lower()
    if norm_mode not in FAMELACK_MODE_MAP:
        return ()
    norm_slug = str(category_slug or "all").strip().lower() or "all"
    all_chs, by_slug = _load_mode_index(norm_mode)
    if norm_slug == "all":
        return all_chs
    return by_slug.get(norm_slug, ())


def get_famelack_category_counts(mode: str) -> dict[str, int]:
    """Return exact channel counts per slug (including ``'all'``) for a Famelack mode."""
    norm_mode = str(mode or "").strip().lower()
    if norm_mode not in FAMELACK_MODE_MAP:
        return {}
    _summary, per_mode = _get_lightweight_counts()
    counts = per_mode.get(norm_mode)
    if counts is not None:
        return dict(counts)
    all_chs, by_slug = _load_mode_index(norm_mode)
    out: dict[str, int] = {"all": len(all_chs)}
    for spec in FAMELACK_CATEGORIES.get(norm_mode, ()):
        out[spec.slug] = len(by_slug.get(spec.slug, ()))
    return out


def get_famelack_summary_counts() -> dict[str, int]:
    """Return ``{'tv': N, 'radio': N, 'webcams': N, 'total': N, 'categories': 78}`` without materializing LiveChannel objects."""
    summary, _per_mode = _get_lightweight_counts()
    return dict(summary)


def search_famelack_channels(
    keyword: str,
    *,
    modes: tuple[str, ...] = ("tv", "radio", "webcams"),
    limit: int = 800,
) -> tuple[LiveChannel, ...]:
    """Fast substring search across bundled Famelack TV, Radio, and Webcam catalogs."""
    kw = str(keyword or "").strip().casefold()
    if not kw:
        return ()
    compact_kw = "".join(ch for ch in kw if ch.isalnum() or ord(ch) > 127)
    matched: list[LiveChannel] = []
    seen_urls: set[str] = set()
    cap = max(1, int(limit or 800))
    for mode in modes:
        all_chs, _ = _load_mode_index(mode)
        for ch in all_chs:
            if ch.url in seen_urls:
                continue
            hay = f"{ch.name} {ch.country} {ch.language} {ch.category} {ch.group} {ch.provider} {ch.notes}".casefold()
            if kw in hay or (compact_kw and len(compact_kw) >= 2 and compact_kw in hay.replace(" ", "").replace("-", "")):
                seen_urls.add(ch.url)
                matched.append(ch)
                if len(matched) >= cap:
                    return tuple(matched)
    return tuple(matched)


def parse_famelack_json_items(
    payload: list[dict],
    *,
    mode: str,
    category_slug: str = "all",
) -> tuple[LiveChannel, ...]:
    """Parse raw Famelack category/country JSON array into validated ``LiveChannel`` entries."""
    norm_mode = str(mode or "").strip().lower()
    if norm_mode not in FAMELACK_MODE_MAP:
        raise LiveCatalogError(f"不支持的全球直播模式：{mode}")
    if not isinstance(payload, list):
        raise LiveCatalogError("全球频道 JSON 格式无效")
    norm_slug = str(category_slug or "all").strip().lower() or "all"
    # Enrich with bundled category tags when syncing 'all' so fine-grained category filtering survives online sync.
    bundled_cat_by_key: dict[str, tuple[str, str]] = {}
    if norm_slug == "all":
        bundled_all, _ = _load_mode_index(norm_mode)
        for bch in bundled_all:
            bundled_cat_by_key[bch.key] = (bch.category, bch.group)
    out: list[LiveChannel] = []
    seen_urls: set[str] = set()
    for item in payload:
        if not isinstance(item, dict):
            continue
        raw_sources = item.get("sources")
        sources: dict = raw_sources if isinstance(raw_sources, dict) else {}
        raw_langs = item.get("languages")
        raw_streams = sources.get("streams")
        raw_yt = sources.get("youtube")
        ch = _build_channel_from_fields(
            mode=norm_mode,
            nanoid=str(item.get("nanoid") or ""),
            raw_name=str(item.get("name") or ""),
            country_code=str(item.get("country") or ""),
            lang_codes=[str(x) for x in raw_langs] if isinstance(raw_langs, list) else (),
            streams=[str(x) for x in raw_streams] if isinstance(raw_streams, list) else (),
            youtube=[str(x) for x in raw_yt] if isinstance(raw_yt, list) else (),
            is_geo_blocked=bool(item.get("isGeoBlocked")),
            category_slugs=([norm_slug] if norm_slug != "all" else ()),
            fallback_slug=norm_slug,
        )
        if ch is None or ch.url in seen_urls:
            continue
        if norm_slug == "all" and ch.key in bundled_cat_by_key:
            b_cat, b_grp = bundled_cat_by_key[ch.key]
            mode_lbl = FAMELACK_MODE_MAP[norm_mode].label
            ch = LiveChannel(
                key=ch.key,
                name=ch.name,
                provider=f"{mode_lbl} · {b_cat}",
                country=ch.country,
                language=ch.language,
                category=b_cat,
                url=ch.url,
                source_type=ch.source_type,
                logo=ch.logo,
                group=b_grp,
                availability=ch.availability,
                auth_required=ch.auth_required,
                premium=ch.premium,
                notes=ch.notes,
                referrer=ch.referrer,
                user_agent=ch.user_agent,
                tvg_id=ch.tvg_id,
                backup_urls=ch.backup_urls,
            )
        seen_urls.add(ch.url)
        out.append(ch)
    if not out:
        raise LiveCatalogError("没有解析到有效的公开直播频道")
    return tuple(out)


def fetch_famelack_category_online(
    mode: str,
    category_slug: str = "all",
    *,
    cancel=None,
    timeout: float = 12.0,
) -> tuple[LiveChannel, ...]:
    """Fetch live updated Famelack JSON for ``(mode, category_slug)`` via bounded SSRF-safe HTTP."""
    norm_mode = str(mode or "").strip().lower()
    if norm_mode not in FAMELACK_MODE_MAP:
        raise LiveCatalogError(f"不支持的全球直播模式：{mode}")
    norm_slug = str(category_slug or "all").strip().lower() or "all"
    valid_slugs = {"all"} | {spec.slug for spec in FAMELACK_CATEGORIES.get(norm_mode, ())}
    if norm_slug not in valid_slugs:
        raise LiveCatalogError(f"未知的全球频道分类：{category_slug}")
    url = f"{FAMELACK_DATA_ROOT}/{norm_mode}/categories/{norm_slug}.json"
    validate_public_http_url(url, resolve_dns=False)
    try:
        response = _runtime_fetch_document(
            url,
            cancel=cancel,
            timeout=timeout,
            max_bytes=MAX_FAMELACK_BYTES,
            user_agent=_USER_AGENT,
        )
    except Exception as exc:
        if cancel and cancel():
            raise LiveCatalogError("已取消同步") from None
        raise LiveCatalogError(f"全球频道目录连接失败（{type(exc).__name__}）") from None
    if getattr(response, "status", 0) != 200:
        raise LiveCatalogError(f"全球频道目录返回 HTTP {getattr(response, 'status', '错误')}")
    body = getattr(response, "body", b"") or b""
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception:
        raise LiveCatalogError("全球频道目录 JSON 解析失败") from None
    return parse_famelack_json_items(payload, mode=norm_mode, category_slug=norm_slug)


def load_famelack_source(
    mode: str,
    category_slug: str = "all",
    *,
    online: bool = False,
    cancel=None,
    timeout: float = 10.0,
) -> tuple[LiveChannel, ...]:
    """Load channels for a Famelack mode/category; tries online when requested with instant offline fallback."""
    offline = get_famelack_channels(mode, category_slug)
    if not online:
        return offline
    try:
        return fetch_famelack_category_online(mode, category_slug, cancel=cancel, timeout=timeout)
    except LiveCatalogError:
        if offline:
            return offline
        raise


def parse_famelack_source_key(source_key: str) -> tuple[str, str] | None:
    """Resolve ``famelack-tv`` / ``fl-tv-news`` style keys into ``(mode, category_slug)``."""
    raw = str(source_key or "").strip().lower()
    if raw in {"famelack-tv", "fl-tv", "fl-tv-all"}:
        return ("tv", "all")
    if raw in {"famelack-radio", "fl-radio", "fl-radio-all"}:
        return ("radio", "all")
    if raw in {"famelack-webcams", "fl-webcams", "fl-webcams-all"}:
        return ("webcams", "all")
    if raw.startswith("fl-"):
        rest = raw[3:]
        for mode in ("tv", "radio", "webcams"):
            prefix = f"{mode}-"
            if rest.startswith(prefix):
                slug = rest[len(prefix):]
                valid = {"all"} | {s.slug for s in FAMELACK_CATEGORIES[mode]}
                if slug in valid:
                    return (mode, slug)
    return None


def clear_famelack_cache() -> None:
    """Clear in-memory LRU caches (used by tests)."""
    _load_mode_index.cache_clear()
    _load_lightweight_counts_cached.cache_clear()
    _load_bundled_raw.cache_clear()
