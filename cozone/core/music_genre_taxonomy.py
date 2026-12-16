"""Complete 24-genre music taxonomy, artist knowledge graph, and 8D acoustic tagger.

Provides a deterministic, pure-stdlib taxonomy covering 24 music genres grouped
into both 4 canonical UI families (``GENRE_FAMILIES``) and 6 finer-grained
display families (``GENRE_FAMILIES_6``), an 8-dimensional acoustic centroid
space (``ACOUSTIC_DIM_NAMES``), a curated multilingual artist and keyword
knowledge graph, and :class:`GenreAcousticTagger` for track classification and
cosine similarity scoring.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import re
from typing import Mapping, Sequence
import unicodedata

ACOUSTIC_DIM_NAMES: tuple[str, ...] = (
    "vocal_intimacy",
    "soundstage_width",
    "sub_bass_energy",
    "instrumental_purity",
    "dynamic_range",
    "tempo_energy",
    "era_warmth",
    "hires_priority",
)

_ACOUSTIC_DIM_COUNT = len(ACOUSTIC_DIM_NAMES)


@dataclass(frozen=True)
class GenreFamilySpec:
    """High-level music genre family grouping for navigation and filtering."""

    family_id: str
    title_zh: str
    subtitle_zh: str
    genre_ids: tuple[str, ...]


@dataclass(frozen=True)
class GenreSpec:
    """Full metadata and 8D acoustic centroid for one of the 24 music genres."""

    genre_id: str
    family_id: str
    title_zh: str
    short_label: str
    subtitle_zh: str
    hifi_affinity: float
    acoustic_centroid: tuple[float, float, float, float, float, float, float, float]
    seed_queries: tuple[str, ...]
    keywords: tuple[str, ...]
    representative_artists: tuple[str, ...]


@dataclass(frozen=True)
class TrackFeatureVector:
    """Multi-label genre distribution and 8D acoustic feature vector for a track."""

    primary_genre: str
    genre_weights: dict[str, float]
    acoustic_vector: tuple[float, ...]
    hifi_stage_score: float

    def to_dict(self) -> dict[str, object]:
        return {
            "primary_genre": self.primary_genre,
            "genre_weights": dict(self.genre_weights),
            "acoustic_vector": list(self.acoustic_vector),
            "hifi_stage_score": self.hifi_stage_score,
        }


# ---------------------------------------------------------------------------
# 4 Canonical UI Families (4 x 6 = 24 genres) + 6 Display Families (6 x 4 = 24)
# ---------------------------------------------------------------------------

GENRE_FAMILIES: tuple[GenreFamilySpec, ...] = (
    GenreFamilySpec(
        family_id="pop_region",
        title_zh="流行与地区",
        subtitle_zh="华语港台、欧美日韩与独立音乐",
        genre_ids=("cpop", "cantopop", "western_pop", "jpop", "kpop", "indie"),
    ),
    GenreFamilySpec(
        family_id="hifi_instrumental",
        title_zh="发烧与器乐",
        subtitle_zh="古典交响、爵士发烧与现场原声",
        genre_ids=(
            "classical",
            "jazz_blues",
            "audiophile_vocal",
            "new_age_ambient",
            "chamber_solo",
            "live_soundboard",
        ),
    ),
    GenreFamilySpec(
        family_id="rock_groove",
        title_zh="摇滚与律动",
        subtitle_zh="摇滚民谣、节奏说唱与电子合成",
        genre_ids=(
            "rock_metal",
            "folk_acoustic",
            "rnb_soul",
            "hiphop",
            "edm_synthwave",
            "city_pop_funk",
        ),
    ),
    GenreFamilySpec(
        family_id="eastern_screen",
        title_zh="国风与银幕",
        subtitle_zh="东方民乐、影视动漫与有声节目",
        genre_ids=(
            "guofeng_folk",
            "gufeng_opera",
            "ost_score",
            "acg_anime",
            "game_ost",
            "podcast",
        ),
    ),
)

GENRE_FAMILIES_6: tuple[GenreFamilySpec, ...] = (
    GenreFamilySpec(
        family_id="mandopop_eastern",
        title_zh="华语与东方声韵",
        subtitle_zh="华语流行、粤语港乐与国风戏腔",
        genre_ids=("cpop", "cantopop", "guofeng_folk", "gufeng_opera"),
    ),
    GenreFamilySpec(
        family_id="global_pop_indie",
        title_zh="全球流行与独立",
        subtitle_zh="欧美日韩流行与独立音乐人",
        genre_ids=("western_pop", "jpop", "kpop", "indie"),
    ),
    GenreFamilySpec(
        family_id="audiophile_classical",
        title_zh="发烧古典与现场",
        subtitle_zh="交响室内乐、发烧人声与现场母带",
        genre_ids=("classical", "audiophile_vocal", "chamber_solo", "live_soundboard"),
    ),
    GenreFamilySpec(
        family_id="jazz_ambient_groove",
        title_zh="爵士氛围与律动",
        subtitle_zh="爵士蓝调、纯音、R&B 与都市放克",
        genre_ids=("jazz_blues", "new_age_ambient", "rnb_soul", "city_pop_funk"),
    ),
    GenreFamilySpec(
        family_id="rock_folk_electronic",
        title_zh="摇滚民谣与电音",
        subtitle_zh="摇滚金属、民谣、说唱与合成器",
        genre_ids=("rock_metal", "folk_acoustic", "hiphop", "edm_synthwave"),
    ),
    GenreFamilySpec(
        family_id="screen_acg_podcast",
        title_zh="银幕动漫与播客",
        subtitle_zh="影视原声、动漫、游戏交响与播客",
        genre_ids=("ost_score", "acg_anime", "game_ost", "podcast"),
    ),
)

GENRE_FAMILY_BY_ID: dict[str, GenreFamilySpec] = {
    fam.family_id: fam for fam in GENRE_FAMILIES
}
ALL_GENRE_FAMILIES_BY_ID: dict[str, GenreFamilySpec] = {
    **GENRE_FAMILY_BY_ID,
    **{fam.family_id: fam for fam in GENRE_FAMILIES_6},
}

# ---------------------------------------------------------------------------
# All 24 Complete Music Genre Specifications
# ---------------------------------------------------------------------------

ALL_24_GENRES: tuple[GenreSpec, ...] = (
    # ---- Family 1: pop_region (流行与地区) ----
    GenreSpec(
        genre_id="cpop",
        family_id="pop_region",
        title_zh="华语流行",
        short_label="华语",
        subtitle_zh="国语金曲、流行人声与当代唱作",
        hifi_affinity=0.70,
        acoustic_centroid=(0.84, 0.56, 0.48, 0.44, 0.54, 0.56, 0.66, 0.68),
        seed_queries=(
            "周杰伦 晴天",
            "林俊杰 江南",
            "周深 大鱼",
            "邓紫棋 泡沫",
            "孙燕姿 遇见",
            "毛不易 消愁",
        ),
        keywords=(
            "华语流行",
            "国语",
            "华语",
            "mandopop",
            "c-pop",
            "cpop",
            "中文流行",
            "抒情流行",
            "华语金曲",
            "晴天",
            "七里香",
            "江南",
            "消愁",
            "泡沫",
        ),
        representative_artists=(
            "周杰伦",
            "林俊杰",
            "周深",
            "邓紫棋",
            "孙燕姿",
            "毛不易",
            "梁静茹",
            "张惠妹",
        ),
    ),
    GenreSpec(
        genre_id="cantopop",
        family_id="pop_region",
        title_zh="粤语港乐",
        short_label="港乐",
        subtitle_zh="香港黄金年代粤语金曲与经典声线",
        hifi_affinity=0.78,
        acoustic_centroid=(0.86, 0.60, 0.44, 0.50, 0.60, 0.50, 0.88, 0.76),
        seed_queries=(
            "陈奕迅 富士山下",
            "张学友 遥远的她",
            "张国荣 风继续吹",
            "王菲 约定",
            "林忆莲 至少还有你",
            "Beyond 海阔天空",
        ),
        keywords=(
            "粤语",
            "港乐",
            "广东歌",
            "cantopop",
            "cantonese",
            "富士山下",
            "海阔天空",
            "千千阙歌",
            "光辉岁月",
            "讲不出再见",
            "风继续吹",
            "偏偏喜欢你",
            "一生何求",
            "红日",
            "浮夸",
            "喜帖街",
            "钟无艳",
            "明年今日",
            "沧海一声笑",
        ),
        representative_artists=(
            "陈奕迅",
            "张学友",
            "王菲",
            "林忆莲",
            "张国荣",
            "Beyond",
            "陈百强",
            "谭咏麟",
        ),
    ),
    GenreSpec(
        genre_id="western_pop",
        family_id="pop_region",
        title_zh="欧美流行",
        short_label="欧美",
        subtitle_zh="全球榜单热单、流行舞曲与欧美唱将",
        hifi_affinity=0.68,
        acoustic_centroid=(0.76, 0.58, 0.64, 0.36, 0.46, 0.72, 0.46, 0.66),
        seed_queries=(
            "Adele Rolling in the Deep",
            "Taylor Swift Cruel Summer",
            "Billie Eilish Birds of a Feather",
            "Dua Lipa Levitating",
            "Coldplay Yellow",
            "Michael Jackson Billie Jean",
        ),
        keywords=(
            "欧美流行",
            "欧美",
            "billboard",
            "western pop",
            "english pop",
            "synth-pop",
            "dance pop",
            "electropop",
            "mainstream pop",
            "grammy",
            "rolling in the deep",
            "billie jean",
        ),
        representative_artists=(
            "Taylor Swift",
            "Adele",
            "Billie Eilish",
            "Ed Sheeran",
            "Dua Lipa",
            "Coldplay",
            "Michael Jackson",
            "Lana Del Rey",
        ),
    ),
    GenreSpec(
        genre_id="jpop",
        family_id="pop_region",
        title_zh="J-Pop 日音",
        short_label="日音",
        subtitle_zh="东京都市流行、日式唱作与乐队旋律",
        hifi_affinity=0.76,
        acoustic_centroid=(0.74, 0.64, 0.54, 0.52, 0.56, 0.70, 0.58, 0.76),
        seed_queries=(
            "YOASOBI 夜に駆ける",
            "米津玄师 Lemon",
            "宇多田光 First Love",
            "Official髭男dism Pretender",
            "玉置浩二 行かないで",
            "藤井风 死ぬのがいいわ",
        ),
        keywords=(
            "j-pop",
            "jpop",
            "日音",
            "日语",
            "日系",
            "oricon",
            "邦乐",
            "first love",
            "lemon",
            "pretender",
            "夜に駆ける",
            "行かないで",
            "丸之内虐待狂",
        ),
        representative_artists=(
            "YOASOBI",
            "米津玄师",
            "宇多田光",
            "Official髭男dism",
            "椎名林檎",
            "玉置浩二",
            "Aimyon",
            "藤井风",
        ),
    ),
    GenreSpec(
        genre_id="kpop",
        family_id="pop_region",
        title_zh="K-Pop 韩流",
        short_label="韩流",
        subtitle_zh="韩国流行团体、节奏编曲与高能舞曲",
        hifi_affinity=0.64,
        acoustic_centroid=(0.70, 0.56, 0.78, 0.28, 0.38, 0.88, 0.34, 0.62),
        seed_queries=(
            "NewJeans Ditto",
            "IU Blueming",
            "BLACKPINK How You Like That",
            "BTS Dynamite",
            "aespa Supernova",
            "BIGBANG Haru Haru",
        ),
        keywords=(
            "k-pop",
            "kpop",
            "韩流",
            "韩语",
            "韩国流行",
            "女团",
            "男团",
            "idol group",
            "melon",
            "dynamite",
            "ditto",
            "hype boy",
        ),
        representative_artists=(
            "IU",
            "NewJeans",
            "BTS",
            "BLACKPINK",
            "TWICE",
            "aespa",
            "BIGBANG",
            "EXO",
        ),
    ),
    GenreSpec(
        genre_id="indie",
        family_id="pop_region",
        title_zh="独立音乐",
        short_label="独立",
        subtitle_zh="独立乐队、梦幻流行与小众实验编曲",
        hifi_affinity=0.75,
        acoustic_centroid=(0.68, 0.70, 0.50, 0.62, 0.66, 0.58, 0.70, 0.74),
        seed_queries=(
            "LAWA 火花",
            "万能青年旅店 杀死那个石家庄人",
            "草东没有派对 大风吹",
            "Radiohead Creep",
            "落日飞车 My Jinji",
            "郭顶 水星记",
        ),
        keywords=(
            "独立音乐",
            "独立摇滚",
            "另类流行",
            "indie",
            "indie pop",
            "indie rock",
            "alternative",
            "dream pop",
            "shoegaze",
            "post-rock",
            "后摇",
            "钉鞋",
            "梦幻流行",
            "杀死那个石家庄人",
            "大风吹",
            "水星记",
        ),
        representative_artists=(
            "LAWA",
            "万能青年旅店",
            "草东没有派对",
            "Radiohead",
            "落日飞车",
            "告五人",
            "郭顶",
            "Tame Impala",
        ),
    ),
    # ---- Family 2: hifi_instrumental (发烧与器乐) ----
    GenreSpec(
        genre_id="classical",
        family_id="hifi_instrumental",
        title_zh="古典交响",
        short_label="古典",
        subtitle_zh="管弦乐团、交响协奏与音乐厅大动态",
        hifi_affinity=0.98,
        acoustic_centroid=(0.14, 0.98, 0.42, 0.98, 0.98, 0.44, 0.72, 0.98),
        seed_queries=(
            "Karajan Beethoven Symphony No. 9",
            "Berlin Philharmonic Tchaikovsky Symphony No. 6",
            "Vivaldi The Four Seasons",
            "Mahler Symphony No. 5",
            "Mozart Symphony No. 40",
            "Rachmaninoff Piano Concerto No. 2",
        ),
        keywords=(
            "古典",
            "交响",
            "交响曲",
            "交响乐",
            "管弦乐",
            "爱乐",
            "协奏曲",
            "序曲",
            "classical",
            "symphony",
            "philharmonic",
            "orchestra",
            "concerto",
            "overture",
            "baroque",
            "requiem",
            "adagio",
            "allegro",
            "deutsche grammophon",
            "decca",
        ),
        representative_artists=(
            "Karajan",
            "Berlin Philharmonic",
            "Vienna Philharmonic",
            "Claudio Abbado",
            "Leonard Bernstein",
            "Beethoven",
            "Mozart",
            "Tchaikovsky",
        ),
    ),
    GenreSpec(
        genre_id="jazz_blues",
        family_id="hifi_instrumental",
        title_zh="爵士蓝调",
        short_label="爵士",
        subtitle_zh="萨克斯、钢琴三重奏与布鲁斯摇摆",
        hifi_affinity=0.94,
        acoustic_centroid=(0.52, 0.86, 0.56, 0.88, 0.90, 0.48, 0.90, 0.94),
        seed_queries=(
            "Miles Davis So What",
            "Bill Evans Waltz for Debby",
            "Norah Jones Don't Know Why",
            "Diana Krall The Look of Love",
            "Dave Brubeck Take Five",
            "John Coltrane Blue Train",
        ),
        keywords=(
            "爵士",
            "蓝调",
            "布鲁斯",
            "萨克斯",
            "波萨诺瓦",
            "jazz",
            "blues",
            "bebop",
            "bossa nova",
            "swing",
            "cool jazz",
            "hard bop",
            "saxophone",
            "blue note",
            "kind of blue",
            "take five",
            "waltz for debby",
            "autumn leaves",
            "so what",
        ),
        representative_artists=(
            "Miles Davis",
            "Bill Evans",
            "John Coltrane",
            "Norah Jones",
            "Diana Krall",
            "Chet Baker",
            "Dave Brubeck",
            "B.B. King",
        ),
    ),
    GenreSpec(
        genre_id="audiophile_vocal",
        family_id="hifi_instrumental",
        title_zh="发烧人声",
        short_label="发烧",
        subtitle_zh="近场人声试音、口型定位与高解析母带",
        hifi_affinity=0.96,
        acoustic_centroid=(0.96, 0.82, 0.46, 0.76, 0.88, 0.32, 0.88, 0.96),
        seed_queries=(
            "蔡琴 渡口",
            "赵鹏 船歌",
            "陈洁丽 一水隔天涯",
            "童丽 烟花三月",
            "Eva Cassidy Fields of Gold",
            "Susan Wong Close to You",
        ),
        keywords=(
            "发烧人声",
            "发烧",
            "试音",
            "天碟",
            "人声试音",
            "女声发烧",
            "男低音",
            "人声低音炮",
            "渡口",
            "船歌",
            "audiophile",
            "audiophile vocal",
            "reference vocal",
            "hqcd",
            "xrcd",
            "sacd",
            "雨林唱片",
            "柏菲",
            "瑞鸣",
        ),
        representative_artists=(
            "蔡琴",
            "赵鹏",
            "陈洁丽",
            "童丽",
            "陈洁仪",
            "区瑞强",
            "Eva Cassidy",
            "Patricia Barber",
        ),
    ),
    GenreSpec(
        genre_id="new_age_ambient",
        family_id="hifi_instrumental",
        title_zh="纯音新世纪",
        short_label="纯音",
        subtitle_zh="钢琴纯音、自然氛围与冥想声景",
        hifi_affinity=0.88,
        acoustic_centroid=(0.16, 0.90, 0.34, 0.92, 0.82, 0.22, 0.68, 0.88),
        seed_queries=(
            "坂本龙一 Merry Christmas Mr. Lawrence",
            "Secret Garden Song from a Secret Garden",
            "Brian Eno Music for Airports",
            "Ludovico Einaudi Nuvole Bianche",
            "Enya Only Time",
            "Max Richter On the Nature of Daylight",
        ),
        keywords=(
            "纯音",
            "纯音乐",
            "新世纪",
            "轻音乐",
            "氛围",
            "冥想",
            "助眠",
            "钢琴纯音",
            "自然声景",
            "new age",
            "ambient",
            "minimalism",
            "neoclassical",
            "meditation",
            "chillout",
            "soundscape",
            "piano instrumental",
            "sleep music",
        ),
        representative_artists=(
            "坂本龙一",
            "Brian Eno",
            "Secret Garden",
            "Enya",
            "Yanni",
            "Max Richter",
            "Ludovico Einaudi",
            "Nils Frahm",
        ),
    ),
    GenreSpec(
        genre_id="chamber_solo",
        family_id="hifi_instrumental",
        title_zh="室内乐独奏",
        short_label="室内乐",
        subtitle_zh="弦乐四重奏、独奏钢琴与大提琴录音",
        hifi_affinity=0.96,
        acoustic_centroid=(0.10, 0.88, 0.30, 0.99, 0.95, 0.38, 0.78, 0.96),
        seed_queries=(
            "Yo-Yo Ma Bach Cello Suite No. 1",
            "Martha Argerich Chopin Nocturne",
            "Yuja Wang Rachmaninoff Etude",
            "Glenn Gould Goldberg Variations",
            "Hilary Hahn Bach Violin Partita",
            "Itzhak Perlman Paganini Caprice",
        ),
        keywords=(
            "室内乐",
            "独奏",
            "奏鸣曲",
            "四重奏",
            "三重奏",
            "大提琴独奏",
            "小提琴独奏",
            "钢琴独奏",
            "夜曲",
            "练习曲",
            "前奏曲",
            "无伴奏大提琴",
            "哥德堡变奏曲",
            "chamber",
            "sonata",
            "string quartet",
            "piano trio",
            "cello suite",
            "violin partita",
            "nocturne",
            "etude",
            "prelude",
            "goldberg variations",
            "solo piano",
        ),
        representative_artists=(
            "Yo-Yo Ma",
            "Martha Argerich",
            "Yuja Wang",
            "Glenn Gould",
            "Hilary Hahn",
            "Itzhak Perlman",
            "Lang Lang",
            "Jacqueline du Pré",
        ),
    ),
    GenreSpec(
        genre_id="live_soundboard",
        family_id="hifi_instrumental",
        title_zh="现场无损",
        short_label="现场",
        subtitle_zh="音乐会实录、不插电舞台与调音台母带",
        hifi_affinity=0.92,
        acoustic_centroid=(0.74, 0.94, 0.58, 0.78, 0.88, 0.64, 0.76, 0.92),
        seed_queries=(
            "Eagles Hotel California Live on MTV 1994",
            "Eric Clapton Tears in Heaven Unplugged",
            "Nils Lofgren Keith Don't Go Acoustic Live",
            "Grateful Dead Cornell 1977 Soundboard",
            "陈奕迅 Duo 演唱会 Live",
            "Beyond Live 1991 生命接触演唱会",
        ),
        keywords=(
            "现场无损",
            "现场版",
            "现场实录",
            "演唱会",
            "音乐会",
            "不插电",
            "调音台",
            "unplugged",
            "soundboard",
            "live at",
            "live in",
            "live recording",
            "live concert",
            "mtv unplugged",
            "acoustic live",
            "in concert",
            "bootleg",
        ),
        representative_artists=(
            "Grateful Dead",
            "Phish",
            "Nils Lofgren",
            "Eric Clapton",
            "Dave Matthews Band",
            "Snarky Puppy",
            "Billy Strings",
            "Goose",
        ),
    ),
    # ---- Family 3: rock_groove (摇滚与律动) ----
    GenreSpec(
        genre_id="rock_metal",
        family_id="rock_groove",
        title_zh="摇滚金属",
        short_label="摇滚",
        subtitle_zh="经典摇滚、失真吉他与重型鼓组能量",
        hifi_affinity=0.78,
        acoustic_centroid=(0.64, 0.72, 0.74, 0.64, 0.62, 0.88, 0.68, 0.76),
        seed_queries=(
            "Pink Floyd Comfortably Numb",
            "Queen Bohemian Rhapsody",
            "许巍 蓝莲花",
            "Eagles Hotel California",
            "Linkin Park Numb",
            "Metallica Enter Sandman",
        ),
        keywords=(
            "摇滚",
            "金属",
            "重金属",
            "硬摇滚",
            "朋克",
            "迷幻摇滚",
            "前卫摇滚",
            "rock",
            "metal",
            "heavy metal",
            "hard rock",
            "progressive rock",
            "punk",
            "grunge",
            "classic rock",
            "bohemian rhapsody",
            "comfortably numb",
            "hotel california",
            "蓝莲花",
            "曾经的你",
        ),
        representative_artists=(
            "Pink Floyd",
            "许巍",
            "Queen",
            "Led Zeppelin",
            "Nirvana",
            "Metallica",
            "Linkin Park",
            "Eagles",
        ),
    ),
    GenreSpec(
        genre_id="folk_acoustic",
        family_id="rock_groove",
        title_zh="民谣原声",
        short_label="民谣",
        subtitle_zh="木吉他弹唱、城市民谣与叙事人声",
        hifi_affinity=0.84,
        acoustic_centroid=(0.88, 0.68, 0.32, 0.82, 0.76, 0.36, 0.86, 0.82),
        seed_queries=(
            "赵雷 成都",
            "宋冬野 安和桥",
            "陈粒 奇妙能力歌",
            "Bob Dylan Blowin' in the Wind",
            "Simon & Garfunkel The Sound of Silence",
            "房东的猫 云烟成雨",
        ),
        keywords=(
            "民谣",
            "原声",
            "木吉他",
            "弹唱",
            "城市民谣",
            "校园民谣",
            "folk",
            "acoustic",
            "singer-songwriter",
            "indie folk",
            "fingerstyle",
            "安和桥",
            "南方姑娘",
            "董小姐",
            "南山南",
            "理想三旬",
            "奇妙能力歌",
        ),
        representative_artists=(
            "赵雷",
            "宋冬野",
            "陈粒",
            "房东的猫",
            "Bob Dylan",
            "Simon & Garfunkel",
            "Leonard Cohen",
            "老狼",
        ),
    ),
    GenreSpec(
        genre_id="rnb_soul",
        family_id="rock_groove",
        title_zh="R&B 灵魂乐",
        short_label="R&B",
        subtitle_zh="节奏布鲁斯、丝绒转音与律动低频",
        hifi_affinity=0.76,
        acoustic_centroid=(0.86, 0.62, 0.76, 0.44, 0.56, 0.58, 0.76, 0.74),
        seed_queries=(
            "陶喆 爱很简单",
            "方大同 爱爱爱",
            "Frank Ocean Thinkin Bout You",
            "The Weeknd Blinding Lights",
            "Alicia Keys If I Ain't Got You",
            "袁娅维 说散就散",
        ),
        keywords=(
            "r&b",
            "rnb",
            "灵魂乐",
            "节奏布鲁斯",
            "新灵魂乐",
            "soul",
            "neo-soul",
            "motown",
            "contemporary r&b",
            "quiet storm",
            "爱很简单",
            "普通朋友",
            "小镇姑娘",
            "爱爱爱",
        ),
        representative_artists=(
            "陶喆",
            "方大同",
            "袁娅维",
            "Frank Ocean",
            "The Weeknd",
            "Alicia Keys",
            "SZA",
            "Stevie Wonder",
        ),
    ),
    GenreSpec(
        genre_id="hiphop",
        family_id="rock_groove",
        title_zh="说唱嘻哈",
        short_label="说唱",
        subtitle_zh="韵脚节奏、808 低频与街头节拍",
        hifi_affinity=0.60,
        acoustic_centroid=(0.82, 0.44, 0.94, 0.22, 0.36, 0.82, 0.42, 0.56),
        seed_queries=(
            "Kendrick Lamar HUMBLE.",
            "Eminem Lose Yourself",
            "蛋堡 关于小熊",
            "马思唯 崂山道士",
            "Nas N.Y. State of Mind",
            "GAI 华夏",
        ),
        keywords=(
            "说唱",
            "嘻哈",
            "饶舌",
            "中文说唱",
            "hip-hop",
            "hip hop",
            "hiphop",
            "rap",
            "trap",
            "boom bap",
            "cypher",
            "freestyle",
            "drill",
            "lo-fi hip hop",
            "lose yourself",
        ),
        representative_artists=(
            "Kendrick Lamar",
            "Eminem",
            "Drake",
            "Nas",
            "马思唯",
            "蛋堡",
            "GAI",
            "Higher Brothers",
        ),
    ),
    GenreSpec(
        genre_id="edm_synthwave",
        family_id="rock_groove",
        title_zh="电子合成器",
        short_label="电子",
        subtitle_zh="模拟合成器、电音节拍与霓虹氛围",
        hifi_affinity=0.74,
        acoustic_centroid=(0.34, 0.80, 0.92, 0.38, 0.48, 0.86, 0.46, 0.74),
        seed_queries=(
            "Daft Punk Instant Crush",
            "Daft Punk Get Lucky",
            "Kavinsky Nightcall",
            "The Midnight Sunset",
            "Avicii Levels",
            "Porter Robinson Shelter",
        ),
        keywords=(
            "电子",
            "电音",
            "合成器",
            "电子合成器",
            "蒸汽波",
            "赛博朋克",
            "edm",
            "electronic",
            "synthwave",
            "retrowave",
            "vaporwave",
            "cyberpunk",
            "house",
            "deep house",
            "techno",
            "trance",
            "dubstep",
            "future bass",
            "drum and bass",
            "dnb",
            "idm",
            "electro",
            "nightcall",
            "random access memories",
        ),
        representative_artists=(
            "Daft Punk",
            "Avicii",
            "Kavinsky",
            "The Midnight",
            "Porter Robinson",
            "Alan Walker",
            "Deadmau5",
            "Aphex Twin",
        ),
    ),
    GenreSpec(
        genre_id="city_pop_funk",
        family_id="rock_groove",
        title_zh="City Pop 放克",
        short_label="放克",
        subtitle_zh="复古都市律动、贝斯切分与铜管放克",
        hifi_affinity=0.82,
        acoustic_centroid=(0.68, 0.74, 0.76, 0.62, 0.68, 0.78, 0.88, 0.82),
        seed_queries=(
            "竹内玛莉亚 Plastic Love",
            "松原美纪 Stay With Me",
            "山下达郎 Ride on Time",
            "杏里 Remember Summer Days",
            "Earth, Wind & Fire September",
            "Jamiroquai Virtual Insanity",
        ),
        keywords=(
            "city pop",
            "citypop",
            "放克",
            "都市流行",
            "迪斯科",
            "funk",
            "boogie",
            "disco",
            "nu-disco",
            "groove",
            "plastic love",
            "stay with me",
            "真夜中のドア",
            "ride on time",
            "virtual insanity",
        ),
        representative_artists=(
            "山下达郎",
            "竹内玛莉亚",
            "松原美纪",
            "杏里",
            "Earth, Wind & Fire",
            "Jamiroquai",
            "Vulfpeck",
            "大贯妙子",
        ),
    ),
    # ---- Family 4: eastern_screen (国风与银幕) ----
    GenreSpec(
        genre_id="guofeng_folk",
        family_id="eastern_screen",
        title_zh="国风民乐",
        short_label="民乐",
        subtitle_zh="古筝二胡琵琶、竹笛弹拨与东方意境",
        hifi_affinity=0.90,
        acoustic_centroid=(0.36, 0.86, 0.38, 0.94, 0.86, 0.40, 0.88, 0.90),
        seed_queries=(
            "方锦龙 十面埋伏",
            "女子十二乐坊 奇迹",
            "贾鹏芳 睡莲",
            "赵聪 春江花月夜",
            "谭盾 卧虎藏龙",
            "巫娜 高山流水",
        ),
        keywords=(
            "国风民乐",
            "民乐",
            "国乐",
            "古筝",
            "二胡",
            "琵琶",
            "古琴",
            "竹笛",
            "洞箫",
            "唢呐",
            "扬琴",
            "中阮",
            "民族管弦",
            "chinese traditional",
            "guzheng",
            "erhu",
            "pipa",
            "guqin",
            "十面埋伏",
            "高山流水",
            "二泉映月",
            "春江花月夜",
            "渔舟唱晚",
            "彩云追月",
            "梁祝",
        ),
        representative_artists=(
            "方锦龙",
            "女子十二乐坊",
            "谭盾",
            "贾鹏芳",
            "宋飞",
            "吴蛮",
            "赵聪",
            "巫娜",
        ),
    ),
    GenreSpec(
        genre_id="gufeng_opera",
        family_id="eastern_screen",
        title_zh="古风戏腔",
        short_label="古风",
        subtitle_zh="国风词曲、京昆戏腔与古韵男女声",
        hifi_affinity=0.78,
        acoustic_centroid=(0.88, 0.72, 0.36, 0.68, 0.68, 0.48, 0.84, 0.78),
        seed_queries=(
            "银临 牵丝戏",
            "李玉刚 新贵妃醉酒",
            "河图 倾尽天下",
            "双笙 采茶纪",
            "等什么君 辞九门回忆",
            "HITA 赤伶",
        ),
        keywords=(
            "古风",
            "戏腔",
            "京剧",
            "昆曲",
            "越剧",
            "黄梅戏",
            "国风戏腔",
            "古韵",
            "仙侠",
            "gufeng",
            "chinese opera",
            "牵丝戏",
            "赤伶",
            "锦鲤抄",
            "棠梨煎雪",
            "倾尽天下",
            "辞九门回忆",
            "新贵妃醉酒",
            "探窗",
            "典狱司",
        ),
        representative_artists=(
            "银临",
            "河图",
            "双笙",
            "李玉刚",
            "音频怪物",
            "等什么君",
            "HITA",
            "董贞",
        ),
    ),
    GenreSpec(
        genre_id="ost_score",
        family_id="eastern_screen",
        title_zh="影视原声",
        short_label="影视",
        subtitle_zh="电影配乐、剧集主题曲与宽银幕声场",
        hifi_affinity=0.92,
        acoustic_centroid=(0.42, 0.95, 0.68, 0.84, 0.92, 0.56, 0.66, 0.92),
        seed_queries=(
            "Hans Zimmer Time",
            "久石让 天空之城",
            "Hans Zimmer Cornfield Chase",
            "Ennio Morricone Cinema Paradiso",
            "Ramin Djawadi Light of the Seven",
            "John Williams Schindler's List",
        ),
        keywords=(
            "影视原声",
            "电影原声",
            "电影配乐",
            "原声带",
            "电视剧原声",
            "片头曲",
            "片尾曲",
            "插曲",
            "主题曲",
            "配乐",
            "ost",
            "soundtrack",
            "original soundtrack",
            "motion picture",
            "film score",
            "cinema",
            "interstellar",
            "inception",
            "天空之城",
            "千与千寻",
            "菊次郎的夏天",
            "海上钢琴师",
            "星际穿越",
            "盗梦空间",
        ),
        representative_artists=(
            "Hans Zimmer",
            "久石让",
            "Ennio Morricone",
            "John Williams",
            "Ramin Djawadi",
            "Howard Shore",
            "梅林茂",
            "川井宪次",
        ),
    ),
    GenreSpec(
        genre_id="acg_anime",
        family_id="eastern_screen",
        title_zh="ACG 动漫",
        short_label="动漫",
        subtitle_zh="动画主题曲、燃系摇滚与二次元旋律",
        hifi_affinity=0.72,
        acoustic_centroid=(0.76, 0.66, 0.64, 0.48, 0.52, 0.86, 0.42, 0.72),
        seed_queries=(
            "泽野弘之 aLIEz",
            "LiSA 红莲华",
            "RADWIMPS 前前前世",
            "Aimer 残响散歌",
            "高桥洋子 残酷天使的行动纲领",
            "Ado 新时代",
        ),
        keywords=(
            "acg",
            "anime",
            "动漫",
            "动画",
            "二次元",
            "番剧",
            "动画op",
            "动画ed",
            "动漫原声",
            "vocaloid",
            "鬼灭之刃",
            "进击的巨人",
            "咒术回战",
            "新世纪福音战士",
            "evangelion",
            "红莲华",
            "前前前世",
            "残响散歌",
            "残酷天使",
            "推しの子",
            "海贼王",
            "火影忍者",
            "你的名字",
            "铃芽之旅",
            "aliez",
            "aldnoah",
            "attack on titan",
            "guilty crown",
        ),
        representative_artists=(
            "泽野弘之",
            "LiSA",
            "Aimer",
            "RADWIMPS",
            "梶浦由记",
            "Ado",
            "Eve",
            "菅野洋子",
        ),
    ),
    GenreSpec(
        genre_id="game_ost",
        family_id="eastern_screen",
        title_zh="游戏交响",
        short_label="游戏",
        subtitle_zh="游戏原声交响、史诗合唱与电子管弦",
        hifi_affinity=0.90,
        acoustic_centroid=(0.26, 0.94, 0.72, 0.82, 0.88, 0.74, 0.48, 0.90),
        seed_queries=(
            "陈致逸 璃月",
            "HOYO-MiX 枫丹",
            "植松伸夫 Zanarkand",
            "冈部启一 Weight of the World",
            "Jeremy Soule Dragonborn",
            "Toby Fox Megalovania",
        ),
        keywords=(
            "游戏交响",
            "游戏原声",
            "游戏配乐",
            "game ost",
            "video game",
            "vgm",
            "原神",
            "genshin",
            "崩坏",
            "星穹铁道",
            "黑神话",
            "最终幻想",
            "final fantasy",
            "尼尔",
            "nier",
            "塞尔达",
            "zelda",
            "艾尔登法环",
            "elden ring",
            "空洞骑士",
            "hollow knight",
            "undertale",
            "女神异闻录",
            "persona",
            "怪物猎人",
            "黑暗之魂",
            "巫师3",
            "ffxiv",
        ),
        representative_artists=(
            "陈致逸",
            "HOYO-MiX",
            "植松伸夫",
            "近藤浩治",
            "下村阳子",
            "冈部启一",
            "祖坚正庆",
            "Jeremy Soule",
        ),
    ),
    GenreSpec(
        genre_id="podcast",
        family_id="eastern_screen",
        title_zh="有声播客",
        short_label="播客",
        subtitle_zh="深度对谈、人文播客与清晰人声朗读",
        hifi_affinity=0.30,
        acoustic_centroid=(0.98, 0.24, 0.14, 0.16, 0.40, 0.24, 0.54, 0.25),
        seed_queries=(
            "故事FM",
            "忽左忽右",
            "随机波动",
            "日谈公园",
            "声动早咖啡",
            "机核 GADIO",
        ),
        keywords=(
            "播客",
            "有声播客",
            "有声书",
            "电台节目",
            "对谈",
            "访谈",
            "讲书",
            "圆桌",
            "脱口秀",
            "深度对话",
            "podcast",
            "episode",
            "talk show",
            "interview",
            "radio show",
            "audiobook",
            "storyfm",
            "gadio",
        ),
        representative_artists=(
            "故事FM",
            "忽左忽右",
            "随机波动",
            "日谈公园",
            "声动早咖啡",
            "机核",
            "NPR",
            "Huberman Lab",
        ),
    ),
)

GENRE_BY_ID: dict[str, GenreSpec] = {spec.genre_id: spec for spec in ALL_24_GENRES}
GENRE_TAXONOMY_24: tuple[GenreSpec, ...] = ALL_24_GENRES

# Canonical alias table mapping legacy Music Hall / UI / short names to ALL_24_GENRES IDs.
GENRE_ID_ALIASES: dict[str, str] = {
    # pop_region
    "mandopop": "cpop",
    "c-pop": "cpop",
    "chinese_pop": "cpop",
    "hot_charts": "cpop",
    "new_releases": "cpop",
    "cantonese": "cantopop",
    "hk_pop": "cantopop",
    "pop_global": "western_pop",
    "global_pop": "western_pop",
    "english_pop": "western_pop",
    "western": "western_pop",
    "j-pop": "jpop",
    "japanese": "jpop",
    "k-pop": "kpop",
    "korean": "kpop",
    "indie_alt": "indie",
    "alternative": "indie",
    "independent": "indie",
    # hifi_instrumental
    "symphony": "classical",
    "orchestral": "classical",
    "jazz": "jazz_blues",
    "blues": "jazz_blues",
    "audiophile": "audiophile_vocal",
    "dsd_master": "audiophile_vocal",
    "hifi": "audiophile_vocal",
    "hifi_vocal": "audiophile_vocal",
    "ambient_lofi": "new_age_ambient",
    "ambient": "new_age_ambient",
    "new_age": "new_age_ambient",
    "lofi": "new_age_ambient",
    "lo_fi": "new_age_ambient",
    "instrumental": "new_age_ambient",
    "chamber_piano": "chamber_solo",
    "chamber": "chamber_solo",
    "solo_piano": "chamber_solo",
    "live_concert": "live_soundboard",
    "live": "live_soundboard",
    "unplugged": "live_soundboard",
    "soundboard": "live_soundboard",
    # rock_groove
    "rock": "rock_metal",
    "metal": "rock_metal",
    "folk": "folk_acoustic",
    "acoustic": "folk_acoustic",
    "rnb": "rnb_soul",
    "r&b": "rnb_soul",
    "soul": "rnb_soul",
    "blues_soul": "rnb_soul",
    "rap": "hiphop",
    "hip-hop": "hiphop",
    "hip_hop": "hiphop",
    "electronic": "edm_synthwave",
    "electronic_edm": "edm_synthwave",
    "edm": "edm_synthwave",
    "synthwave": "edm_synthwave",
    "city_pop": "city_pop_funk",
    "citypop": "city_pop_funk",
    "funk": "city_pop_funk",
    # eastern_screen
    "guofeng": "guofeng_folk",
    "traditional": "guofeng_folk",
    "minle": "guofeng_folk",
    "gufeng": "gufeng_opera",
    "opera": "gufeng_opera",
    "xiqu": "gufeng_opera",
    "ost": "ost_score",
    "soundtrack": "ost_score",
    "film_score": "ost_score",
    "acg": "acg_anime",
    "anime": "acg_anime",
    "game": "game_ost",
    "vgm": "game_ost",
    "game_music": "game_ost",
    "podcasts": "podcast",
    "audiobook": "podcast",
}

_GENRE_LABEL_TO_ID: dict[str, str] = {}
for _g in ALL_24_GENRES:
    _GENRE_LABEL_TO_ID[_g.title_zh.strip().lower()] = _g.genre_id
    _GENRE_LABEL_TO_ID[_g.short_label.strip().lower()] = _g.genre_id


def normalize_genre_id(genre_id: str) -> str:
    """Resolve a canonical 24-genre ID, legacy alias, or Chinese label to its canonical ID."""
    raw = str(genre_id or "").strip().lower()
    if not raw:
        return ""
    if raw in GENRE_BY_ID:
        return raw
    if raw in GENRE_ID_ALIASES:
        return GENRE_ID_ALIASES[raw]
    normalized = re.sub(r"[\s\-]+", "_", raw)
    if normalized in GENRE_BY_ID:
        return normalized
    if normalized in GENRE_ID_ALIASES:
        return GENRE_ID_ALIASES[normalized]
    if raw in _GENRE_LABEL_TO_ID:
        return _GENRE_LABEL_TO_ID[raw]
    return ""

# ---------------------------------------------------------------------------
# Rich Built-In Artist Knowledge Graph (>= 240 canonical artists + aliases)
# Each canonical artist maps to:
#   (aliases_tuple, weighted_genre_pairs)
# ---------------------------------------------------------------------------

_CANONICAL_ARTIST_ENTRIES: tuple[
    tuple[str, tuple[str, ...], tuple[tuple[str, float], ...]], ...
] = (
    # --- C-Pop (华语流行) ---
    ("周杰伦", ("Jay Chou",), (("cpop", 1.0), ("rnb_soul", 0.34), ("guofeng_folk", 0.22))),
    ("林俊杰", ("JJ Lin",), (("cpop", 1.0), ("rnb_soul", 0.28))),
    ("周深", ("Charlie Zhou",), (("cpop", 1.0), ("ost_score", 0.58), ("gufeng_opera", 0.36))),
    ("邓紫棋", ("G.E.M.", "G.E.M. 邓紫棋"), (("cpop", 1.0), ("rock_metal", 0.30))),
    ("毛不易", ("Mao Buyi",), (("cpop", 1.0), ("folk_acoustic", 0.52), ("ost_score", 0.28))),
    ("孙燕姿", ("Stefanie Sun",), (("cpop", 1.0), ("indie", 0.20))),
    ("梁静茹", ("Fish Leong",), (("cpop", 1.0),)),
    ("张惠妹", ("A-Mei", "阿妹"), (("cpop", 1.0), ("rock_metal", 0.22))),
    ("王力宏", ("Leehom Wang",), (("cpop", 1.0), ("rnb_soul", 0.36))),
    ("蔡依林", ("Jolin Tsai",), (("cpop", 1.0), ("edm_synthwave", 0.28))),
    ("薛之谦", ("Joker Xue",), (("cpop", 1.0),)),
    ("李荣浩", ("Ronghao Li",), (("cpop", 1.0), ("rnb_soul", 0.32))),
    ("田馥甄", ("Hebe Tien",), (("cpop", 1.0), ("indie", 0.32))),
    ("林宥嘉", ("Yoga Lin",), (("cpop", 1.0), ("indie", 0.34))),
    ("许嵩", ("Vae",), (("cpop", 1.0), ("gufeng_opera", 0.38))),
    ("汪苏泷", ("Silence Wang",), (("cpop", 1.0), ("ost_score", 0.26))),
    ("邓丽君", ("Teresa Teng",), (("cpop", 1.0), ("audiophile_vocal", 0.65))),
    ("张靓颖", ("Jane Zhang",), (("cpop", 1.0), ("ost_score", 0.42))),
    ("郁可唯", ("Yisa Yu",), (("cpop", 1.0), ("ost_score", 0.44))),
    ("华晨宇", ("Hua Chenyu",), (("cpop", 1.0), ("rock_metal", 0.42))),
    ("莫文蔚", ("Karen Mok",), (("cpop", 1.0), ("cantopop", 0.42), ("audiophile_vocal", 0.38))),
    ("李宗盛", ("Jonathan Lee",), (("cpop", 1.0), ("folk_acoustic", 0.48), ("audiophile_vocal", 0.35))),
    ("齐秦", ("Chyi Chin",), (("cpop", 1.0), ("rock_metal", 0.28))),
    ("那英", ("Na Ying",), (("cpop", 1.0),)),
    ("张杰", ("Jason Zhang",), (("cpop", 1.0), ("ost_score", 0.32))),
    ("周兴哲", ("Eric Chou",), (("cpop", 1.0),)),
    ("张碧晨", ("Diamond Zhang",), (("cpop", 1.0), ("ost_score", 0.50))),
    ("胡彦斌", ("Tiger Hu",), (("cpop", 1.0), ("rnb_soul", 0.38))),
    ("吴青峰", ("苏打绿", "Sodagreen", "Wu Qing-feng"), (("cpop", 0.85), ("indie", 0.78))),
    ("张韶涵", ("Angela Chang",), (("cpop", 1.0),)),
    # --- Cantopop (粤语港乐) ---
    ("陈奕迅", ("Eason Chan",), (("cantopop", 1.0), ("cpop", 0.76))),
    ("张学友", ("Jacky Cheung",), (("cantopop", 1.0), ("cpop", 0.64), ("audiophile_vocal", 0.35))),
    ("王菲", ("Faye Wong",), (("cantopop", 1.0), ("cpop", 0.78), ("audiophile_vocal", 0.52), ("indie", 0.30))),
    ("林忆莲", ("Sandy Lam",), (("cantopop", 1.0), ("cpop", 0.62), ("rnb_soul", 0.38))),
    ("张国荣", ("Leslie Cheung",), (("cantopop", 1.0), ("cpop", 0.42))),
    ("Beyond", ("黄家驹",), (("cantopop", 1.0), ("rock_metal", 0.68))),
    ("陈百强", ("Danny Chan",), (("cantopop", 1.0), ("audiophile_vocal", 0.48))),
    ("谭咏麟", ("Alan Tam",), (("cantopop", 1.0),)),
    ("梅艳芳", ("Anita Mui",), (("cantopop", 1.0),)),
    ("陈慧娴", ("Priscilla Chan",), (("cantopop", 1.0), ("audiophile_vocal", 0.42))),
    ("容祖儿", ("Joey Yung",), (("cantopop", 1.0),)),
    ("杨千嬅", ("Miriam Yeung",), (("cantopop", 1.0),)),
    ("李克勤", ("Hacken Lee",), (("cantopop", 1.0), ("audiophile_vocal", 0.45))),
    ("林子祥", ("George Lam",), (("cantopop", 1.0), ("audiophile_vocal", 0.40))),
    ("许冠杰", ("Sam Hui",), (("cantopop", 1.0),)),
    ("古巨基", ("Leo Ku",), (("cantopop", 1.0), ("cpop", 0.45))),
    ("郑中基", ("Ronald Cheng",), (("cantopop", 1.0),)),
    ("张敬轩", ("Hins Cheung",), (("cantopop", 1.0), ("rnb_soul", 0.30))),
    ("谢霆锋", ("Nicholas Tse",), (("cantopop", 0.90), ("rock_metal", 0.55))),
    ("卢冠廷", ("Lowell Lo",), (("cantopop", 1.0), ("audiophile_vocal", 0.55))),
    ("关淑怡", ("Shirley Kwan",), (("cantopop", 1.0), ("audiophile_vocal", 0.42))),
    # --- Western Pop (欧美流行) ---
    ("Taylor Swift", ("泰勒·斯威夫特", "泰勒斯威夫特"), (("western_pop", 1.0), ("folk_acoustic", 0.25))),
    ("Adele", ("阿黛尔",), (("western_pop", 1.0), ("rnb_soul", 0.45), ("audiophile_vocal", 0.40))),
    ("Billie Eilish", ("比莉·艾利什",), (("western_pop", 1.0), ("indie", 0.45))),
    ("Ed Sheeran", ("黄老板",), (("western_pop", 1.0), ("folk_acoustic", 0.40))),
    ("Dua Lipa", (), (("western_pop", 1.0), ("city_pop_funk", 0.38), ("edm_synthwave", 0.30))),
    ("Lana Del Rey", ("拉娜·德雷",), (("western_pop", 0.88), ("indie", 0.65))),
    ("Lady Gaga", (), (("western_pop", 1.0), ("edm_synthwave", 0.28))),
    ("Bruno Mars", ("火星哥",), (("western_pop", 0.92), ("city_pop_funk", 0.55), ("rnb_soul", 0.48))),
    ("Coldplay", ("酷玩乐队",), (("western_pop", 0.92), ("rock_metal", 0.56), ("indie", 0.36))),
    ("Justin Bieber", (), (("western_pop", 1.0), ("rnb_soul", 0.32))),
    ("Ariana Grande", (), (("western_pop", 1.0), ("rnb_soul", 0.44))),
    ("Katy Perry", (), (("western_pop", 1.0),)),
    ("Sam Smith", (), (("western_pop", 1.0), ("rnb_soul", 0.42))),
    ("Sia", (), (("western_pop", 1.0),)),
    ("Celine Dion", ("席琳·迪翁",), (("western_pop", 1.0), ("ost_score", 0.45), ("audiophile_vocal", 0.42))),
    ("Michael Jackson", ("迈克尔·杰克逊",), (("western_pop", 1.0), ("city_pop_funk", 0.50), ("rnb_soul", 0.42))),
    ("Madonna", (), (("western_pop", 1.0),)),
    ("Rihanna", ("蕾哈娜",), (("western_pop", 1.0), ("rnb_soul", 0.45))),
    ("Harry Styles", (), (("western_pop", 1.0), ("rock_metal", 0.28))),
    ("Olivia Rodrigo", (), (("western_pop", 1.0), ("rock_metal", 0.36))),
    ("Charlie Puth", ("断眉",), (("western_pop", 1.0),)),
    ("Maroon 5", ("魔力红",), (("western_pop", 1.0), ("rock_metal", 0.32))),
    ("Imagine Dragons", ("梦龙",), (("western_pop", 0.86), ("rock_metal", 0.66))),
    # --- J-Pop (J-Pop 日音) ---
    ("YOASOBI", (), (("jpop", 1.0), ("acg_anime", 0.68))),
    ("米津玄师", ("Kenshi Yonezu", "米津玄師"), (("jpop", 1.0), ("acg_anime", 0.54), ("indie", 0.32))),
    ("宇多田光", ("Hikaru Utada", "宇多田ヒカル"), (("jpop", 1.0), ("rnb_soul", 0.44))),
    ("Official髭男dism", ("Official Hige Dandism", "髭男"), (("jpop", 1.0), ("city_pop_funk", 0.34))),
    ("Aimyon", ("あいみょん", "爱缪"), (("jpop", 1.0), ("folk_acoustic", 0.40))),
    ("椎名林檎", ("Sheena Ringo",), (("jpop", 1.0), ("jazz_blues", 0.36), ("rock_metal", 0.34))),
    ("玉置浩二", ("Koji Tamaki",), (("jpop", 1.0), ("audiophile_vocal", 0.56))),
    ("中岛美雪", ("Miyuki Nakajima",), (("jpop", 1.0), ("folk_acoustic", 0.45))),
    ("滨崎步", ("Ayumi Hamasaki",), (("jpop", 1.0),)),
    ("仓木麻衣", ("Mai Kuraki",), (("jpop", 1.0), ("acg_anime", 0.42))),
    ("藤井风", ("Fujii Kaze",), (("jpop", 1.0), ("rnb_soul", 0.46), ("city_pop_funk", 0.38))),
    ("King Gnu", (), (("jpop", 0.92), ("rock_metal", 0.54), ("indie", 0.44))),
    ("Vaundy", (), (("jpop", 1.0), ("indie", 0.42))),
    ("东京事变", ("Tokyo Jihen",), (("jpop", 0.95), ("rock_metal", 0.48), ("jazz_blues", 0.34))),
    ("生物股长", ("Ikimonogakari",), (("jpop", 1.0), ("acg_anime", 0.38))),
    ("菅田将晖", ("Masaki Suda",), (("jpop", 1.0),)),
    # --- K-Pop (K-Pop 韩流) ---
    ("BTS", ("防弹少年团",), (("kpop", 1.0), ("hiphop", 0.30))),
    ("BLACKPINK", (), (("kpop", 1.0), ("edm_synthwave", 0.32))),
    ("IU", ("李知恩",), (("kpop", 1.0), ("folk_acoustic", 0.32))),
    ("NewJeans", (), (("kpop", 1.0), ("rnb_soul", 0.44))),
    ("TWICE", (), (("kpop", 1.0),)),
    ("EXO", (), (("kpop", 1.0), ("rnb_soul", 0.28))),
    ("BIGBANG", (), (("kpop", 1.0), ("hiphop", 0.36))),
    ("aespa", (), (("kpop", 1.0), ("edm_synthwave", 0.40))),
    ("SEVENTEEN", (), (("kpop", 1.0),)),
    ("Stray Kids", (), (("kpop", 1.0), ("hiphop", 0.38))),
    ("LE SSERAFIM", (), (("kpop", 1.0),)),
    ("IVE", (), (("kpop", 1.0),)),
    ("Red Velvet", (), (("kpop", 1.0), ("rnb_soul", 0.36))),
    ("Taeyeon", ("泰妍",), (("kpop", 1.0),)),
    ("(G)I-DLE", (), (("kpop", 1.0),)),
    ("G-Dragon", ("权志龙",), (("kpop", 0.92), ("hiphop", 0.56))),
    # --- Indie (独立音乐) ---
    ("LAWA", (), (("indie", 1.0), ("cpop", 0.72), ("edm_synthwave", 0.56))),
    ("万能青年旅店", ("Omnipotent Youth Society",), (("indie", 1.0), ("rock_metal", 0.68))),
    ("草东没有派对", ("No Party For Cao Dong",), (("indie", 1.0), ("rock_metal", 0.64))),
    ("Radiohead", ("电台司令",), (("indie", 1.0), ("rock_metal", 0.62), ("edm_synthwave", 0.28))),
    ("落日飞车", ("Sunset Rollercoaster",), (("indie", 1.0), ("city_pop_funk", 0.56), ("rnb_soul", 0.32))),
    ("告五人", ("Accusefive",), (("indie", 0.94), ("cpop", 0.68))),
    ("橘子海", ("Orange Ocean",), (("indie", 1.0), ("rock_metal", 0.34))),
    ("郭顶", ("Guo Ding",), (("indie", 0.95), ("cpop", 0.65), ("rnb_soul", 0.36))),
    ("新裤子", ("New Pants",), (("indie", 0.95), ("rock_metal", 0.58), ("edm_synthwave", 0.30))),
    ("重塑雕像的权利", ("Re-TROS",), (("indie", 1.0), ("rock_metal", 0.52), ("edm_synthwave", 0.38))),
    ("刺猬", ("Hedgehog",), (("indie", 1.0), ("rock_metal", 0.58))),
    ("Tame Impala", (), (("indie", 1.0), ("edm_synthwave", 0.46), ("rock_metal", 0.38))),
    ("Cigarettes After Sex", (), (("indie", 1.0), ("new_age_ambient", 0.36))),
    ("Phoebe Bridgers", (), (("indie", 1.0), ("folk_acoustic", 0.56))),
    ("Arctic Monkeys", (), (("indie", 0.96), ("rock_metal", 0.66))),
    ("Bon Iver", (), (("indie", 1.0), ("folk_acoustic", 0.58))),
    ("Beach House", (), (("indie", 1.0), ("new_age_ambient", 0.34))),
    ("Sufjan Stevens", (), (("indie", 1.0), ("folk_acoustic", 0.54))),
    ("窦靖童", ("Leah Dou",), (("indie", 1.0), ("cpop", 0.45))),
    ("康姆士", ("COM'Z",), (("indie", 1.0), ("rock_metal", 0.42))),
    ("声音碎片", (), (("indie", 1.0), ("rock_metal", 0.50))),
    ("棱镜", ("棱镜乐队", "The Prism"), (("indie", 1.0), ("cpop", 0.42))),
    # --- Classical (古典交响) ---
    ("Karajan", ("Herbert von Karajan", "卡拉扬", "赫伯特·冯·卡拉扬"), (("classical", 1.0), ("chamber_solo", 0.22))),
    ("Berlin Philharmonic", ("Berliner Philharmoniker", "柏林爱乐乐团", "柏林爱乐"), (("classical", 1.0),)),
    ("Vienna Philharmonic", ("Wiener Philharmoniker", "维也纳爱乐乐团", "维也纳爱乐"), (("classical", 1.0),)),
    ("Claudio Abbado", ("阿巴多",), (("classical", 1.0),)),
    ("Leonard Bernstein", ("伯恩斯坦",), (("classical", 1.0),)),
    ("Carlos Kleiber", ("克莱伯",), (("classical", 1.0),)),
    ("Seiji Ozawa", ("小泽征尔",), (("classical", 1.0),)),
    ("Gustavo Dudamel", ("杜达梅尔",), (("classical", 1.0),)),
    ("London Symphony Orchestra", ("伦敦交响乐团",), (("classical", 1.0), ("ost_score", 0.32))),
    ("Beethoven", ("Ludwig van Beethoven", "贝多芬"), (("classical", 1.0), ("chamber_solo", 0.40))),
    ("Mozart", ("Wolfgang Amadeus Mozart", "莫扎特"), (("classical", 1.0), ("chamber_solo", 0.42))),
    ("Tchaikovsky", ("Pyotr Ilyich Tchaikovsky", "柴可夫斯基"), (("classical", 1.0),)),
    ("Mahler", ("Gustav Mahler", "马勒"), (("classical", 1.0),)),
    ("Bach", ("Johann Sebastian Bach", "巴赫"), (("classical", 0.88), ("chamber_solo", 0.82))),
    ("Vivaldi", ("Antonio Vivaldi", "维瓦尔第"), (("classical", 1.0), ("chamber_solo", 0.42))),
    ("Debussy", ("Claude Debussy", "德彪西"), (("classical", 0.90), ("chamber_solo", 0.65), ("new_age_ambient", 0.26))),
    ("Rachmaninoff", ("Sergei Rachmaninoff", "拉赫玛尼诺夫"), (("classical", 1.0), ("chamber_solo", 0.54))),
    ("Brahms", ("Johannes Brahms", "勃拉姆斯"), (("classical", 1.0), ("chamber_solo", 0.44))),
    ("Chopin", ("Frédéric Chopin", "Frederic Chopin", "肖邦"), (("chamber_solo", 0.94), ("classical", 0.82))),
    # --- Jazz & Blues (爵士蓝调) ---
    ("Miles Davis", ("迈尔斯·戴维斯",), (("jazz_blues", 1.0), ("live_soundboard", 0.24))),
    ("Bill Evans", ("比尔·埃文斯",), (("jazz_blues", 1.0), ("chamber_solo", 0.32))),
    ("John Coltrane", ("约翰·柯川",), (("jazz_blues", 1.0),)),
    ("Chet Baker", ("切特·贝克",), (("jazz_blues", 1.0), ("audiophile_vocal", 0.36))),
    ("Norah Jones", ("诺拉·琼斯",), (("jazz_blues", 1.0), ("audiophile_vocal", 0.62), ("folk_acoustic", 0.34))),
    ("Diana Krall", ("戴安娜·克瑞儿",), (("jazz_blues", 1.0), ("audiophile_vocal", 0.68))),
    ("Dave Brubeck", (), (("jazz_blues", 1.0),)),
    ("Stan Getz", (), (("jazz_blues", 1.0),)),
    ("Ella Fitzgerald", (), (("jazz_blues", 1.0), ("audiophile_vocal", 0.42))),
    ("Louis Armstrong", (), (("jazz_blues", 1.0),)),
    ("B.B. King", (), (("jazz_blues", 1.0), ("rock_metal", 0.24))),
    ("Stevie Ray Vaughan", (), (("jazz_blues", 1.0), ("rock_metal", 0.45))),
    ("Keith Jarrett", (), (("jazz_blues", 1.0), ("chamber_solo", 0.42), ("live_soundboard", 0.32))),
    ("Herbie Hancock", (), (("jazz_blues", 1.0), ("city_pop_funk", 0.36))),
    ("Nina Simone", (), (("jazz_blues", 1.0), ("rnb_soul", 0.48))),
    ("Oscar Peterson", (), (("jazz_blues", 1.0),)),
    ("Robert Glasper", (), (("jazz_blues", 1.0), ("rnb_soul", 0.44))),
    ("Hiromi", ("上原广美",), (("jazz_blues", 1.0),)),
    ("小野丽莎", ("Lisa Ono",), (("jazz_blues", 1.0), ("audiophile_vocal", 0.48))),
    # --- Audiophile Vocal (发烧人声) ---
    ("蔡琴", ("Tsai Chin",), (("audiophile_vocal", 1.0), ("cpop", 0.44))),
    ("赵鹏", ("Zhao Peng",), (("audiophile_vocal", 1.0), ("folk_acoustic", 0.30))),
    ("陈洁丽", ("Lily Chen",), (("audiophile_vocal", 1.0), ("cantopop", 0.45))),
    ("童丽", ("Tong Li",), (("audiophile_vocal", 1.0), ("guofeng_folk", 0.34))),
    ("陈洁仪", ("Kit Chan",), (("audiophile_vocal", 0.92), ("cpop", 0.68))),
    ("区瑞强", ("Albert Au",), (("audiophile_vocal", 0.96), ("cantopop", 0.56), ("folk_acoustic", 0.42))),
    ("王晰", ("Elvis Wang",), (("audiophile_vocal", 1.0), ("cpop", 0.40))),
    ("姚璎格", (), (("audiophile_vocal", 1.0),)),
    ("雷婷", (), (("audiophile_vocal", 1.0), ("cpop", 0.38))),
    ("孙露", (), (("audiophile_vocal", 1.0), ("cpop", 0.38))),
    ("Eva Cassidy", (), (("audiophile_vocal", 1.0), ("folk_acoustic", 0.54), ("jazz_blues", 0.36))),
    ("Patricia Barber", (), (("audiophile_vocal", 0.96), ("jazz_blues", 0.68))),
    ("Stacey Kent", (), (("audiophile_vocal", 0.92), ("jazz_blues", 0.66))),
    ("Susan Wong", ("黄翠珊",), (("audiophile_vocal", 1.0), ("jazz_blues", 0.44))),
    ("Rebecca Pidgeon", (), (("audiophile_vocal", 1.0), ("folk_acoustic", 0.42))),
    ("降央卓玛", (), (("audiophile_vocal", 0.94), ("folk_acoustic", 0.48))),
    # --- New Age & Ambient (纯音新世纪) ---
    ("坂本龙一", ("Ryuichi Sakamoto", "坂本龍一"), (("new_age_ambient", 1.0), ("ost_score", 0.84), ("chamber_solo", 0.58))),
    ("Brian Eno", ("布莱恩·伊诺",), (("new_age_ambient", 1.0), ("edm_synthwave", 0.34))),
    ("Enya", ("恩雅",), (("new_age_ambient", 1.0),)),
    ("Yanni", ("雅尼",), (("new_age_ambient", 1.0), ("classical", 0.36))),
    ("Secret Garden", ("神秘园",), (("new_age_ambient", 1.0), ("chamber_solo", 0.46))),
    ("Bandari", ("班得瑞",), (("new_age_ambient", 1.0),)),
    ("Kitaro", ("喜多郎",), (("new_age_ambient", 1.0), ("guofeng_folk", 0.28))),
    ("Max Richter", (), (("new_age_ambient", 0.96), ("classical", 0.60), ("ost_score", 0.46))),
    ("Nils Frahm", (), (("new_age_ambient", 1.0), ("chamber_solo", 0.54), ("edm_synthwave", 0.28))),
    ("Ólafur Arnalds", ("Olafur Arnalds",), (("new_age_ambient", 1.0), ("chamber_solo", 0.54))),
    ("Ludovico Einaudi", (), (("new_age_ambient", 1.0), ("chamber_solo", 0.62))),
    ("George Winston", (), (("new_age_ambient", 1.0), ("chamber_solo", 0.50))),
    ("Kevin Kern", (), (("new_age_ambient", 1.0),)),
    ("林海", ("Lin Hai",), (("new_age_ambient", 0.94), ("guofeng_folk", 0.56))),
    ("宗次郎", ("Sojiro",), (("new_age_ambient", 1.0),)),
    # --- Chamber & Solo (室内乐独奏) ---
    ("Yo-Yo Ma", ("马友友",), (("chamber_solo", 1.0), ("classical", 0.64))),
    ("Martha Argerich", ("阿格里奇",), (("chamber_solo", 1.0), ("classical", 0.64))),
    ("Yuja Wang", ("王羽佳",), (("chamber_solo", 1.0), ("classical", 0.62))),
    ("Lang Lang", ("郎朗",), (("chamber_solo", 1.0), ("classical", 0.60))),
    ("Hilary Hahn", ("希拉里·哈恩",), (("chamber_solo", 1.0), ("classical", 0.62))),
    ("Itzhak Perlman", ("帕尔曼",), (("chamber_solo", 1.0), ("classical", 0.64))),
    ("Jascha Heifetz", ("海菲兹",), (("chamber_solo", 1.0), ("classical", 0.62))),
    ("Glenn Gould", ("古尔德",), (("chamber_solo", 1.0), ("classical", 0.56))),
    ("Vladimir Horowitz", ("霍洛维茨",), (("chamber_solo", 1.0), ("classical", 0.58))),
    ("Jacqueline du Pré", ("Jacqueline du Pre", "杜普蕾"), (("chamber_solo", 1.0), ("classical", 0.66))),
    ("Anne-Sophie Mutter", ("穆特",), (("chamber_solo", 1.0), ("classical", 0.64))),
    ("Maurizio Pollini", ("波利尼",), (("chamber_solo", 1.0), ("classical", 0.60))),
    ("Mstislav Rostropovich", ("罗斯特罗波维奇",), (("chamber_solo", 1.0), ("classical", 0.64))),
    ("Emerson String Quartet", (), (("chamber_solo", 1.0), ("classical", 0.52))),
    # --- Live Soundboard (现场无损) ---
    ("Grateful Dead", (), (("live_soundboard", 1.0), ("rock_metal", 0.56), ("folk_acoustic", 0.34))),
    ("Phish", (), (("live_soundboard", 1.0), ("rock_metal", 0.52), ("city_pop_funk", 0.32))),
    ("Nils Lofgren", (), (("live_soundboard", 0.96), ("audiophile_vocal", 0.62), ("folk_acoustic", 0.52))),
    ("Dave Matthews Band", (), (("live_soundboard", 0.96), ("rock_metal", 0.54))),
    ("Billy Strings", (), (("live_soundboard", 0.94), ("folk_acoustic", 0.66))),
    ("Goose", (), (("live_soundboard", 0.96), ("rock_metal", 0.48), ("city_pop_funk", 0.34))),
    ("Snarky Puppy", (), (("live_soundboard", 0.88), ("jazz_blues", 0.78), ("city_pop_funk", 0.44))),
    ("Eric Clapton", ("埃里克·克莱普顿",), (("rock_metal", 0.86), ("jazz_blues", 0.68), ("live_soundboard", 0.52))),
    # --- Rock & Metal (摇滚金属) ---
    ("Pink Floyd", ("平克·弗洛伊德",), (("rock_metal", 1.0), ("indie", 0.32), ("live_soundboard", 0.28))),
    ("许巍", ("Xu Wei",), (("rock_metal", 1.0), ("folk_acoustic", 0.52), ("cpop", 0.42))),
    ("Queen", ("皇后乐队",), (("rock_metal", 1.0), ("western_pop", 0.34))),
    ("Led Zeppelin", ("齐柏林飞艇",), (("rock_metal", 1.0), ("jazz_blues", 0.28))),
    ("The Beatles", ("披头士",), (("rock_metal", 0.96), ("western_pop", 0.58))),
    ("Nirvana", ("涅槃",), (("rock_metal", 1.0), ("indie", 0.36))),
    ("Metallica", (), (("rock_metal", 1.0),)),
    ("Linkin Park", ("林肯公园",), (("rock_metal", 1.0), ("hiphop", 0.28))),
    ("Eagles", ("老鹰乐队",), (("rock_metal", 1.0), ("folk_acoustic", 0.44), ("live_soundboard", 0.38))),
    ("AC/DC", (), (("rock_metal", 1.0),)),
    ("Guns N' Roses", ("枪炮与玫瑰",), (("rock_metal", 1.0),)),
    ("Muse", (), (("rock_metal", 1.0), ("indie", 0.34))),
    ("Oasis", ("绿洲乐队",), (("rock_metal", 1.0), ("indie", 0.42))),
    ("崔健", ("Cui Jian",), (("rock_metal", 1.0),)),
    ("窦唯", ("Dou Wei",), (("rock_metal", 0.88), ("indie", 0.64), ("new_age_ambient", 0.46))),
    ("朴树", ("Pu Shu",), (("rock_metal", 0.84), ("folk_acoustic", 0.72), ("cpop", 0.46))),
    ("汪峰", (), (("rock_metal", 1.0), ("cpop", 0.40))),
    ("郑钧", (), (("rock_metal", 1.0),)),
    ("痛仰", ("痛仰乐队", "Miserable Faith"), (("rock_metal", 1.0), ("indie", 0.44))),
    ("伍佰", ("Wu Bai", "伍佰 & China Blue"), (("rock_metal", 1.0), ("cpop", 0.48), ("live_soundboard", 0.36))),
    ("五月天", ("Mayday",), (("rock_metal", 0.88), ("cpop", 0.78))),
    ("ONE OK ROCK", (), (("rock_metal", 1.0), ("jpop", 0.46))),
    ("X JAPAN", (), (("rock_metal", 1.0), ("jpop", 0.34))),
    ("Rammstein", (), (("rock_metal", 1.0),)),
    # --- Folk & Acoustic (民谣原声) ---
    ("赵雷", ("Zhao Lei",), (("folk_acoustic", 1.0), ("cpop", 0.42))),
    ("宋冬野", (), (("folk_acoustic", 1.0), ("indie", 0.42))),
    ("陈粒", (), (("folk_acoustic", 0.96), ("indie", 0.64))),
    ("房东的猫", (), (("folk_acoustic", 1.0), ("cpop", 0.44))),
    ("老狼", (), (("folk_acoustic", 1.0), ("cpop", 0.40))),
    ("好妹妹", ("好妹妹乐队",), (("folk_acoustic", 1.0),)),
    ("马頔", (), (("folk_acoustic", 1.0), ("indie", 0.36))),
    ("陈绮贞", ("Cheer Chen",), (("folk_acoustic", 0.94), ("indie", 0.64))),
    ("张悬", ("安溥", "Deserts Chang"), (("folk_acoustic", 0.94), ("indie", 0.68))),
    ("Bob Dylan", ("鲍勃·迪伦",), (("folk_acoustic", 1.0), ("rock_metal", 0.46))),
    ("Simon & Garfunkel", ("西蒙与加芬克尔",), (("folk_acoustic", 1.0), ("audiophile_vocal", 0.36))),
    ("Leonard Cohen", ("莱昂纳德·科恩",), (("folk_acoustic", 1.0), ("audiophile_vocal", 0.44))),
    ("Nick Drake", (), (("folk_acoustic", 1.0), ("indie", 0.42))),
    ("Damien Rice", (), (("folk_acoustic", 1.0), ("indie", 0.38))),
    ("Iron & Wine", (), (("folk_acoustic", 1.0), ("indie", 0.44))),
    # --- R&B & Soul (R&B 灵魂乐) ---
    ("陶喆", ("David Tao",), (("rnb_soul", 1.0), ("cpop", 0.68))),
    ("方大同", ("Khalil Fong",), (("rnb_soul", 1.0), ("cpop", 0.56), ("city_pop_funk", 0.36))),
    ("袁娅维", ("Tia Ray", "TIA袁娅维"), (("rnb_soul", 1.0), ("cpop", 0.52), ("jazz_blues", 0.34))),
    ("顺子", ("Shunza",), (("rnb_soul", 1.0), ("cpop", 0.48))),
    ("李玟", ("CoCo Lee",), (("rnb_soul", 0.92), ("cpop", 0.66))),
    ("Frank Ocean", (), (("rnb_soul", 1.0), ("indie", 0.40))),
    ("The Weeknd", ("盆栽哥",), (("rnb_soul", 0.96), ("western_pop", 0.62), ("edm_synthwave", 0.42))),
    ("Alicia Keys", (), (("rnb_soul", 1.0), ("western_pop", 0.42))),
    ("John Legend", (), (("rnb_soul", 1.0), ("western_pop", 0.40))),
    ("SZA", (), (("rnb_soul", 1.0), ("western_pop", 0.36))),
    ("Daniel Caesar", (), (("rnb_soul", 1.0), ("indie", 0.32))),
    ("Marvin Gaye", (), (("rnb_soul", 1.0), ("city_pop_funk", 0.38))),
    ("Stevie Wonder", (), (("rnb_soul", 1.0), ("city_pop_funk", 0.52), ("jazz_blues", 0.30))),
    ("Aretha Franklin", (), (("rnb_soul", 1.0), ("jazz_blues", 0.30))),
    ("Amy Winehouse", (), (("rnb_soul", 1.0), ("jazz_blues", 0.52))),
    ("D'Angelo", (), (("rnb_soul", 1.0), ("city_pop_funk", 0.38))),
    # --- Hip-Hop (说唱嘻哈) ---
    ("Kendrick Lamar", ("肯德里克·拉马尔",), (("hiphop", 1.0), ("jazz_blues", 0.24))),
    ("Eminem", ("阿姆",), (("hiphop", 1.0),)),
    ("Drake", (), (("hiphop", 1.0), ("rnb_soul", 0.40))),
    ("Kanye West", ("Kanye", "侃爷"), (("hiphop", 1.0), ("edm_synthwave", 0.24))),
    ("Jay-Z", (), (("hiphop", 1.0),)),
    ("Nas", (), (("hiphop", 1.0),)),
    ("2Pac", ("Tupac",), (("hiphop", 1.0),)),
    ("The Notorious B.I.G.", ("Biggie",), (("hiphop", 1.0),)),
    ("Travis Scott", (), (("hiphop", 1.0), ("edm_synthwave", 0.26))),
    ("J. Cole", (), (("hiphop", 1.0),)),
    ("Tyler, the Creator", (), (("hiphop", 1.0), ("rnb_soul", 0.36))),
    ("Snoop Dogg", (), (("hiphop", 1.0), ("city_pop_funk", 0.26))),
    ("Dr. Dre", (), (("hiphop", 1.0),)),
    ("马思唯", ("Masiwei",), (("hiphop", 1.0),)),
    ("Higher Brothers", ("海尔兄弟",), (("hiphop", 1.0),)),
    ("GAI", ("GAI周延", "周延"), (("hiphop", 1.0), ("guofeng_folk", 0.26))),
    ("蛋堡", ("Soft Lipa",), (("hiphop", 1.0), ("jazz_blues", 0.48))),
    ("MC HotDog", ("热狗",), (("hiphop", 1.0),)),
    ("法老", ("Pharaoh",), (("hiphop", 1.0),)),
    ("艾热", ("艾热AIR", "艾热 AIR"), (("hiphop", 1.0), ("rnb_soul", 0.32))),
    # --- EDM & Synthwave (电子合成器) ---
    ("Daft Punk", ("蠢朋克",), (("edm_synthwave", 1.0), ("city_pop_funk", 0.54))),
    ("Avicii", ("艾维奇",), (("edm_synthwave", 1.0), ("western_pop", 0.32))),
    ("Alan Walker", ("艾伦·沃克",), (("edm_synthwave", 1.0), ("western_pop", 0.30))),
    ("Calvin Harris", (), (("edm_synthwave", 1.0), ("western_pop", 0.38))),
    ("Deadmau5", (), (("edm_synthwave", 1.0),)),
    ("Skrillex", (), (("edm_synthwave", 1.0),)),
    ("Martin Garrix", (), (("edm_synthwave", 1.0),)),
    ("Zedd", (), (("edm_synthwave", 1.0), ("western_pop", 0.32))),
    ("Porter Robinson", (), (("edm_synthwave", 1.0), ("indie", 0.34))),
    ("Madeon", (), (("edm_synthwave", 1.0), ("city_pop_funk", 0.30))),
    ("Flume", (), (("edm_synthwave", 1.0),)),
    ("Kavinsky", (), (("edm_synthwave", 1.0),)),
    ("The Midnight", (), (("edm_synthwave", 1.0), ("city_pop_funk", 0.34))),
    ("Carpenter Brut", (), (("edm_synthwave", 1.0), ("rock_metal", 0.34))),
    ("Perturbator", (), (("edm_synthwave", 1.0),)),
    ("Timecop1983", (), (("edm_synthwave", 1.0), ("new_age_ambient", 0.28))),
    ("Aphex Twin", (), (("edm_synthwave", 1.0), ("new_age_ambient", 0.42))),
    ("Boards of Canada", (), (("edm_synthwave", 0.94), ("new_age_ambient", 0.58))),
    ("Fred again..", ("Fred again",), (("edm_synthwave", 1.0),)),
    ("Disclosure", (), (("edm_synthwave", 1.0), ("city_pop_funk", 0.32))),
    ("Kygo", (), (("edm_synthwave", 1.0),)),
    ("Tiësto", ("Tiesto",), (("edm_synthwave", 1.0),)),
    # --- City Pop & Funk (City Pop 放克) ---
    ("山下达郎", ("Tatsuro Yamashita", "山下達郎"), (("city_pop_funk", 1.0), ("jpop", 0.48))),
    ("竹内玛莉亚", ("Mariya Takeuchi", "竹内まりや"), (("city_pop_funk", 1.0), ("jpop", 0.48))),
    ("松原美纪", ("Miki Matsubara", "松原みき"), (("city_pop_funk", 1.0), ("jpop", 0.44))),
    ("杏里", ("Anri",), (("city_pop_funk", 1.0), ("jpop", 0.42))),
    ("大贯妙子", ("Taeko Ohnuki", "大貫妙子"), (("city_pop_funk", 1.0), ("jpop", 0.42))),
    ("角松敏生", ("Toshiki Kadomatsu",), (("city_pop_funk", 1.0), ("jpop", 0.40))),
    ("菊池桃子", ("Momoko Kikuchi",), (("city_pop_funk", 1.0), ("jpop", 0.40))),
    ("Earth, Wind & Fire", (), (("city_pop_funk", 1.0), ("rnb_soul", 0.48))),
    ("Jamiroquai", (), (("city_pop_funk", 1.0), ("jazz_blues", 0.34))),
    ("Chic", ("Nile Rodgers",), (("city_pop_funk", 1.0),)),
    ("Vulfpeck", (), (("city_pop_funk", 1.0), ("jazz_blues", 0.34))),
    ("Cory Wong", (), (("city_pop_funk", 1.0), ("jazz_blues", 0.32))),
    ("Prince", (), (("city_pop_funk", 0.94), ("rnb_soul", 0.62), ("rock_metal", 0.38))),
    ("Parcels", (), (("city_pop_funk", 1.0), ("indie", 0.44))),
    ("9m88", (), (("city_pop_funk", 0.90), ("jazz_blues", 0.54), ("rnb_soul", 0.46))),
    # --- Guofeng Folk (国风民乐) ---
    ("方锦龙", (), (("guofeng_folk", 1.0), ("chamber_solo", 0.38))),
    ("女子十二乐坊", ("12 Girls Band",), (("guofeng_folk", 1.0), ("new_age_ambient", 0.36))),
    ("谭盾", ("Tan Dun",), (("guofeng_folk", 0.94), ("classical", 0.62), ("ost_score", 0.56))),
    ("贾鹏芳", (), (("guofeng_folk", 1.0), ("new_age_ambient", 0.48))),
    ("宋飞", (), (("guofeng_folk", 1.0), ("chamber_solo", 0.44))),
    ("吴蛮", ("Wu Man",), (("guofeng_folk", 1.0), ("chamber_solo", 0.48))),
    ("赵聪", (), (("guofeng_folk", 1.0), ("chamber_solo", 0.44))),
    ("巫娜", (), (("guofeng_folk", 1.0), ("new_age_ambient", 0.50))),
    ("龚琳娜", (), (("guofeng_folk", 0.96), ("gufeng_opera", 0.64))),
    ("马常胜", (), (("guofeng_folk", 1.0), ("new_age_ambient", 0.44))),
    ("陈悦", (), (("guofeng_folk", 1.0), ("new_age_ambient", 0.40))),
    ("闵惠芬", (), (("guofeng_folk", 1.0), ("chamber_solo", 0.44))),
    ("中央民族乐团", (), (("guofeng_folk", 1.0), ("classical", 0.42))),
    ("萨顶顶", ("Sa Dingding",), (("guofeng_folk", 0.90), ("new_age_ambient", 0.52), ("cpop", 0.38))),
    # --- Gufeng Opera (古风戏腔) ---
    ("银临", ("Yin Lin",), (("gufeng_opera", 1.0), ("cpop", 0.38))),
    ("河图", ("He Tu",), (("gufeng_opera", 1.0), ("guofeng_folk", 0.36))),
    ("双笙", ("陈元汐",), (("gufeng_opera", 1.0), ("cpop", 0.36))),
    ("李玉刚", (), (("gufeng_opera", 1.0), ("guofeng_folk", 0.48))),
    ("音频怪物", (), (("gufeng_opera", 1.0),)),
    ("排骨教主", (), (("gufeng_opera", 1.0),)),
    ("董贞", (), (("gufeng_opera", 1.0), ("ost_score", 0.36))),
    ("等什么君", ("邓寓君",), (("gufeng_opera", 1.0), ("cpop", 0.42))),
    ("司南", (), (("gufeng_opera", 1.0), ("cpop", 0.36))),
    ("HITA", (), (("gufeng_opera", 1.0),)),
    ("奇然", ("沈谧仁",), (("gufeng_opera", 1.0),)),
    ("萧忆情", ("萧忆情Alex",), (("gufeng_opera", 1.0),)),
    ("慕寒", (), (("gufeng_opera", 1.0),)),
    ("玄觞", (), (("gufeng_opera", 1.0),)),
    # --- OST Score (影视原声) ---
    ("Hans Zimmer", ("汉斯·季默", "汉斯季默"), (("ost_score", 1.0), ("classical", 0.44))),
    ("久石让", ("Joe Hisaishi", "久石譲"), (("ost_score", 1.0), ("classical", 0.52), ("new_age_ambient", 0.48))),
    ("Ennio Morricone", ("莫里康内",), (("ost_score", 1.0), ("classical", 0.48))),
    ("John Williams", ("约翰·威廉姆斯",), (("ost_score", 1.0), ("classical", 0.56))),
    ("Ramin Djawadi", ("拉民·贾瓦迪",), (("ost_score", 1.0), ("classical", 0.42))),
    ("Howard Shore", ("霍华德·肖",), (("ost_score", 1.0), ("classical", 0.48))),
    ("James Horner", ("詹姆斯·霍纳",), (("ost_score", 1.0), ("classical", 0.40))),
    ("Alexandre Desplat", (), (("ost_score", 1.0), ("classical", 0.42))),
    ("Thomas Newman", (), (("ost_score", 1.0), ("new_age_ambient", 0.36))),
    ("Ludwig Göransson", ("Ludwig Goransson",), (("ost_score", 1.0), ("edm_synthwave", 0.32))),
    ("Jóhann Jóhannsson", ("Johann Johannsson",), (("ost_score", 0.96), ("new_age_ambient", 0.60))),
    ("梅林茂", ("Shigeru Umebayashi",), (("ost_score", 1.0), ("guofeng_folk", 0.32))),
    ("川井宪次", ("Kenji Kawai",), (("ost_score", 1.0), ("acg_anime", 0.54))),
    ("胡伟立", (), (("ost_score", 1.0), ("guofeng_folk", 0.48))),
    ("赵季平", (), (("ost_score", 0.96), ("guofeng_folk", 0.56))),
    ("麦振鸿", (), (("ost_score", 1.0), ("gufeng_opera", 0.40))),
    # --- ACG Anime (ACG 动漫) ---
    ("泽野弘之", ("Hiroyuki Sawano", "澤野弘之", "SawanoHiroyuki[nZk]"), (("acg_anime", 1.0), ("ost_score", 0.50), ("game_ost", 0.38))),
    ("LiSA", ("织部里沙",), (("acg_anime", 1.0), ("jpop", 0.58), ("rock_metal", 0.42))),
    ("Aimer", (), (("acg_anime", 1.0), ("jpop", 0.64))),
    ("RADWIMPS", (), (("acg_anime", 0.96), ("jpop", 0.68), ("ost_score", 0.46))),
    ("梶浦由记", ("Yuki Kajiura", "梶浦由記"), (("acg_anime", 1.0), ("ost_score", 0.48))),
    ("Kalafina", (), (("acg_anime", 1.0), ("ost_score", 0.44))),
    ("ReoNa", (), (("acg_anime", 1.0), ("jpop", 0.50))),
    ("Ado", (), (("acg_anime", 0.96), ("jpop", 0.72), ("rock_metal", 0.38))),
    ("Eve", (), (("acg_anime", 0.96), ("jpop", 0.68))),
    ("菅野洋子", ("Yoko Kanno",), (("acg_anime", 1.0), ("jazz_blues", 0.44), ("ost_score", 0.48))),
    ("Linked Horizon", (), (("acg_anime", 1.0), ("rock_metal", 0.44))),
    ("ClariS", (), (("acg_anime", 1.0), ("jpop", 0.48))),
    ("EGOIST", (), (("acg_anime", 1.0), ("jpop", 0.46))),
    ("supercell", (), (("acg_anime", 1.0), ("jpop", 0.46))),
    ("蓝井艾露", ("Eir Aoi",), (("acg_anime", 1.0), ("jpop", 0.48))),
    ("花泽香菜", ("Kana Hanazawa",), (("acg_anime", 1.0), ("jpop", 0.48))),
    ("水树奈奈", ("Nana Mizuki",), (("acg_anime", 1.0), ("jpop", 0.46))),
    ("高桥洋子", ("Yoko Takahashi",), (("acg_anime", 1.0), ("jpop", 0.40))),
    ("和田光司", ("Koji Wada",), (("acg_anime", 1.0), ("rock_metal", 0.40))),
    ("初音未来", ("Hatsune Miku", "初音ミク"), (("acg_anime", 1.0), ("edm_synthwave", 0.42))),
    ("洛天依", (), (("acg_anime", 0.92), ("gufeng_opera", 0.56))),
    # --- Game OST (游戏交响) ---
    ("陈致逸", ("Yu-Peng Chen",), (("game_ost", 1.0), ("classical", 0.54), ("guofeng_folk", 0.42))),
    ("HOYO-MiX", ("HOYOMiX",), (("game_ost", 1.0), ("ost_score", 0.48), ("classical", 0.40))),
    ("植松伸夫", ("Nobuo Uematsu",), (("game_ost", 1.0), ("classical", 0.46))),
    ("近藤浩治", ("Koji Kondo",), (("game_ost", 1.0), ("ost_score", 0.36))),
    ("下村阳子", ("Yoko Shimomura",), (("game_ost", 1.0), ("classical", 0.44))),
    ("冈部启一", ("Keiichi Okabe",), (("game_ost", 1.0), ("ost_score", 0.48))),
    ("祖坚正庆", ("Masayoshi Soken",), (("game_ost", 1.0), ("rock_metal", 0.36))),
    ("崎元仁", ("Hitoshi Sakimoto",), (("game_ost", 1.0), ("classical", 0.46))),
    ("光田康典", ("Yasunori Mitsuda",), (("game_ost", 1.0), ("new_age_ambient", 0.38))),
    ("目黑将司", ("Shoji Meguro",), (("game_ost", 1.0), ("jazz_blues", 0.42), ("city_pop_funk", 0.34))),
    ("Jeremy Soule", (), (("game_ost", 1.0), ("classical", 0.50))),
    ("Gareth Coker", (), (("game_ost", 1.0), ("classical", 0.44))),
    ("Austin Wintory", (), (("game_ost", 1.0), ("chamber_solo", 0.44))),
    ("Darren Korb", (), (("game_ost", 1.0), ("rock_metal", 0.36))),
    ("Christopher Larkin", (), (("game_ost", 1.0), ("chamber_solo", 0.44))),
    ("Lena Raine", (), (("game_ost", 1.0), ("edm_synthwave", 0.38))),
    ("Toby Fox", (), (("game_ost", 1.0),)),
    ("Mick Gordon", (), (("game_ost", 1.0), ("rock_metal", 0.62))),
    ("8082 Audio", ("翟锦彦",), (("game_ost", 1.0), ("guofeng_folk", 0.46))),
    # --- Podcast (有声播客) ---
    ("故事FM", ("StoryFM",), (("podcast", 1.0),)),
    ("忽左忽右", ("Left Right",), (("podcast", 1.0),)),
    ("随机波动", ("Stochastic Volatility",), (("podcast", 1.0),)),
    ("日谈公园", (), (("podcast", 1.0),)),
    ("声动早咖啡", (), (("podcast", 1.0),)),
    ("声东击西", (), (("podcast", 1.0),)),
    ("机核", ("GCORES", "GADIO"), (("podcast", 1.0),)),
    ("梁文道", ("八分",), (("podcast", 1.0),)),
    ("得意忘形", (), (("podcast", 1.0),)),
    ("不合时宜", (), (("podcast", 1.0),)),
    ("无人知晓", (), (("podcast", 1.0),)),
    ("文化有限", (), (("podcast", 1.0),)),
    ("NPR", (), (("podcast", 1.0),)),
    ("Huberman Lab", (), (("podcast", 1.0),)),
    ("Lex Fridman", (), (("podcast", 1.0),)),
    ("Radiolab", (), (("podcast", 1.0),)),
    ("This American Life", (), (("podcast", 1.0),)),
    ("99% Invisible", (), (("podcast", 1.0),)),
    ("Freakonomics Radio", (), (("podcast", 1.0),)),
    ("TED Talks Daily", (), (("podcast", 1.0),)),
)

# Public artist -> primary & secondary genre tuple mapping (canonical artists)
ARTIST_GENRE_GRAPH: dict[str, tuple[str, ...]] = {
    canonical: tuple(genre_id for genre_id, _weight in weights)
    for canonical, _aliases, weights in _CANONICAL_ARTIST_ENTRIES
}

# Category/source alias normalization table
_CATEGORY_ALIAS_MAP: dict[str, tuple[tuple[str, float], ...]] = {
    "mandopop": (("cpop", 1.8),),
    "chinese": (("cpop", 1.5),),
    "cantopop": (("cantopop", 2.2),),
    "hk": (("cantopop", 1.6),),
    "western": (("western_pop", 1.8),),
    "pop": (("cpop", 0.65), ("western_pop", 0.65)),
    "jpop": (("jpop", 2.2),),
    "japanese": (("jpop", 1.7),),
    "kpop": (("kpop", 2.2),),
    "korean": (("kpop", 1.7),),
    "indie": (("indie", 2.2),),
    "alternative": (("indie", 2.0),),
    "classical": (("classical", 2.4),),
    "symphony": (("classical", 2.4),),
    "jazz": (("jazz_blues", 2.4),),
    "blues": (("jazz_blues", 2.4),),
    "audiophile": (("audiophile_vocal", 2.2),),
    "hifi": (("audiophile_vocal", 1.0), ("classical", 0.7), ("jazz_blues", 0.7)),
    "ambient": (("new_age_ambient", 2.2),),
    "new_age": (("new_age_ambient", 2.2),),
    "newage": (("new_age_ambient", 2.2),),
    "instrumental": (("new_age_ambient", 1.4), ("chamber_solo", 1.2)),
    "chamber": (("chamber_solo", 2.4),),
    "solo": (("chamber_solo", 2.0),),
    "live": (("live_soundboard", 2.4),),
    "concert": (("live_soundboard", 2.2),),
    "soundboard": (("live_soundboard", 2.6),),
    "rock": (("rock_metal", 2.2),),
    "metal": (("rock_metal", 2.4),),
    "folk": (("folk_acoustic", 2.2),),
    "acoustic": (("folk_acoustic", 2.0),),
    "rnb": (("rnb_soul", 2.2),),
    "r&b": (("rnb_soul", 2.2),),
    "soul": (("rnb_soul", 2.2),),
    "hiphop": (("hiphop", 2.4),),
    "hip-hop": (("hiphop", 2.4),),
    "rap": (("hiphop", 2.4),),
    "edm": (("edm_synthwave", 2.4),),
    "electronic": (("edm_synthwave", 2.4),),
    "synthwave": (("edm_synthwave", 2.4),),
    "citypop": (("city_pop_funk", 2.4),),
    "city_pop": (("city_pop_funk", 2.4),),
    "funk": (("city_pop_funk", 2.4),),
    "guofeng": (("guofeng_folk", 2.2),),
    "gufeng": (("gufeng_opera", 2.2),),
    "opera": (("gufeng_opera", 1.8), ("classical", 0.8)),
    "ost": (("ost_score", 2.4),),
    "soundtrack": (("ost_score", 2.4),),
    "film": (("ost_score", 2.2),),
    "acg": (("acg_anime", 2.4),),
    "anime": (("acg_anime", 2.4),),
    "game": (("game_ost", 2.4),),
    "vgm": (("game_ost", 2.4),),
    "podcast": (("podcast", 3.0),),
    "rss": (("podcast", 2.8),),
    "radio_talk": (("podcast", 2.6),),
    "audiobook": (("podcast", 2.6),),
}

_SOURCE_HINT_MAP: dict[str, tuple[tuple[str, float], ...]] = {
    "podcast": (("podcast", 3.2),),
    "rss": (("podcast", 3.0),),
    "ia_lma": (("live_soundboard", 2.8),),
    "live_music_archive": (("live_soundboard", 2.8),),
}

# Structural regex cues for precise disambiguation
_PODCAST_EPISODE_RE = re.compile(
    r"(?:第\s*\d+\s*期|(?<![a-z0-9])(?:ep\.?\s*\d{1,4}|episode\s*\d{1,4})(?![a-z0-9])|"
    r"(?<![a-z0-9])podcast(?![a-z0-9])|播客|对谈|访谈|讲书|有声书|电台节目)",
    re.IGNORECASE,
)
_LIVE_TITLE_RE = re.compile(
    r"(?:[\(\[（【]\s*live(?:\s+[^)\]）】]{0,32})?\s*[\)\]）】]|"
    r"(?<![a-z0-9])(?:unplugged|soundboard|sbd|live\s+at|live\s+in|in\s+concert)(?![a-z0-9])|"
    r"现场版|演唱会|不插电|音乐会现场|实录)",
    re.IGNORECASE,
)
_CLASSICAL_OPUS_RE = re.compile(
    r"(?<![a-z0-9])(?:op\.?\s*\d+|bwv\s*\d+|k\.?\s*\d{2,4}|rv\s*\d+|d\.?\s*\d{3}|no\.?\s*\d+\s+in\s+[a-g])(?![a-z0-9])",
    re.IGNORECASE,
)
_ANIME_OP_ED_RE = re.compile(
    r"(?:(?:动画|动漫|番剧|anime)\s*(?:op|ed)\d*|[\(\[（【]\s*(?:op|ed)\d*\s*[\)\]）】]|片头曲|片尾曲)",
    re.IGNORECASE,
)

_ASCII_ONLY_RE = re.compile(r"^[a-z0-9 .&'+\-/]+$")
_ARTIST_SPLIT_RE = re.compile(
    r"\s*(?:/|、|,|;|\||×|feat\.?|ft\.?|featuring|with)\s*",
    re.IGNORECASE,
)
_HANGUL_RE = re.compile(r"[\uac00-\ud7af\u1100-\u11ff]")
_KANA_RE = re.compile(r"[\u3040-\u30ff\u31f0-\u31ff]")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _norm(text: str) -> str:
    if not text:
        return ""
    cleaned = unicodedata.normalize("NFKC", str(text)).strip().lower()
    return re.sub(r"\s+", " ", cleaned)


def _clamp01(value: float) -> float:
    if math.isnan(value) or math.isinf(value):
        return 0.0
    if value <= 0.0:
        return 0.0
    if value >= 1.0:
        return 1.0
    return float(value)


def _compile_token_pattern(token: str) -> re.Pattern[str] | None:
    """Build boundary-safe regex for ASCII-only tokens; None means substring match."""
    if _ASCII_ONLY_RE.match(token):
        return re.compile(r"(?<![a-z0-9])" + re.escape(token) + r"(?![a-z0-9])")
    return None


def _quality_modifiers(quality_hint: str) -> tuple[float, float, float]:
    """Return ``(hires_delta, dr_delta, stage_bonus)`` from a quality string."""
    q = _norm(quality_hint)
    if not q:
        return (0.0, 0.0, 0.0)
    if any(tag in q for tag in ("dsd", "dsf", "dff", "sacd", "master", "母带", "192k", "384k")):
        return (0.12, 0.05, 0.10)
    if any(tag in q for tag in ("hires", "hi-res", "24bit", "24-bit", "96k", "88.2k", "176.4k")):
        return (0.09, 0.04, 0.07)
    if any(tag in q for tag in ("flac", "alac", "wav", "ape", "lossless", "无损", "sq", "16bit")):
        return (0.04, 0.02, 0.03)
    if any(tag in q for tag in ("320k", "exhigh", "hq", "高品")):
        return (-0.02, -0.01, -0.01)
    if any(tag in q for tag in ("128k", "96kbit", "64k", "standard", "mp3", "低品")):
        return (-0.08, -0.04, -0.07)
    return (0.0, 0.0, 0.0)


def _dict_cosine(a: Mapping[str, float], b: Mapping[str, float]) -> float:
    if not a or not b:
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for k, va in a.items():
        fa = float(va)
        norm_a += fa * fa
        if k in b:
            dot += fa * float(b[k])
    for vb in b.values():
        fb = float(vb)
        norm_b += fb * fb
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return _clamp01(dot / (math.sqrt(norm_a) * math.sqrt(norm_b)))


def _seq_cosine(a: Sequence[float], b: Sequence[float]) -> float:
    n = min(len(a), len(b))
    if n == 0:
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for i in range(n):
        fa = float(a[i])
        fb = float(b[i])
        dot += fa * fb
        norm_a += fa * fa
        norm_b += fb * fb
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return _clamp01(dot / (math.sqrt(norm_a) * math.sqrt(norm_b)))


def _extract_feature_parts(
    obj: TrackFeatureVector | Mapping[str, object] | Sequence[float],
) -> tuple[Mapping[str, float] | None, Sequence[float] | None]:
    """Normalize a TrackFeatureVector, structured dict, genre-weight dict, or float seq."""
    if isinstance(obj, TrackFeatureVector):
        return (obj.genre_weights, obj.acoustic_vector)
    if isinstance(obj, Mapping):
        raw_genres = obj.get("genre_weights")
        if raw_genres is None:
            raw_genres = obj.get("genre_affinity")
        raw_vec = obj.get("acoustic_vector")
        if raw_vec is None:
            raw_vec = obj.get("acoustic_profile")
        if isinstance(raw_genres, Mapping) or isinstance(raw_vec, (list, tuple)):
            genres_map: Mapping[str, float] | None = (
                {str(k): float(v) for k, v in raw_genres.items()}
                if isinstance(raw_genres, Mapping)
                else None
            )
            vec_seq: Sequence[float] | None = (
                tuple(float(x) for x in raw_vec)
                if isinstance(raw_vec, (list, tuple))
                else None
            )
            return (genres_map, vec_seq)
        # Plain mapping of feature_key -> float weight (e.g. {"classical": 0.8})
        flat: dict[str, float] = {}
        for k, v in obj.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                flat[str(k)] = float(v)
        return (flat, None)
    if isinstance(obj, (list, tuple)):
        return (None, tuple(float(x) for x in obj))
    return (None, None)


class GenreAcousticTagger:
    """Multi-label 24-genre classifier and 8D acoustic feature extractor."""

    def __init__(self) -> None:
        # Exact normalized alias -> weighted genre pairs
        self._artist_exact: dict[str, tuple[tuple[str, float], ...]] = {}
        # Pattern entries for substring / boundary-safe artist matching
        # (token, compiled_regex_or_None, weighted_genre_pairs)
        self._artist_patterns: list[
            tuple[str, re.Pattern[str] | None, tuple[tuple[str, float], ...]]
        ] = []
        # Keyword entries per genre: (keyword_norm, compiled_regex_or_None, genre_id)
        self._keyword_patterns: list[tuple[str, re.Pattern[str] | None, str]] = []

        self._build_indices()

    def _build_indices(self) -> None:
        seen_artist_tokens: set[str] = set()
        for canonical, aliases, weights in _CANONICAL_ARTIST_ENTRIES:
            for name in (canonical, *aliases):
                tok = _norm(name)
                if not tok or tok in seen_artist_tokens:
                    continue
                seen_artist_tokens.add(tok)
                self._artist_exact[tok] = weights
                self._artist_patterns.append((tok, _compile_token_pattern(tok), weights))

        # Match longer artist tokens first for deterministic specificity
        self._artist_patterns.sort(key=lambda item: len(item[0]), reverse=True)

        seen_kw: set[tuple[str, str]] = set()
        for spec in ALL_24_GENRES:
            for kw in spec.keywords:
                tok = _norm(kw)
                if not tok or (tok, spec.genre_id) in seen_kw:
                    continue
                seen_kw.add((tok, spec.genre_id))
                self._keyword_patterns.append(
                    (tok, _compile_token_pattern(tok), spec.genre_id)
                )

    @staticmethod
    def artist_count() -> int:
        """Return total number of canonical artists in the built-in knowledge graph."""
        return len(_CANONICAL_ARTIST_ENTRIES)

    @staticmethod
    def get_genre(genre_id: str) -> GenreSpec | None:
        """Look up one of the 24 genres by exact ID."""
        return GENRE_BY_ID.get(_norm(genre_id))

    @staticmethod
    def list_families(*, six_family: bool = False) -> tuple[GenreFamilySpec, ...]:
        """Return either the 4 canonical UI families or the 6 fine-grained display families."""
        return GENRE_FAMILIES_6 if six_family else GENRE_FAMILIES

    @staticmethod
    def list_genres_by_family(family_id: str = "all") -> tuple[GenreSpec, ...]:
        """Return genres belonging to a family (supports ``all``, 4-tab, and 6-family IDs)."""
        key = _norm(family_id) if family_id else "all"
        if not key or key == "all":
            return ALL_24_GENRES
        family = ALL_GENRE_FAMILIES_BY_ID.get(key)
        if family is None:
            return ()
        return tuple(GENRE_BY_ID[gid] for gid in family.genre_ids if gid in GENRE_BY_ID)

    def lookup_artist_genres(self, artist: str) -> dict[str, float]:
        """Return raw genre weights matched from the built-in artist knowledge graph."""
        scores: dict[str, float] = {}
        self._match_artists(artist, scores, weight_scale=1.0)
        return scores

    def _match_artists(
        self,
        text: str,
        scores: dict[str, float],
        *,
        weight_scale: float,
        allow_short_ascii: bool = True,
    ) -> bool:
        norm_text = _norm(text)
        if not norm_text:
            return False

        matched = False
        # 1. Exact full match first (preserves artists with '&' or '.' like 'B.B. King')
        direct = self._artist_exact.get(norm_text)
        if direct is not None:
            for gid, w in direct:
                scores[gid] = scores.get(gid, 0.0) + w * weight_scale
            return True

        # 2. Split multi-artist credits (or "Title - Artist" halves) and check exact matches
        segments = [seg.strip() for seg in _ARTIST_SPLIT_RE.split(norm_text) if seg.strip()]
        if " - " in norm_text:
            for part in norm_text.split(" - "):
                clean_part = part.strip()
                if clean_part and clean_part not in segments:
                    segments.append(clean_part)
        if len(segments) > 1:
            for seg in segments:
                seg_match = self._artist_exact.get(seg)
                if seg_match is not None:
                    for gid, w in seg_match:
                        scores[gid] = scores.get(gid, 0.0) + w * weight_scale
                    matched = True

        # 3. Substring / word-boundary pattern scan when exact segment missed
        if not matched:
            for tok, pattern, weights in self._artist_patterns:
                if not allow_short_ascii and pattern is not None and len(tok) < 4:
                    continue
                if pattern is not None:
                    hit = bool(pattern.search(norm_text))
                else:
                    hit = tok in norm_text
                if hit:
                    for gid, w in weights:
                        scores[gid] = scores.get(gid, 0.0) + w * weight_scale
                    matched = True
                    # Cap scan at first primary match per segment unless multiple artists present
                    if len(segments) <= 1:
                        break
        return matched

    def _match_keywords(
        self,
        text: str,
        scores: dict[str, float],
        *,
        weight_scale: float,
    ) -> None:
        norm_text = _norm(text)
        if not norm_text:
            return
        matched_genres: set[str] = set()
        for tok, pattern, gid in self._keyword_patterns:
            if pattern is not None:
                hit = bool(pattern.search(norm_text))
            else:
                hit = tok in norm_text
            if hit:
                # Dampen repeated keyword hits within the same genre to avoid runaway skew
                factor = 1.0 if gid not in matched_genres else 0.35
                scores[gid] = scores.get(gid, 0.0) + weight_scale * factor
                matched_genres.add(gid)

    @staticmethod
    def _script_fallback_scores(combined_text: str) -> dict[str, float]:
        if _HANGUL_RE.search(combined_text):
            return {"kpop": 0.62, "western_pop": 0.20, "indie": 0.18}
        if _KANA_RE.search(combined_text):
            return {"jpop": 0.58, "acg_anime": 0.26, "city_pop_funk": 0.16}
        if _CJK_RE.search(combined_text):
            return {"cpop": 0.60, "indie": 0.22, "folk_acoustic": 0.18}
        if re.search(r"[a-z]", combined_text):
            return {"western_pop": 0.56, "indie": 0.26, "rock_metal": 0.18}
        return {"cpop": 0.50, "western_pop": 0.30, "indie": 0.20}

    def classify_track(
        self,
        title: str,
        artist: str = "",
        album: str = "",
        source: str = "",
        quality_hint: str = "",
        category_hint: str = "",
    ) -> TrackFeatureVector:
        """Classify a track into multi-label 24-genre weights and an 8D acoustic vector."""
        scores: dict[str, float] = {}

        norm_title = _norm(title)
        norm_artist = _norm(artist)
        norm_album = _norm(album)
        norm_source = _norm(source)
        norm_cat = _norm(category_hint)
        combined = " ".join(part for part in (norm_title, norm_artist, norm_album) if part)

        # Layer 1: Explicit source & category priors
        if norm_source in _SOURCE_HINT_MAP:
            for gid, w in _SOURCE_HINT_MAP[norm_source]:
                scores[gid] = scores.get(gid, 0.0) + w

        if norm_cat:
            if norm_cat in GENRE_BY_ID:
                scores[norm_cat] = scores.get(norm_cat, 0.0) + 2.6
            elif norm_cat in _CATEGORY_ALIAS_MAP:
                for gid, w in _CATEGORY_ALIAS_MAP[norm_cat]:
                    scores[gid] = scores.get(gid, 0.0) + w

        # Layer 2: Artist knowledge graph (primary credit + fallback from title/album)
        artist_hit = self._match_artists(norm_artist, scores, weight_scale=3.4)
        if not artist_hit and norm_title:
            self._match_artists(
                norm_title, scores, weight_scale=2.4, allow_short_ascii=False
            )
        elif norm_title and " - " in norm_title:
            # Support combined "Artist - Title" strings when artist arg is partial
            self._match_artists(
                norm_title, scores, weight_scale=1.2, allow_short_ascii=False
            )
        if not artist_hit and norm_album:
            self._match_artists(
                norm_album, scores, weight_scale=1.1, allow_short_ascii=False
            )

        # Layer 3: Keyword & structural metadata cues
        self._match_keywords(norm_title, scores, weight_scale=1.85)
        self._match_keywords(norm_album, scores, weight_scale=1.25)

        if _PODCAST_EPISODE_RE.search(combined):
            scores["podcast"] = scores.get("podcast", 0.0) + 3.2
        if _LIVE_TITLE_RE.search(combined):
            scores["live_soundboard"] = scores.get("live_soundboard", 0.0) + 2.8
        if _CLASSICAL_OPUS_RE.search(combined):
            scores["classical"] = scores.get("classical", 0.0) + 2.0
            scores["chamber_solo"] = scores.get("chamber_solo", 0.0) + 1.2
        if _ANIME_OP_ED_RE.search(combined):
            scores["acg_anime"] = scores.get("acg_anime", 0.0) + 2.4

        # Layer 4: Safe fallback when no known artist/keyword/hint matched
        if not scores:
            scores = self._script_fallback_scores(combined)

        # Normalize top genres into clean probability-like weights summing to 1.0
        ranked = sorted(
            ((gid, val) for gid, val in scores.items() if gid in GENRE_BY_ID and val > 0.0),
            key=lambda item: (-item[1], item[0]),
        )
        if not ranked:
            ranked = [("cpop", 1.0)]

        top_ranked = ranked[:5]
        total = sum(val for _, val in top_ranked)
        filtered = [
            (gid, val / total)
            for gid, val in top_ranked
            if (val / total) >= 0.03
        ]
        if not filtered:
            filtered = [(top_ranked[0][0], 1.0)]
        renorm = sum(w for _, w in filtered)
        genre_weights: dict[str, float] = {}
        running = 0.0
        for idx, (gid, w) in enumerate(filtered):
            if idx == len(filtered) - 1:
                weight = round(max(0.0, 1.0 - running), 4)
            else:
                weight = round(w / renorm, 4)
                running += weight
            genre_weights[gid] = weight

        primary_genre = filtered[0][0]

        # Compute 8D acoustic vector via weighted blend of matched genre centroids
        acc = [0.0] * _ACOUSTIC_DIM_COUNT
        for gid, weight in genre_weights.items():
            centroid = GENRE_BY_ID[gid].acoustic_centroid
            for d in range(_ACOUSTIC_DIM_COUNT):
                acc[d] += weight * centroid[d]

        # Apply subtle track-level acoustic modifiers
        hires_delta, dr_delta, stage_bonus = _quality_modifiers(quality_hint)
        acc[7] = _clamp01(acc[7] + hires_delta)
        acc[4] = _clamp01(acc[4] + dr_delta)

        if _LIVE_TITLE_RE.search(combined):
            acc[1] = _clamp01(acc[1] + 0.07)
            acc[4] = _clamp01(acc[4] + 0.04)
        if any(tag in combined for tag in ("acoustic", "不插电", "独奏", "unplugged")):
            acc[3] = _clamp01(acc[3] + 0.06)
            acc[5] = _clamp01(acc[5] - 0.04)
        if any(tag in combined for tag in ("remix", "club mix", "dj版")):
            acc[2] = _clamp01(acc[2] + 0.07)
            acc[5] = _clamp01(acc[5] + 0.07)
            acc[4] = _clamp01(acc[4] - 0.06)

        acoustic_vector = tuple(round(_clamp01(v), 4) for v in acc)

        # Open-back HiFi soundstage & dynamic suitability score in [0.0, 1.0]
        weighted_affinity = sum(
            weight * GENRE_BY_ID[gid].hifi_affinity
            for gid, weight in genre_weights.items()
        )
        acoustic_stage = (
            0.30 * acoustic_vector[1]  # soundstage_width
            + 0.25 * acoustic_vector[4]  # dynamic_range
            + 0.25 * acoustic_vector[7]  # hires_priority
            + 0.20 * acoustic_vector[3]  # instrumental_purity
        )
        hifi_stage_score = round(
            _clamp01(0.50 * weighted_affinity + 0.50 * acoustic_stage + stage_bonus),
            4,
        )

        return TrackFeatureVector(
            primary_genre=primary_genre,
            genre_weights=genre_weights,
            acoustic_vector=acoustic_vector,
            hifi_stage_score=hifi_stage_score,
        )

    @staticmethod
    def cosine_similarity(
        vec_a: TrackFeatureVector | Mapping[str, object],
        vec_b: TrackFeatureVector | Mapping[str, object],
    ) -> float:
        """Compute bounded ``[0.0, 1.0]`` similarity between two feature vectors or dicts."""
        genres_a, acoustic_a = _extract_feature_parts(vec_a)
        genres_b, acoustic_b = _extract_feature_parts(vec_b)

        has_genres = genres_a is not None and genres_b is not None
        has_acoustic = acoustic_a is not None and acoustic_b is not None

        if has_genres and has_acoustic:
            g_sim = _dict_cosine(genres_a, genres_b)
            a_sim = _seq_cosine(acoustic_a, acoustic_b)
            return round(_clamp01(0.55 * g_sim + 0.45 * a_sim), 6)
        if has_genres:
            return round(_clamp01(_dict_cosine(genres_a, genres_b)), 6)
        if has_acoustic:
            return round(_clamp01(_seq_cosine(acoustic_a, acoustic_b)), 6)
        return 0.0


_DEFAULT_TAGGER: GenreAcousticTagger | None = None


def default_tagger() -> GenreAcousticTagger:
    """Return a shared module-level :class:`GenreAcousticTagger` instance."""
    global _DEFAULT_TAGGER
    if _DEFAULT_TAGGER is None:
        _DEFAULT_TAGGER = GenreAcousticTagger()
    return _DEFAULT_TAGGER


__all__ = (
    "ACOUSTIC_DIM_NAMES",
    "ALL_24_GENRES",
    "ALL_GENRE_FAMILIES_BY_ID",
    "ARTIST_GENRE_GRAPH",
    "GENRE_BY_ID",
    "GENRE_FAMILIES",
    "GENRE_FAMILIES_6",
    "GENRE_FAMILY_BY_ID",
    "GENRE_ID_ALIASES",
    "GENRE_TAXONOMY_24",
    "GenreAcousticTagger",
    "GenreFamilySpec",
    "GenreSpec",
    "TrackFeatureVector",
    "default_tagger",
    "normalize_genre_id",
)
