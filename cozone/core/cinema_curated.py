"""Douban curated discovery, Bangumi anime weekly calendar & 6h disk cache for COZONE Cinema.

Design invariants:
- Strictly zero network calls when PYTEST_CURRENT_TEST is set unless an explicit `fetcher` is passed.
- Rich built-in offline fallback seed entries so Cinema discovery, vertical tabs & anime calendar
  are never empty even offline or when upstream APIs throttle (403/418/429/5xx).
- Host-scoped Referer boundary protection (never leaks Douban/Bangumi Referer to third-party hosts).
- 6-hour JSON disk + in-memory cache at ``app_dir() / "cinema_curated_cache.json"`` (<0.5s warm reads).
"""
from __future__ import annotations

import atexit
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed, wait
from dataclasses import asdict, dataclass, replace
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter

from . import durable
from .cinema_models import (
    CinemaCategory,
    CinemaItem,
    PlayEpisode,
    PlayRoute,
    fold_trad_to_simp,
    make_item_key,
    normalize_cinema_title,
)
from .settings import app_dir

CURATED_CACHE_FILENAME = "cinema_curated_cache.json"
CURATED_CACHE_TTL_SEC = 6 * 3600  # 6 hours
CURATED_PAGE_SIZE = 24
CURATED_CONNECT_TIMEOUT_SEC = 1.2
CURATED_READ_TIMEOUT_SEC = 2.2
CURATED_POOL_DEADLINE_SEC = 2.4
CURATED_ATTEMPT_TIMEOUT_CAP = CURATED_READ_TIMEOUT_SEC
_ENDPOINT_COOLDOWN_SEC = 120.0
_DOUBAN_CONCURRENCY_SEM = threading.BoundedSemaphore(4)

_UA_DESKTOP = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)
_UA_MOBILE = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1"
)

# Primary concrete URLs (kept backward-compatible for callers inspecting DOUBAN_FEED_URLS)
DOUBAN_FEED_URLS: dict[str, str] = {
    "movie_hot": (
        "https://movie.douban.com/j/search_subjects"
        "?type=movie&tag=%E7%83%AD%E9%97%A8&sort=recommend&page_limit=24&page_start=0"
    ),
    "movie_top": (
        "https://m.douban.com/rexxar/api/v2/subject_collection/movie_top250/items"
        "?start=0&count=24"
    ),
    "tv_hot": (
        "https://m.douban.com/rexxar/api/v2/subject_collection/tv_hot/items"
        "?start=0&count=24"
    ),
}

# Multi-endpoint live failover chains for hot/top movie & TV charts ({start}, {limit} placeholders)
DOUBAN_FEED_FALLBACK_URLS: dict[str, tuple[str, ...]] = {
    "movie_hot": (
        "https://movie.douban.com/j/search_subjects"
        "?type=movie&tag=%E7%83%AD%E9%97%A8&sort=recommend&page_limit={limit}&page_start={start}",
        "https://m.douban.com/rexxar/api/v2/subject_collection/movie_hot_gaia/items"
        "?start={start}&count={limit}",
        "https://movie.douban.com/j/new_search_subjects"
        "?sort=U&range=0,10&tags=%E7%94%B5%E5%BD%B1&start={start}",
        "https://m.douban.com/rexxar/api/v2/subject_collection/movie_showing/items"
        "?start={start}&count={limit}",
    ),
    "movie_top": (
        "https://m.douban.com/rexxar/api/v2/subject_collection/movie_top250/items"
        "?start={start}&count={limit}",
        "https://movie.douban.com/j/chart/top_list"
        "?type=11&interval_id=100%3A90&action=&start={start}&limit={limit}",
        "https://movie.douban.com/j/new_search_subjects"
        "?sort=S&range=8,10&tags=%E7%94%B5%E5%BD%B1&start={start}",
    ),
    "tv_hot": (
        "https://m.douban.com/rexxar/api/v2/subject_collection/tv_hot/items"
        "?start={start}&count={limit}",
        "https://movie.douban.com/j/new_search_subjects"
        "?sort=U&range=0,10&tags=%E7%94%B5%E8%A7%86%E5%89%A7&start={start}",
        "https://movie.douban.com/j/new_search_subjects"
        "?sort=U&range=0,10&tags=%E5%89%A7%E9%9B%86&start={start}",
    ),
}

# Verified multi-endpoint vertical feed templates (with {start} and {limit} pagination placeholders)
DOUBAN_REXXAR_VERTICAL_URLS: dict[str, tuple[str, ...]] = {
    "documentary": (
        "https://movie.douban.com/j/search_subjects"
        "?type=movie&tag=%E7%BA%AA%E5%BD%95%E7%89%87&sort=recommend&page_limit={limit}&page_start={start}",
        "https://movie.douban.com/j/new_search_subjects"
        "?sort=U&range=0,10&tags=%E7%BA%AA%E5%BD%95%E7%89%87&start={start}",
        "https://movie.douban.com/j/chart/top_list"
        "?type=1&interval_id=100%3A90&action=&start={start}&limit={limit}",
    ),
    "variety": (
        "https://movie.douban.com/j/new_search_subjects"
        "?sort=U&range=0,10&tags=%E7%BB%BC%E8%89%BA&start={start}",
        "https://m.douban.com/rexxar/api/v2/subject_collection/tv_variety_show/items"
        "?start={start}&count={limit}",
        "https://m.douban.com/rexxar/api/v2/tv/recommend"
        "?refresh=0&start={start}&count={limit}"
        "&selected_categories=%7B%22%E7%B1%BB%E5%9E%8B%22%3A%22%E7%BB%BC%E8%89%BA%22%7D"
        "&tags=%E7%BB%BC%E8%89%BA",
    ),
    "sports": (
        "https://movie.douban.com/j/search_subjects"
        "?type=movie&tag=%E8%BF%90%E5%8A%A8&sort=recommend&page_limit={limit}&page_start={start}",
        "https://movie.douban.com/j/new_search_subjects"
        "?sort=U&range=0,10&tags=%E8%BF%90%E5%8A%A8&start={start}",
        "https://movie.douban.com/j/chart/top_list"
        "?type=18&interval_id=100%3A90&action=&start={start}&limit={limit}",
        "https://m.douban.com/rexxar/api/v2/movie/recommend"
        "?refresh=0&start={start}&count={limit}"
        "&selected_categories=%7B%22%E7%B1%BB%E5%9E%8B%22%3A%22%E8%BF%90%E5%8A%A8%22%7D"
        "&tags=%E8%BF%90%E5%8A%A8",
    ),
    "short_drama": (
        "https://movie.douban.com/j/new_search_subjects"
        "?sort=U&range=0,10&tags=%E7%9F%AD%E5%89%A7&start={start}",
        "https://m.douban.com/rexxar/api/v2/tv/recommend"
        "?refresh=0&start={start}&count={limit}"
        "&selected_categories=%7B%7D&tags=%E7%9F%AD%E5%89%A7",
    ),
}

_VERTICAL_CATEGORY_LABELS: dict[str, str] = {
    "documentary": "纪录片",
    "variety": "综艺",
    "sports": "体育",
    "short_drama": "短剧",
    "movie_hot": "电影",
    "movie_top": "电影",
    "tv_hot": "剧集",
}

# Leaf-first category preferences for MacCMS v10 providers where parent category IDs return 0 rows
_MACCMS_LEAF_CATEGORY_PREFS: dict[str, tuple[str, ...]] = {
    "documentary": ("纪录片", "记录片", "人文", "探索", "自然"),
    "variety": ("大陆综艺", "内地综艺", "国产综艺", "港台综艺", "日韩综艺", "综艺片", "演唱会", "综艺"),
    "sports": ("体育赛事", "足球", "篮球", "NBA", "英超", "欧冠", "斯诺克", "网球", "体育"),
    "short_drama": ("短剧", "爽剧", "微短剧", "短剧大全", "女频", "男频"),
}

_MACCMS_CAT_CACHE_LOCK = threading.Lock()
_MACCMS_CAT_CACHE: dict[str, tuple[float, list[CinemaCategory]]] = {}
_MACCMS_CAT_CACHE_TTL = 1800.0

_MAX_CURATED_HTTP_POOLS = 8
_CURATED_HTTP_POOL_LOCK = threading.Lock()
_CURATED_HTTP_POOLS: OrderedDict[str, requests.Session] = OrderedDict()

_INFLIGHT_GUARD = threading.Lock()
_INFLIGHT_LOCKS: dict[str, threading.Lock] = {}

_COOLDOWN_LOCK = threading.Lock()
_ENDPOINT_COOLDOWN: dict[str, float] = {}

_DISK_CACHE_LOCK = threading.Lock()
_MEM_DISK_CACHE: dict[str, tuple[int, int, dict[str, Any]]] = {}

BANGUMI_CALENDAR_URL = "https://api.bgm.tv/calendar"
BANGUMI_CALENDAR_FALLBACK_URLS: tuple[str, ...] = (
    "https://m.douban.com/rexxar/api/v2/subject_collection/tv_animation/items?start=0&count=35",
    "https://movie.douban.com/j/new_search_subjects?sort=U&range=0,10&tags=%E6%97%A5%E6%9C%AC%E5%8A%A8%E7%94%BB&start=0",
)

WEEKDAY_LABELS: tuple[tuple[int, str], ...] = (
    (1, "周一"),
    (2, "周二"),
    (3, "周三"),
    (4, "周四"),
    (5, "周五"),
    (6, "周六"),
    (7, "周日"),
)

_RATING_RE = re.compile(r"(?:豆瓣|★|评分|BGM)?\s*([1-9](?:\.\d)?|10(?:\.0)?)\s*(?:分)?")
_STRICT_RATING_RE = re.compile(r"(?:豆瓣|★|评分|BGM)\s*([1-9]\.\d|10(?:\.0)?)")
_PLACEHOLDER_POSTER_MARKERS: tuple[str, ...] = (
    "movie_default_",
    "tv_default_",
    "cuphead/movie-static/pics/",
    "/img/files/file-",
)

FetcherFn = Callable[[str, float, str | None], Any]


@dataclass(frozen=True)
class CuratedEntry:
    title: str
    rating: str = ""
    year: str = ""
    poster_url: str = ""
    category: str = ""
    area: str = ""
    summary: str = ""
    weekday: int = 0  # 1=Mon .. 7=Sun (for anime calendar)
    feed_key: str = ""
    detail_url: str = ""


# ------------------------------------------------------------------ Built-in Offline Fallback Seeds
_OFFLINE_DOUBAN_SEEDS: dict[str, tuple[CuratedEntry, ...]] = {
    "movie_hot": (
        CuratedEntry("哪吒之魔童闹海", "8.5", "2025", "", "电影", "中国大陆", "天劫之后，哪吒与敖丙的灵魂尚存，太乙真人打算用七色宝莲为二人重塑肉身，却遭遇重重危机。", 0, "movie_hot", "https://movie.douban.com/subject/34780991/"),
        CuratedEntry("欢迎来龙餐馆", "8.7", "2026", "", "电影", "中国大陆", "海外华人厨师在中东经营中餐馆，在动荡局势与市井烟火中守护身边普通人的生活与尊严。", 0, "movie_hot", "https://movie.douban.com/subject/35811064/"),
        CuratedEntry("好东西", "9.1", "2024", "", "电影", "中国大陆", "单亲妈妈王铁梅带小孩王茉莉搬到新家，结识了邻居小叶，两位性格迥异的女性在日常生活中彼此扶持。", 0, "movie_hot", "https://movie.douban.com/subject/36154853/"),
        CuratedEntry("破·地狱", "8.4", "2024", "", "电影", "中国香港", "婚礼策划师道生改行成为葬礼经纪人，在与喃呒师傅文哥的合作中重新理解生死与亲情。", 0, "movie_hot", "https://movie.douban.com/subject/36712987/"),
        CuratedEntry("沙丘2", "8.2", "2024", "", "电影", "美国", "保罗·厄崔迪与契妮及弗雷曼人联手，在厄拉科斯荒漠展开关乎家族命运与帝国秩序的对决。", 0, "movie_hot", "https://movie.douban.com/subject/3001114/"),
        CuratedEntry("周处除三害", "8.1", "2024", "", "电影", "中国台湾", "通缉犯陈桂林得知自己在通缉榜排名第三，决心查出前两名在逃嫌犯的下落并逐一寻访。", 0, "movie_hot", "https://movie.douban.com/subject/36151692/"),
        CuratedEntry("奥本海默", "8.8", "2023", "", "电影", "美国", "理论物理学家罗伯特·奥本海默主持曼哈顿计划，在科研突破之后直面时代与伦理审视。", 0, "movie_hot", "https://movie.douban.com/subject/35593344/"),
        CuratedEntry("流浪地球2", "8.3", "2023", "", "电影", "中国大陆", "太阳危机逼近，人类启动移山计划建造行星发动机，多国航天与科研团队协力化解月球坠落危机。", 0, "movie_hot", "https://movie.douban.com/subject/35267208/"),
        CuratedEntry("机器人之梦", "9.1", "2023", "", "电影", "西班牙", "八十年代的纽约，孤独的小狗订购了一台机器人伙伴，一场海滩意外让双方在四季更替中各自成长。", 0, "movie_hot", "https://movie.douban.com/subject/35426925/"),
        CuratedEntry("封神第一部：朝歌风云", "7.8", "2023", "", "电影", "中国大陆", "商王殷寿继位后朝局震荡，昆仑仙人姜子牙携封神榜下山寻找天下共主，质子姬发逐步觉醒。", 0, "movie_hot", "https://movie.douban.com/subject/10000940/"),
    ),
    "movie_top": (
        CuratedEntry("肖申克的救赎", "9.7", "1994", "", "电影", "美国", "银行家安迪含冤入狱，在肖申克监狱中凭借耐心与学识度过十九年岁月并寻回自由。", 0, "movie_top", "https://movie.douban.com/subject/1292052/"),
        CuratedEntry("霸王别姬", "9.6", "1993", "", "电影", "中国香港", "段小楼与程蝶衣自幼同门学艺，一人演生一人饰旦，在半个世纪的时代变迁中演绎悲欢离合。", 0, "movie_top", "https://movie.douban.com/subject/1291546/"),
        CuratedEntry("控方证人", "9.6", "1957", "", "电影", "美国", "伦敦刑辩律师威尔弗爵士带病接手一桩谋杀重案，法庭证词层层反转直至最后一刻。", 0, "movie_top", "https://movie.douban.com/subject/1296141/"),
        CuratedEntry("泰坦尼克号", "9.5", "1997", "", "电影", "美国", "1912年远洋客轮泰坦尼克号首航途中，青年画家杰克与露丝相遇，在海难来临时共同面对生死考验。", 0, "movie_top", "https://movie.douban.com/subject/1292722/"),
        CuratedEntry("星际穿越", "9.4", "2014", "", "电影", "美国", "地球生态持续恶化，前宇航员库珀率探险队穿过土星附近的虫洞，考察适宜人类居住的远方行星。", 0, "movie_top", "https://movie.douban.com/subject/1889243/"),
        CuratedEntry("千与千寻", "9.4", "2001", "", "电影", "日本", "少女千寻随父母误入神灵世界，为救回双亲在汤屋工作，学会独立面对未知与离别。", 0, "movie_top", "https://movie.douban.com/subject/1291561/"),
        CuratedEntry("盗梦空间", "9.4", "2010", "", "电影", "美国", "造梦师柯布组建团队进入多层梦境结构，执行一项潜意识信息植入任务。", 0, "movie_top", "https://movie.douban.com/subject/3541415/"),
        CuratedEntry("楚门的世界", "9.4", "1998", "", "电影", "美国", "楚门自出生起生活在全天候直播的巨大摄影棚城镇中，察觉异样后他决定驶向边界寻找真实生活。", 0, "movie_top", "https://movie.douban.com/subject/1292064/"),
        CuratedEntry("十二怒汉", "9.4", "1957", "", "电影", "美国", "十二名陪审员在密闭评议室围绕一桩少年弑父案展开辩论，逐条核验合理怀疑。", 0, "movie_top", "https://movie.douban.com/subject/1293182/"),
        CuratedEntry("让子弹飞", "9.0", "2010", "", "电影", "中国大陆", "民国年间，张牧之化名县长马邦德赴鹅城上任，与地方恶霸黄四郎展开连番周旋。", 0, "movie_top", "https://movie.douban.com/subject/3742360/"),
    ),
    "tv_hot": (
        CuratedEntry("山花烂漫时", "9.6", "2024", "", "剧集", "中国大陆", "张桂梅在云南山区筹建免费女子高中，带领师生克服办学困难、改变山区女孩求学命运。", 0, "tv_hot", "https://movie.douban.com/subject/36049807/"),
        CuratedEntry("漫长的季节", "9.4", "2023", "", "剧集", "中国大陆", "北方小城桦林一桩跨越近二十年的旧案，在三位老人的追查中逐渐拼出完整真相。", 0, "tv_hot", "https://movie.douban.com/subject/35337517/"),
        CuratedEntry("我的阿勒泰", "8.9", "2024", "", "剧集", "中国大陆", "汉族少女李文秀回到北疆阿勒泰牧区与母亲经营小卖部，在草原迁徙生活中结识哈萨克少年巴太。", 0, "tv_hot", "https://movie.douban.com/subject/36317424/"),
        CuratedEntry("唐朝诡事录之西行", "8.6", "2024", "", "剧集", "中国大陆", "卢凌风与苏无名奉命西行赴任，沿途侦破多起奇案并守护地方安宁。", 0, "tv_hot", "https://movie.douban.com/subject/36154355/"),
        CuratedEntry("边水往事", "7.9", "2024", "", "剧集", "中国大陆", "打工青年沈星意外滞留边境三边坡，在鱼龙混杂的环境中结识猜叔并设法回归正常生活。", 0, "tv_hot", "https://movie.douban.com/subject/35869325/"),
        CuratedEntry("三体", "8.7", "2023", "", "剧集", "中国大陆", "纳米材料学者汪淼与刑警史强联合调查多起科研人员异常事件，逐步发现地外文明线索。", 0, "tv_hot", "https://movie.douban.com/subject/26647087/"),
        CuratedEntry("繁花", "8.7", "2023", "", "剧集", "中国大陆", "九十年代初的上海黄河路，青年阿宝在时代浪潮中从事外贸与实业经营，见证城市商业变迁。", 0, "tv_hot", "https://movie.douban.com/subject/34874646/"),
        CuratedEntry("狂飙", "8.5", "2023", "", "剧集", "中国大陆", "京海市刑警安欣与地方黑恶势力展开横跨二十年的较量与追查。", 0, "tv_hot", "https://movie.douban.com/subject/35465232/"),
        CuratedEntry("黑暗荣耀", "8.9", "2022", "", "剧集", "韩国", "高中时期遭受校园侵害的文东恩成年后成为小学教师，按计划向昔日加害者追讨公道。", 0, "tv_hot", "https://movie.douban.com/subject/35314632/"),
        CuratedEntry("绝命毒师", "9.6", "2008", "", "剧集", "美国", "高中化学教师沃尔特·怀特确诊重病后步入灰色地带，家庭与人生轨迹彻底改变。", 0, "tv_hot", "https://movie.douban.com/subject/2373195/"),
    ),
}

_OFFLINE_BANGUMI_CALENDAR: dict[int, tuple[CuratedEntry, ...]] = {
    1: (
        CuratedEntry("葬送的芙莉莲", "9.1", "2024", "", "动漫", "日本", "勇者小队击败魔王后，精灵魔法使芙莉莲重新踏上旅途，追忆故友并理解人类情感。", 1, "anime_calendar", "https://bgm.tv/subject/400602"),
        CuratedEntry("迷宫饭", "8.4", "2024", "", "动漫", "日本", "冒险者莱欧斯小队深入地下迷宫营救妹妹，沿途利用魔物食材烹制料理维持补给。", 1, "anime_calendar", "https://bgm.tv/subject/395378"),
        CuratedEntry("灵能百分百 III", "9.0", "2022", "", "动漫", "日本", "超能力中学生影山茂夫在日常生活中面对升学志愿、友情与自我接纳课题。", 1, "anime_calendar", "https://bgm.tv/subject/353709"),
        CuratedEntry("银魂", "9.3", "2006", "", "动漫", "日本", "江户万事屋三人组承接街头巷尾的各类委托，在欢笑与羁绊中守护身边伙伴。", 1, "anime_calendar", "https://bgm.tv/subject/247"),
    ),
    2: (
        CuratedEntry("药屋少女的呢喃", "8.5", "2024", "", "动漫", "日本", "熟悉药草知识的少女猫猫在宫廷任职期间，依靠药理常识解开多桩疑难事件。", 2, "anime_calendar", "https://bgm.tv/subject/424573"),
        CuratedEntry("命运石之门", "9.2", "2011", "", "动漫", "日本", "秋叶原社团成员偶然研发出能向过去发送短讯的装置，引发连锁世界线变动。", 2, "anime_calendar", "https://bgm.tv/subject/10380"),
        CuratedEntry("排球少年！！", "9.2", "2024", "", "动漫", "日本", "乌野高中排球部与音驹高中在全国大赛赛场重逢，展开高强度攻防比赛。", 2, "anime_calendar", "https://bgm.tv/subject/395371"),
        CuratedEntry("跃动青春", "8.6", "2023", "", "动漫", "日本", "从北陆小城来到东京求学的岩仓美津未，以真诚性格带动同班同学共同成长。", 2, "anime_calendar", "https://bgm.tv/subject/358803"),
    ),
    3: (
        CuratedEntry("胆大党", "8.3", "2024", "", "动漫", "日本", "相信幽灵的高中女生小桃与热衷外星现象的同学厄卡伦携手应对超自然事件。", 3, "anime_calendar", "https://bgm.tv/subject/467461"),
        CuratedEntry("钢之炼金术师 FA", "9.5", "2009", "", "动漫", "日本", "爱德华与阿尔冯斯兄弟为找回失去的身体踏上旅途，揭开国家炼金术背后的真相。", 3, "anime_calendar", "https://bgm.tv/subject/1428"),
        CuratedEntry("凡人修仙传", "8.6", "2024", "", "动漫", "中国大陆", "山村少年韩立拜入七玄门后踏入修仙界，凭审慎行事与刻苦修行稳步历练。", 3, "anime_calendar", "https://bgm.tv/subject/295857"),
        CuratedEntry("致不灭的你", "8.1", "2021", "", "动漫", "日本", "被投放到大地的球体在漫长旅途中化作不同生命形态，体察人间悲喜与离合。", 3, "anime_calendar", "https://bgm.tv/subject/302076"),
    ),
    4: (
        CuratedEntry("孤独摇滚！", "8.9", "2022", "", "动漫", "日本", "不擅长社交的吉他手后藤一里加入结束乐队，在Livehouse排练与演出中克服怯场。", 4, "anime_calendar", "https://bgm.tv/subject/328609"),
        CuratedEntry("咒术回战", "8.0", "2023", "", "动漫", "日本", "高中生虎杖悠仁进入咒术高专学习，与同伴执行任务并应对涩谷事变。", 4, "anime_calendar", "https://bgm.tv/subject/369768"),
        CuratedEntry("雾山五行", "8.8", "2023", "", "动漫", "中国大陆", "水墨画风奇幻动画，火行闻人翊悬为营救亲人深入雾山与各方妖兽交锋。", 4, "anime_calendar", "https://bgm.tv/subject/311103"),
        CuratedEntry("白箱", "9.1", "2014", "", "动漫", "日本", "制作进行宫森葵与伙伴们在动画公司协力化解工期危机，展现动画行业幕后群像。", 4, "anime_calendar", "https://bgm.tv/subject/110467"),
    ),
    5: (
        CuratedEntry("进击的巨人 完结篇", "9.3", "2023", "", "动漫", "日本", "调查兵团成员集结迎战最终危机，为绵延多年的墙内外纷争画上句号。", 5, "anime_calendar", "https://bgm.tv/subject/376701"),
        CuratedEntry("间谍过家家", "8.0", "2023", "", "动漫", "日本", "西国情报员洛伊德、约尔与阿尼亚组建临时家庭，在日常校园与外勤任务间默契配合。", 5, "anime_calendar", "https://bgm.tv/subject/403238"),
        CuratedEntry("时光代理人", "8.4", "2023", "", "动漫", "中国大陆", "时光照相馆的程小时与陆光配合完成委托，同时追查连环案件线索。", 5, "anime_calendar", "https://bgm.tv/subject/349441"),
        CuratedEntry("葬送的芙莉莲 第二季", "9.0", "2026", "", "动漫", "日本", "芙莉莲、菲伦与休塔尔克继续向北方诸国前行，踏入黄金乡与新一级魔法使试炼篇章。", 5, "anime_calendar", "https://bgm.tv/subject/515759"),
    ),
    6: (
        CuratedEntry("鬼灭之刃 柱训练篇", "8.1", "2024", "", "动漫", "日本", "炭治郎与鬼杀队成员参加九柱主持的强化训练，为决战做好准备。", 6, "anime_calendar", "https://bgm.tv/subject/441614"),
        CuratedEntry("辉夜大小姐想让我告白", "8.7", "2022", "", "动漫", "日本", "秀知院学园学生会会长白银御行与副会长四宫辉夜围绕文化祭展开心理博弈。", 6, "anime_calendar", "https://bgm.tv/subject/317613"),
        CuratedEntry("剑来", "8.3", "2024", "", "动漫", "中国大陆", "骊珠洞天少年陈平安远游求学，在历练中坚守本心与道义。", 6, "anime_calendar", "https://bgm.tv/subject/404804"),
        CuratedEntry("怪兽8号", "7.7", "2024", "", "动漫", "日本", "清洁队员日比野卡夫卡意外获得怪兽化能力，立志与昔日同伴并肩防卫城市。", 6, "anime_calendar", "https://bgm.tv/subject/394621"),
    ),
    7: (
        CuratedEntry("海贼王", "9.0", "2024", "", "动漫", "日本", "草帽海贼团航行至未来岛蛋头岛，围绕贝加庞克研究所展开新篇章。", 7, "anime_calendar", "https://bgm.tv/subject/975"),
        CuratedEntry("我独自升级", "8.2", "2024", "", "动漫", "日本", "低阶猎人程肖宇在双重地下城经历试炼后获得成长任务，逐步提升实力守护家人。", 7, "anime_calendar", "https://bgm.tv/subject/390980"),
        CuratedEntry("沧元图", "8.5", "2024", "", "动漫", "中国大陆", "东宁府少年孟川勤修刀法，加入元初山抵御妖族侵袭。", 7, "anime_calendar", "https://bgm.tv/subject/398951"),
        CuratedEntry("吹响悠风号 第三季", "8.8", "2024", "", "动漫", "日本", "升入高三的黄前久美子担任北宇治吹奏乐部部长，带领社团向全国金奖发起挑战。", 7, "anime_calendar", "https://bgm.tv/subject/283643"),
    ),
}

_OFFLINE_VERTICAL_SEEDS: dict[str, tuple[CuratedEntry, ...]] = {
    "documentary": (
        CuratedEntry("地球脉动 第三季", "9.7", "2023", "", "纪录片", "英国", "大卫·爱登堡配音解说，记录陆地、海洋与极地生态系统中野生动物的生存迁徙。", 0, "documentary", "https://movie.douban.com/subject/35633650/"),
        CuratedEntry("河西走廊", "9.7", "2015", "", "纪录片", "中国大陆", "以河西走廊为地理线索，梳理自汉代以来丝绸之路沿线的历史事件与文化交流。", 0, "documentary", "https://movie.douban.com/subject/26322774/"),
        CuratedEntry("蓝色星球2", "9.8", "2017", "", "纪录片", "英国", "摄制组深入各大洋浅海珊瑚礁与深海海沟，记录海洋生物群落与环境变化。", 0, "documentary", "https://movie.douban.com/subject/26979545/"),
        CuratedEntry("我在故宫修文物", "9.4", "2016", "", "纪录片", "中国大陆", "跟拍故宫博物院钟表、陶瓷、书画与木器修复组的日常修复流程与师徒传承。", 0, "documentary", "https://movie.douban.com/subject/26703457/"),
        CuratedEntry("航拍中国", "9.2", "2022", "", "纪录片", "中国大陆", "采用空中摄影视角呈现中国各省区自然地貌、四季风光与城乡建设。", 0, "documentary", "https://movie.douban.com/subject/26964709/"),
        CuratedEntry("人生一串", "9.0", "2018", "", "纪录片", "中国大陆", "走访多地夜间烧烤摊档，记录地方食材风味与摊主食客的日常故事。", 0, "documentary", "https://movie.douban.com/subject/27103757/"),
        CuratedEntry("克拉克森的农场 第三季", "9.5", "2024", "", "纪录片", "英国", "杰里米·克拉克森与农场伙伴应对天气波动与经营难题，尝试林地畜牧与农副产品加工。", 0, "documentary", "https://movie.douban.com/subject/36140212/"),
        CuratedEntry("徒手攀岩", "8.9", "2018", "", "纪录片", "美国", "记录攀岩运动家亚历克斯·霍诺德无保护攀登约塞米蒂国家公园酋长岩的备战与实况。", 0, "documentary", "https://movie.douban.com/subject/30167509/"),
    ),
    "variety": (
        CuratedEntry("喜人奇妙夜", "8.4", "2024", "", "综艺", "中国大陆", "多组青年喜剧创作者围绕职场、生活与文学题材编排素描喜剧作品同台竞演。", 0, "variety", "https://movie.douban.com/subject/36863578/"),
        CuratedEntry("快乐再出发", "9.6", "2022", "", "综艺", "中国大陆", "六位音乐好友结伴前往海岛与乡村旅行采风，在简朴旅途中合奏创作。", 0, "variety", "https://movie.douban.com/subject/35927084/"),
        CuratedEntry("花儿与少年·丝路季", "9.3", "2023", "", "综艺", "中国大陆", "嘉宾团沿丝路节点走访沙特阿拉伯、克罗地亚与冰岛，了解当地民生与基础设施项目。", 0, "variety", "https://movie.douban.com/subject/36358130/"),
        CuratedEntry("声生不息·港乐季", "8.6", "2022", "", "综艺", "中国大陆", "两地歌手合作改编演绎粤语流行金曲，回顾香港流行音乐发展脉络。", 0, "variety", "https://movie.douban.com/subject/35524087/"),
        CuratedEntry("大侦探 第九季", "8.5", "2024", "", "综艺", "中国大陆", "嘉宾在实景搭建的场景中搜集证据线索、梳理人物时间线并完成推理。", 0, "variety", "https://movie.douban.com/subject/36629431/"),
        CuratedEntry("歌手2024", "8.0", "2024", "", "综艺", "中国大陆", "中外歌手采用现场乐队伴奏与直播形式登台演唱，呈现多元音乐风格。", 0, "variety", "https://movie.douban.com/subject/36629418/"),
        CuratedEntry("泰勒·斯威夫特：时代巡回演唱会", "9.2", "2023", "", "演唱会", "美国", "完整记录体育场巡回演唱会现场曲目编排、舞台舞美与乐队演出。", 0, "variety", "https://movie.douban.com/subject/36547056/"),
        CuratedEntry("种地吧 第二季", "9.0", "2024", "", "综艺", "中国大陆", "十位青年在杭州后陡门农田参与播种、灌溉、收割与农庄日常运营。", 0, "variety", "https://movie.douban.com/subject/36500966/"),
    ),
    "sports": (
        CuratedEntry("最后之舞", "9.7", "2020", "", "体育", "美国", "结合珍贵跟拍影像回顾迈克尔·乔丹与芝加哥公牛队九十年代夺冠历程。", 0, "sports", "https://movie.douban.com/subject/30221759/"),
        CuratedEntry("欧洲冠军联赛 焦点赛事集锦", "9.1", "2025", "", "体育", "欧洲", "欧冠联赛淘汰赛与决赛关键场次进球集锦及技战术复盘。", 0, "sports", "https://movie.douban.com/subject/35073886/"),
        CuratedEntry("排球少年！！垃圾场决战", "8.3", "2024", "", "体育", "日本", "全国高中排球春高赛场，乌野高中与音驹高中迎来正式比赛对决。", 0, "sports", "https://movie.douban.com/subject/36057193/"),
        CuratedEntry("灌篮高手", "8.9", "2022", "", "体育", "日本", "湘北高中篮球队在全国大赛挑战卫冕冠军山王工业，宫城良田与队友全力拼搏到终场。", 0, "sports", "https://movie.douban.com/subject/35315950/"),
        CuratedEntry("斯诺克世锦赛 经典对局回放", "8.7", "2025", "", "体育", "英国", "克鲁斯堡剧院斯诺克世锦赛正赛长局制经典单杆破百与决胜局实录。", 0, "sports", "https://movie.douban.com/subject/36339821/"),
        CuratedEntry("一级方程式：疾速争胜 第六季", "8.6", "2024", "", "体育", "英国", "深入一级方程式各支车队维修区，记录赛季分站赛策略部署与车手竞争。", 0, "sports", "https://movie.douban.com/subject/36753259/"),
        CuratedEntry("乒乓球 WTT 大满贯赛事集锦", "9.0", "2025", "", "体育", "国际", "世界乒联大满贯男女单打及双打半决赛、决赛多拍攻防回放。", 0, "sports", "https://movie.douban.com/subject/36810412/"),
        CuratedEntry("英超联赛 赛季焦点战与十佳球", "8.9", "2025", "", "体育", "英国", "英格兰足球超级联赛争冠关键轮次比赛录像与赛季精彩配合盘点。", 0, "sports", "https://movie.douban.com/subject/36421590/"),
    ),
    "short_drama": (
        CuratedEntry("古相思曲", "8.6", "2023", "", "短剧", "中国大陆", "历史作者沈不言意外回到古代，与身处逆向时间线中的陆鸢在多次重逢中解开史书谜团。", 0, "short_drama", "https://movie.douban.com/subject/36025792/"),
        CuratedEntry("逃出大英博物馆", "8.2", "2023", "", "短剧", "中国大陆", "化作人形的中华缠枝纹薄胎玉壶在海外偶遇记者张永安，托付家书踏上归乡旅途。", 0, "short_drama", "https://movie.douban.com/subject/36522495/"),
        CuratedEntry("执笔", "7.8", "2024", "", "短剧", "中国大陆", "相府嫡女苏云绮察觉自身命运受话本设定摆布，决定自主选择人生道路。", 0, "short_drama", "https://movie.douban.com/subject/36818661/"),
        CuratedEntry("风月变", "7.6", "2023", "", "短剧", "中国大陆", "花陵城指挥使凌长风与妻子唐千月在除夕夜变故后携手查明蝶奴案始末。", 0, "short_drama", "https://movie.douban.com/subject/36176359/"),
        CuratedEntry("虚颜", "7.5", "2022", "", "短剧", "中国大陆", "民间画师十七被迫与相府小姐换颜，在与将军萧寒声的相处中查清旧事。", 0, "short_drama", "https://movie.douban.com/subject/35919528/"),
        CuratedEntry("我在八零年代当后妈", "7.4", "2024", "", "短剧", "中国大陆", "女大学生司念回到八十年代经营卤味生意，照顾继子女并改善家庭生活。", 0, "short_drama", "https://movie.douban.com/subject/36779215/"),
        CuratedEntry("招惹", "7.4", "2023", "", "短剧", "中国大陆", "二十年代上海滩歌女姜罂步入永升船运杜家，与杜寻羽联手揭开陈年冤情。", 0, "short_drama", "https://movie.douban.com/subject/36154297/"),
        CuratedEntry("念念无明", "7.3", "2022", "", "短剧", "中国大陆", "丝绸庄掌柜司小念与郎中晏无明成婚后各自隐瞒暗卫身份，在任务中屡次相遇。", 0, "short_drama", "https://movie.douban.com/subject/35680015/"),
    ),
}

# Fast prebuilt O(1) title -> rating / metadata index (exact normalized + stripped-season base titles)
_TRAILING_SEASON_UNIT = (
    r"(?:"
    r"[\s·\-:：]*第\s*[一二三四五六七八九十百零两\d]{1,3}\s*[季部期弹辑]"
    r"|[\s·\-:：]*(?:最终季|完结季|完结篇|终章|特别篇|番外篇)"
    r"|[\s·\-:：]*全\s*\d{1,3}\s*[集话話期]"
    r"|[\s·\-:：]*season\s*\d{1,2}"
    r"|[\s·\-:：]*part\s*\d{1,2}"
    r"|(?:[\s·\-:：]+|(?<=[\u4e00-\u9fff]))s0?\d{1,2}"
    r"|[\s·\-:：]+(?:II|III|IV|V|VI)"
    r")"
)
_TRAILING_SEASON_RE = re.compile(rf"(?:{_TRAILING_SEASON_UNIT})+[\s·\-:：]*$", re.IGNORECASE)
_CN_SEASON_UNITS = frozenset("季部期弹辑")
_CN_SEASON_NUM_CHARS = frozenset("一二三四五六七八九十百零两0123456789 ")
_SEASON_TAIL_CHARS = frozenset("季部期弹辑篇章集话話0123456789IVXivx")
_FAST_NOISE_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ语字减整高清光盘载云克里雷"
)
_NEEDS_HEAVY_NORM_RE = re.compile(
    r"[^\w\u4e00-\u9fff]|HD|BD|1080p|2160p|4K|720p|TC|TS|国语|粤语|中字|双语|未删减|完整版|高清|蓝光|百度|夸克|阿里|迅雷|网盘|下载",
    re.IGNORECASE,
)
_RATING_INDEX_LOCK = threading.RLock()
_RATING_INDEX: dict[str, str] = {}
_CURATED_META_INDEX: dict[str, CuratedEntry] = {}
_EXACT_RATING_KEYS: set[str] = set()
_RATING_LOOKUP_CACHE: dict[str, str] = {}
_MAX_RATING_LOOKUP_CACHE = 4096
_RATING_INDEX_VERSION: int = 0


def _is_host_or_sub(host: str, domain: str) -> bool:
    h = host.strip().lower().rstrip(".")
    d = domain.strip().lower().rstrip(".")
    return bool(h and d and (h == d or h.endswith("." + d)))


def is_douban_domain(url: str) -> bool:
    """Return True strictly when `url`'s parsed hostname belongs to douban.com or doubanio.com."""
    sp = urlsplit(str(url or "").strip())
    if sp.scheme.lower() not in ("http", "https"):
        return False
    host = (sp.hostname or "").lower()
    return _is_host_or_sub(host, "douban.com") or _is_host_or_sub(host, "doubanio.com")


def is_bangumi_domain(url: str) -> bool:
    """Return True strictly when `url`'s parsed hostname belongs to bgm.tv, bangumi.tv, or chii.in."""
    sp = urlsplit(str(url or "").strip())
    if sp.scheme.lower() not in ("http", "https"):
        return False
    host = (sp.hostname or "").lower()
    return (
        _is_host_or_sub(host, "bgm.tv")
        or _is_host_or_sub(host, "bangumi.tv")
        or _is_host_or_sub(host, "chii.in")
    )


def curated_request_headers(url: str) -> dict[str, str]:
    """Build host-scoped HTTP headers for curated JSON API requests without leaking Referer across domains."""
    sp = urlsplit(str(url or "").strip())
    host = (sp.hostname or "").lower()
    path = sp.path or ""
    if host == "m.douban.com":
        ref = "https://m.douban.com/tv/" if "/tv" in path else "https://m.douban.com/movie/"
        return {
            "User-Agent": _UA_MOBILE,
            "Accept": "application/json, text/plain, */*",
            "Referer": ref,
        }
    headers: dict[str, str] = {
        "User-Agent": _UA_DESKTOP,
        "Accept": "application/json, text/plain, */*",
    }
    if _is_host_or_sub(host, "douban.com"):
        if "/chart/" in path:
            headers["Referer"] = "https://movie.douban.com/chart"
        elif "new_search_subjects" in path:
            headers["Referer"] = "https://movie.douban.com/tag/"
        else:
            headers["Referer"] = "https://movie.douban.com/explore"
    elif _is_host_or_sub(host, "doubanio.com"):
        headers["Referer"] = "https://movie.douban.com/"
    elif is_bangumi_domain(url):
        headers["Referer"] = "https://bgm.tv/"
    return headers


def curated_cover_headers(url: str) -> dict[str, str]:
    """Build host-scoped HTTP headers for cover/poster image downloads (matches page_cinema boundary rules)."""
    headers: dict[str, str] = {
        "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
    }
    sp = urlsplit(str(url or "").strip())
    if sp.scheme.lower() not in ("http", "https"):
        return headers
    host = (sp.hostname or "").lower()
    if _is_host_or_sub(host, "douban.com") or _is_host_or_sub(host, "doubanio.com"):
        headers["Referer"] = "https://movie.douban.com/"
    elif is_bangumi_domain(url):
        headers["Referer"] = "https://bgm.tv/"
    elif _is_host_or_sub(host, "rrdynb.com"):
        headers["Referer"] = "https://www.rrdynb.com/"
    return headers


def normalize_curated_cover_url(url: str) -> str:
    """Sanitize upstream cover URLs: drop generic placeholders, reject non-HTTP schemes, upgrade known CDNs to HTTPS."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    if raw.startswith("//"):
        raw = "https:" + raw
    sp = urlsplit(raw)
    scheme = sp.scheme.lower()
    if scheme not in ("http", "https") or not sp.hostname:
        return ""
    low = raw.lower()
    if any(marker in low for marker in _PLACEHOLDER_POSTER_MARKERS):
        return ""
    host = sp.hostname.lower()
    if scheme == "http" and (
        _is_host_or_sub(host, "bgm.tv")
        or _is_host_or_sub(host, "bangumi.tv")
        or _is_host_or_sub(host, "doubanio.com")
        or _is_host_or_sub(host, "douban.com")
    ):
        raw = "https://" + raw[len("http://") :]
    return raw


def strip_season_suffix(title: str) -> str:
    """Strip trailing season/part markers (e.g. '三体 第一季' -> '三体', '绝命毒师 第五季' -> '绝命毒师')."""
    s = title.strip() if isinstance(title, str) else str(title or "").strip()
    n = len(s)
    if n < 3 or s[-1] not in _SEASON_TAIL_CHARS:
        return s
    # O(1) zero-regex fast path for common Chinese "第X季/部/期/弹/辑" suffixes
    if s[-1] in _CN_SEASON_UNITS:
        pos = s.rfind("第", max(0, n - 7), n - 1)
        if pos >= 2:
            mid = s[pos + 1 : n - 1]
            if mid and _CN_SEASON_NUM_CHARS.issuperset(mid):
                cand = s[:pos].rstrip(" ·-_()（）[]【】:：")
                if len(cand) >= 2:
                    return cand
    stripped = _TRAILING_SEASON_RE.sub("", s)
    if stripped is s or stripped == s:
        return s
    cand = stripped.strip(" ·-_()（）[]【】:：")
    return cand if len(cand) >= 2 else s


def _fast_normalize_title(raw: str) -> str:
    """Equivalent to normalize_cinema_title(raw), avoiding multi-regex overhead on clean titles."""
    if not raw:
        return ""
    compact = raw.replace(" ", "") if " " in raw else raw
    if compact.isalnum() and _FAST_NOISE_CHARS.isdisjoint(compact):
        return fold_trad_to_simp(compact)
    if _NEEDS_HEAVY_NORM_RE.search(compact) is None:
        return fold_trad_to_simp(compact).lower()
    return normalize_cinema_title(raw)


def get_rating_index_version() -> int:
    """Return monotonic version counter incremented whenever _RATING_INDEX changes."""
    return _RATING_INDEX_VERSION


def _index_entry_locked(entry: CuratedEntry) -> bool:
    if not (entry.rating and entry.title):
        return False
    raw = entry.title.strip()
    if not raw:
        return False
    rating = entry.rating
    changed = False
    norm = _fast_normalize_title(raw)
    low = raw.lower()

    for ek in (raw, low, norm):
        if not ek:
            continue
        if _RATING_INDEX.get(ek) != rating or _CURATED_META_INDEX.get(ek) != entry:
            changed = True
        _RATING_INDEX[ek] = rating
        _CURATED_META_INDEX[ek] = entry
        _EXACT_RATING_KEYS.add(ek)

    base_raw = strip_season_suffix(raw)
    base_from_norm = strip_season_suffix(norm) if norm else ""
    base_norm = _fast_normalize_title(base_raw) if (base_raw and base_raw != raw) else ""
    for bk in (base_raw, base_raw.lower() if base_raw else "", base_norm, base_from_norm):
        if len(bk) < 2 or bk in _EXACT_RATING_KEYS:
            continue
        if bk not in _RATING_INDEX:
            _RATING_INDEX[bk] = rating
            changed = True
        if bk not in _CURATED_META_INDEX:
            _CURATED_META_INDEX[bk] = entry
            changed = True
    return changed


def _rebuild_seed_rating_index() -> None:
    global _RATING_INDEX_VERSION, _RATING_LOOKUP_CACHE
    with _RATING_INDEX_LOCK:
        _RATING_INDEX.clear()
        _CURATED_META_INDEX.clear()
        _EXACT_RATING_KEYS.clear()
        for entries in _OFFLINE_DOUBAN_SEEDS.values():
            for e in entries:
                _index_entry_locked(e)
        for entries in _OFFLINE_BANGUMI_CALENDAR.values():
            for e in entries:
                _index_entry_locked(e)
        for entries in _OFFLINE_VERTICAL_SEEDS.values():
            for e in entries:
                _index_entry_locked(e)
        _RATING_INDEX_VERSION += 1
        _RATING_LOOKUP_CACHE = {}


def reset_curated_runtime_state() -> None:
    """Clear in-memory curated caches and endpoint cooldowns (primarily for deterministic testing)."""
    with _COOLDOWN_LOCK:
        _ENDPOINT_COOLDOWN.clear()
    with _DISK_CACHE_LOCK:
        _MEM_DISK_CACHE.clear()
    with _MACCMS_CAT_CACHE_LOCK:
        _MACCMS_CAT_CACHE.clear()
    _rebuild_seed_rating_index()


def _index_entry(entry: CuratedEntry) -> None:
    global _RATING_INDEX_VERSION, _RATING_LOOKUP_CACHE
    if not (entry.rating and entry.title):
        return
    with _RATING_INDEX_LOCK:
        if _index_entry_locked(entry):
            _RATING_INDEX_VERSION += 1
            _RATING_LOOKUP_CACHE = {}


def _ensure_seed_index() -> None:
    if _RATING_INDEX:
        return
    _rebuild_seed_rating_index()


def extract_rating_from_text(text: str) -> str:
    """Extract a formatted rating (e.g. '8.9') from remarks/tags like '豆瓣 8.9' or '★ 9.1'."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    m = _STRICT_RATING_RE.search(raw)
    if m:
        try:
            val = float(m.group(1))
            if 1.0 <= val <= 10.0:
                return f"{val:.1f}"
        except ValueError:
            pass
    return ""


def _lookup_in_prebuilt_map(title: str, mapping: dict[str, Any]) -> Any:
    """O(1) dictionary lookup across raw, season-stripped, and normalized keys (zero O(N) scan)."""
    raw = title.strip() if isinstance(title, str) else str(title or "").strip()
    if not raw:
        return None
    hit = mapping.get(raw)
    if hit is not None:
        return hit
    stripped = strip_season_suffix(raw)
    if stripped != raw:
        hit = mapping.get(stripped)
        if hit is not None:
            return hit
    compact = raw.replace(" ", "") if " " in raw else raw
    if compact != raw:
        hit = mapping.get(compact)
        if hit is not None:
            return hit
    # Fast C-only path for clean CJK/numeric titles (zero regex on cold misses!)
    if compact.isalnum() and _FAST_NOISE_CHARS.isdisjoint(compact):
        if stripped != raw:
            tf = fold_trad_to_simp(stripped)
            if tf != stripped:
                hit = mapping.get(tf)
                if hit is not None:
                    return hit
        tc = fold_trad_to_simp(compact)
        if tc != compact:
            hit = mapping.get(tc)
            if hit is not None:
                return hit
            if stripped == raw:
                base = strip_season_suffix(tc)
                if base != tc and len(base) >= 2:
                    hit = mapping.get(base)
                    if hit is not None:
                        return hit
        return None
    norm = _fast_normalize_title(raw)
    if norm and norm != raw and norm != compact:
        hit = mapping.get(norm)
        if hit is not None:
            return hit
    if norm:
        base = strip_season_suffix(norm)
        if base != norm and len(base) >= 2:
            hit = mapping.get(base)
            if hit is not None:
                return hit
    if stripped != raw:
        norm_stripped = _fast_normalize_title(stripped)
        if norm_stripped and norm_stripped != stripped:
            hit = mapping.get(norm_stripped)
            if hit is not None:
                return hit
    return None


def lookup_curated_rating(title: str) -> str:
    """O(1) lookup of a Douban/Bangumi rating from the prebuilt curated & seed index."""
    if not title:
        return ""
    idx = _RATING_INDEX
    if not idx:
        _rebuild_seed_rating_index()
        idx = _RATING_INDEX
    if isinstance(title, str):
        hit = idx.get(title)
        if hit is not None:
            return hit
        cache = _RATING_LOOKUP_CACHE
        cached = cache.get(title)
        if cached is not None:
            return cached
        ver = _RATING_INDEX_VERSION
        res = _lookup_in_prebuilt_map(title, idx) or ""
        if _RATING_INDEX_VERSION == ver:
            if len(cache) >= _MAX_RATING_LOOKUP_CACHE:
                cache.clear()
            cache[title] = res
        return res
    return _lookup_in_prebuilt_map(str(title), idx) or ""


def lookup_curated_metadata(title: str) -> CuratedEntry | None:
    """O(1) lookup of full curated entry metadata (exact or stripped-season title)."""
    if not title:
        return None
    meta = _CURATED_META_INDEX
    if not meta:
        _rebuild_seed_rating_index()
        meta = _CURATED_META_INDEX
    if isinstance(title, str):
        hit = meta.get(title)
        if hit is not None:
            return hit
    return _lookup_in_prebuilt_map(title, meta)


# Prebuild module-level O(1) rating & metadata index eagerly at import time
_rebuild_seed_rating_index()


def _cache_path(base_dir: Path | None = None) -> Path:
    d = Path(base_dir) if base_dir is not None else app_dir()
    return d / CURATED_CACHE_FILENAME


def _read_disk_cache_readonly(base_dir: Path | None = None) -> dict[str, Any]:
    """Fast zero-copy warm cache read for hot paths (<5ms); callers MUST NOT mutate the returned dict."""
    fp = _cache_path(base_dir)
    key = str(fp)
    try:
        st = fp.stat()
    except OSError:
        with _DISK_CACHE_LOCK:
            _MEM_DISK_CACHE.pop(key, None)
        return {}
    with _DISK_CACHE_LOCK:
        mem = _MEM_DISK_CACHE.get(key)
        if mem is not None and mem[0] == st.st_mtime_ns and mem[1] == st.st_size:
            return mem[2]
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        with _DISK_CACHE_LOCK:
            _MEM_DISK_CACHE[key] = (st.st_mtime_ns, st.st_size, data)
        return data
    except Exception:
        return {}


def _read_disk_cache(base_dir: Path | None = None) -> dict[str, Any]:
    data = _read_disk_cache_readonly(base_dir)
    if not data:
        return {}
    return json.loads(json.dumps(data, ensure_ascii=False))


def _write_disk_cache(payload: dict[str, Any], base_dir: Path | None = None) -> None:
    fp = _cache_path(base_dir)
    key = str(fp)
    try:
        with _DISK_CACHE_LOCK:
            fp.parent.mkdir(parents=True, exist_ok=True)
            # Merge top-level sections with latest on-disk state so concurrent feed writers don't clobber each other
            merged: dict[str, Any] = {}
            if fp.is_file():
                try:
                    existing = json.loads(fp.read_text(encoding="utf-8"))
                    if isinstance(existing, dict):
                        merged.update(existing)
                except Exception:
                    pass
            for sec_k, sec_v in payload.items():
                if sec_k in ("feeds", "maccms_verticals") and isinstance(sec_v, dict) and isinstance(merged.get(sec_k), dict):
                    comb = dict(merged[sec_k])
                    comb.update(sec_v)
                    merged[sec_k] = comb
                else:
                    merged[sec_k] = sec_v
            tmp = fp.with_suffix(f".{threading.get_ident()}.json.tmp")
            raw_txt = json.dumps(merged, ensure_ascii=False, indent=2)
            try:
                tmp.write_text(raw_txt, encoding="utf-8")
                durable._replace(
                    tmp,
                    fp,
                    retries=durable.BACKGROUND_RETRIES,
                    max_wait=durable.BACKGROUND_MAX_WAIT,
                )
                tmp = None
            finally:
                if tmp is not None:
                    try:
                        tmp.unlink(missing_ok=True)
                    except OSError:
                        pass
            st = fp.stat()
            _MEM_DISK_CACHE[key] = (st.st_mtime_ns, st.st_size, merged)
    except Exception:
        pass


def _entry_from_dict(d: dict[str, Any]) -> CuratedEntry | None:
    if not isinstance(d, dict):
        return None
    title = str(d.get("title") or "").strip()
    if not title:
        return None
    entry = CuratedEntry(
        title=title,
        rating=str(d.get("rating") or "").strip(),
        year=str(d.get("year") or "").strip(),
        poster_url=normalize_curated_cover_url(str(d.get("poster_url") or "")),
        category=str(d.get("category") or "").strip(),
        area=str(d.get("area") or "").strip(),
        summary=str(d.get("summary") or "").strip(),
        weekday=int(d.get("weekday") or 0),
        feed_key=str(d.get("feed_key") or "").strip(),
        detail_url=str(d.get("detail_url") or "").strip(),
    )
    _index_entry(entry)
    return entry


def _serialize_cinema_item_compact(it: CinemaItem) -> dict[str, Any]:
    return {
        "key": it.key,
        "title": it.title,
        "source_id": it.source_id,
        "source_name": it.source_name,
        "vod_id": it.vod_id,
        "poster_url": it.poster_url,
        "year": it.year,
        "area": it.area,
        "category": it.category,
        "remarks": it.remarks,
        "summary": it.summary,
        "detail_url": it.detail_url,
        "routes": [
            {
                "name": r.name,
                "source_id": r.source_id,
                "source_name": r.source_name,
                "quality": r.quality,
                "latency_ms": r.latency_ms,
                "episodes": [[ep.name, ep.url] for ep in r.episodes[:120]],
            }
            for r in it.routes[:8]
        ],
    }


def _deserialize_cinema_item_compact(d: dict[str, Any]) -> CinemaItem | None:
    if not isinstance(d, dict):
        return None
    title = str(d.get("title") or "").strip()
    if not title:
        return None
    routes: list[PlayRoute] = []
    for rd in d.get("routes") or ():
        if not isinstance(rd, dict):
            continue
        eps = tuple(
            PlayEpisode(name=str(ep[0]), url=str(ep[1]), index=idx)
            for idx, ep in enumerate(rd.get("episodes") or ())
            if isinstance(ep, (list, tuple)) and len(ep) == 2 and str(ep[1]).strip()
        )
        if eps:
            routes.append(
                PlayRoute(
                    name=str(rd.get("name") or ""),
                    source_id=str(rd.get("source_id") or ""),
                    source_name=str(rd.get("source_name") or ""),
                    episodes=eps,
                    is_direct_stream=True,
                    quality=str(rd.get("quality") or ""),
                    latency_ms=int(rd.get("latency_ms") or 0),
                )
            )
    return CinemaItem(
        key=str(d.get("key") or make_item_key(title, str(d.get("year") or ""))),
        title=title,
        source_id=str(d.get("source_id") or ""),
        source_name=str(d.get("source_name") or ""),
        vod_id=str(d.get("vod_id") or ""),
        poster_url=normalize_curated_cover_url(str(d.get("poster_url") or "")),
        year=str(d.get("year") or ""),
        area=str(d.get("area") or ""),
        category=str(d.get("category") or "影视"),
        remarks=str(d.get("remarks") or ""),
        summary=str(d.get("summary") or ""),
        detail_url=str(d.get("detail_url") or ""),
        routes=tuple(routes),
    )


def _close_curated_session_quietly(sess: Any) -> None:
    try:
        sess.close()
    except Exception:  # noqa: BLE001
        pass


def close_curated_http_pools() -> int:
    """Close and clear all pooled curated HTTP sessions (also registered via atexit)."""
    with _CURATED_HTTP_POOL_LOCK:
        sessions = list(_CURATED_HTTP_POOLS.values())
        _CURATED_HTTP_POOLS.clear()
    for sess in sessions:
        _close_curated_session_quietly(sess)
    return len(sessions)


atexit.register(close_curated_http_pools)


def _get_curated_session(proxy: str | None = None) -> requests.Session:
    """Return a bounded LRU connection-pooled Session per proxy string (max 8 entries)."""
    key = str(proxy or "").strip()
    evicted: list[requests.Session] = []
    with _CURATED_HTTP_POOL_LOCK:
        sess = _CURATED_HTTP_POOLS.get(key)
        if sess is not None:
            _CURATED_HTTP_POOLS.move_to_end(key)
            return sess
        sess = requests.Session()
        sess.trust_env = False
        adapter = HTTPAdapter(pool_connections=24, pool_maxsize=48)
        sess.mount("http://", adapter)
        sess.mount("https://", adapter)
        if key:
            sess.proxies = {"http": key, "https": key}
        _CURATED_HTTP_POOLS[key] = sess
        while len(_CURATED_HTTP_POOLS) > _MAX_CURATED_HTTP_POOLS:
            _, old_sess = _CURATED_HTTP_POOLS.popitem(last=False)
            evicted.append(old_sess)
    for old_sess in evicted:
        _close_curated_session_quietly(old_sess)
    return sess


def _inflight_lock(base_dir: Path | None, slot: str) -> threading.Lock:
    lk_key = f"{_cache_path(base_dir)}::{slot}"
    with _INFLIGHT_GUARD:
        lk = _INFLIGHT_LOCKS.get(lk_key)
        if lk is None:
            lk = threading.Lock()
            _INFLIGHT_LOCKS[lk_key] = lk
        return lk


def _endpoint_key(url: str) -> str:
    sp = urlsplit(str(url or "").strip())
    return f"{sp.scheme.lower()}://{(sp.hostname or '').lower()}{sp.path}"


def _is_endpoint_cooled_down(url: str) -> bool:
    ek = _endpoint_key(url)
    now = time.monotonic()
    with _COOLDOWN_LOCK:
        until = _ENDPOINT_COOLDOWN.get(ek, 0.0)
        if until <= 0.0:
            return False
        if now >= until:
            _ENDPOINT_COOLDOWN.pop(ek, None)
            return False
        return True


def _mark_endpoint_failure(url: str, *, cooldown_sec: float = _ENDPOINT_COOLDOWN_SEC) -> None:
    ek = _endpoint_key(url)
    if not ek or ek == "://":
        return
    with _COOLDOWN_LOCK:
        _ENDPOINT_COOLDOWN[ek] = time.monotonic() + max(5.0, float(cooldown_sec))


def _clear_endpoint_failure(url: str) -> None:
    ek = _endpoint_key(url)
    with _COOLDOWN_LOCK:
        _ENDPOINT_COOLDOWN.pop(ek, None)


def _default_json_fetcher(url: str, timeout: float | tuple[float, float] = CURATED_READ_TIMEOUT_SEC, proxy: str | None = None) -> Any:
    from .cinema_sources import validate_cinema_endpoint

    ok, _why = validate_cinema_endpoint(url)
    if not ok:
        return None
    sess = _get_curated_session(proxy)
    hdrs = curated_request_headers(url)
    if isinstance(timeout, (tuple, list)) and len(timeout) == 2:
        conn_to = max(0.2, min(CURATED_CONNECT_TIMEOUT_SEC, float(timeout[0] or CURATED_CONNECT_TIMEOUT_SEC)))
        read_to = max(0.2, min(CURATED_READ_TIMEOUT_SEC, float(timeout[1] or CURATED_READ_TIMEOUT_SEC)))
    else:
        total_to = max(0.2, float(timeout or CURATED_READ_TIMEOUT_SEC))
        conn_to = min(CURATED_CONNECT_TIMEOUT_SEC, max(0.2, total_to * 0.6))
        read_to = max(0.2, min(total_to, CURATED_READ_TIMEOUT_SEC))
    sem = _DOUBAN_CONCURRENCY_SEM if is_douban_domain(url) else None
    if sem is not None:
        sem.acquire()
    try:
        resp = sess.get(url, headers=hdrs, timeout=(conn_to, read_to))
        try:
            code = int(resp.status_code)
            if code == 200:
                _clear_endpoint_failure(url)
                return resp.json()
            if code in (403, 418, 429) or code >= 500:
                _mark_endpoint_failure(url)
        finally:
            resp.close()
    except Exception:
        _mark_endpoint_failure(url, cooldown_sec=60.0)
        return None
    finally:
        if sem is not None:
            sem.release()
    return None


def _is_pytest_offline(fetcher: FetcherFn | None) -> bool:
    return bool(os.environ.get("PYTEST_CURRENT_TEST")) and fetcher is None


def _format_template_url(tmpl: str, *, start: int, limit: int) -> str:
    if "{start}" in tmpl or "{limit}" in tmpl:
        return tmpl.format(start=start, limit=limit)
    out = re.sub(r"([?&](?:page_start|start))=\d+", rf"\g<1>={start}", tmpl)
    out = re.sub(r"([?&](?:page_limit|limit|count))=\d+", rf"\g<1>={limit}", out)
    return out


def _run_failover_chain(
    templates: Iterable[str],
    *,
    start: int,
    limit: int,
    timeout: float,
    proxy: str | None,
    fetcher: FetcherFn | None,
    parser: Callable[[Any], list[CuratedEntry]],
    bypass_cooldown: bool = False,
) -> list[CuratedEntry]:
    """Execute a multi-endpoint URL chain with fast failover on 403/418/5xx/empty payloads and bounded wall time."""
    tmpls = list(templates)
    if not tmpls:
        return []
    fn = fetcher or _default_json_fetcher
    use_cooldown = fetcher is None and not bypass_cooldown
    req_to = max(0.2, min(float(timeout or CURATED_POOL_DEADLINE_SEC), CURATED_POOL_DEADLINE_SEC))
    total_budget = req_to
    deadline = time.monotonic() + total_budget

    for idx, tmpl in enumerate(tmpls):
        url = _format_template_url(tmpl, start=start, limit=limit)
        if use_cooldown and _is_endpoint_cooled_down(url):
            continue
        rem = deadline - time.monotonic()
        if idx > 0 and rem <= 0.15:
            break
        per_call_to = min(req_to, CURATED_READ_TIMEOUT_SEC)
        if idx > 0:
            per_call_to = max(0.2, min(per_call_to, rem))
        try:
            data = fn(url, per_call_to, proxy)
        except Exception:
            if fetcher is None:
                _mark_endpoint_failure(url, cooldown_sec=60.0)
            data = None
        if data is None:
            continue
        parsed = parser(data)
        if parsed:
            return parsed
        if fetcher is None:
            # Endpoint returned 200 OK with empty items (e.g. deprecated Douban tag); cool it down briefly
            _mark_endpoint_failure(url, cooldown_sec=300.0)
    return []


def _format_valid_rating(raw_val: Any) -> str:
    if raw_val is None:
        return ""
    if isinstance(raw_val, (list, tuple)) and raw_val:
        raw_val = raw_val[0]
    s = str(raw_val).strip()
    if not s:
        return ""
    try:
        val = float(s)
        if 1.0 <= val <= 10.0:
            return f"{val:.1f}"
    except (TypeError, ValueError):
        pass
    return ""


def parse_douban_subjects_json(data: Any, feed_key: str) -> list[CuratedEntry]:
    """Parse Douban `/j/search_subjects` (`subjects`) or `/j/new_search_subjects` (`data`) JSON payload."""
    if not isinstance(data, dict):
        return []
    subjects = data.get("subjects")
    if not isinstance(subjects, list):
        subjects = data.get("data")
    if not isinstance(subjects, list):
        return []
    cat = _VERTICAL_CATEGORY_LABELS.get(feed_key, "剧集" if feed_key == "tv_hot" else "电影")
    out: list[CuratedEntry] = []
    for row in subjects:
        if not isinstance(row, dict):
            continue
        title = str(row.get("title") or "").strip()
        if not title:
            continue
        rating = _format_valid_rating(row.get("rate") or row.get("score"))
        sid = str(row.get("id") or "").strip()
        detail_url = str(row.get("url") or "").strip()
        if not detail_url and sid.isdigit():
            detail_url = f"https://movie.douban.com/subject/{sid}/"
        summary = str(row.get("summary") or "").strip()
        if not summary:
            dirs = [str(x).strip() for x in (row.get("directors") or ()) if str(x).strip()]
            casts = [str(x).strip() for x in (row.get("casts") or ()) if str(x).strip()]
            bits: list[str] = []
            if dirs:
                bits.append("导演：" + " / ".join(dirs[:2]))
            if casts:
                bits.append("主演：" + " / ".join(casts[:4]))
            summary = " · ".join(bits)[:260]
        entry = CuratedEntry(
            title=title,
            rating=rating,
            year=str(row.get("year") or "").strip(),
            poster_url=normalize_curated_cover_url(str(row.get("cover") or row.get("cover_url") or "")),
            category=cat,
            summary=summary,
            feed_key=feed_key,
            detail_url=detail_url,
        )
        _index_entry(entry)
        out.append(entry)
    return out


def _parse_douban_chart_list(data: list[Any], feed_key: str, *, default_category: str = "") -> list[CuratedEntry]:
    """Parse Douban `/j/chart/top_list` array payload into CuratedEntry objects."""
    cat = default_category or _VERTICAL_CATEGORY_LABELS.get(feed_key, "电影")
    out: list[CuratedEntry] = []
    for row in data:
        if not isinstance(row, dict):
            continue
        title = str(row.get("title") or "").strip()
        if not title:
            continue
        rating = _format_valid_rating(row.get("score") or row.get("rating"))
        rel = str(row.get("release_date") or row.get("year") or "").strip()
        year = rel[:4] if len(rel) >= 4 and rel[:4].isdigit() else ""
        regions = [str(x).strip() for x in (row.get("regions") or ()) if str(x).strip()]
        area = regions[0][:30] if regions else ""
        types = [str(x).strip() for x in (row.get("types") or ()) if str(x).strip()]
        actors = [str(x).strip() for x in (row.get("actors") or ()) if str(x).strip()]
        sum_bits: list[str] = []
        if regions:
            sum_bits.append(" ".join(regions[:2]))
        if types:
            sum_bits.append(" ".join(types[:3]))
        if actors:
            sum_bits.append(" ".join(actors[:4]))
        sid = str(row.get("id") or "").strip()
        detail_url = str(row.get("url") or "").strip()
        if not detail_url and sid.isdigit():
            detail_url = f"https://movie.douban.com/subject/{sid}/"
        entry = CuratedEntry(
            title=title,
            rating=rating,
            year=year,
            poster_url=normalize_curated_cover_url(str(row.get("cover_url") or row.get("cover") or "")),
            category=cat,
            area=area,
            summary=" / ".join(sum_bits)[:260],
            feed_key=feed_key,
            detail_url=detail_url,
        )
        _index_entry(entry)
        out.append(entry)
    return out


def _is_non_media_rexxar_card(row: dict[str, Any]) -> bool:
    """Return True for editorial chart/collection/doulist banner cards injected into Douban Rexxar feeds."""
    item_type = str(row.get("type") or "").strip().lower()
    if item_type and item_type not in {"movie", "tv", "show", "subject", "video"}:
        return True
    layout = str(row.get("layout") or "").strip().lower()
    if layout in {"subject_collection", "banner", "ad", "tags", "chart"}:
        return True
    uri = str(row.get("uri") or "").strip().lower()
    if "subject_collection/" in uri or "/doulist/" in uri:
        return True
    return False


def parse_douban_rexxar_json(data: Any, feed_key: str, *, default_category: str = "") -> list[CuratedEntry]:
    """Parse Douban Rexxar v2 (`items`/`subject_collection_items`), `/j/chart/top_list`, or `/j/*search_subjects`."""
    if isinstance(data, list):
        return _parse_douban_chart_list(data, feed_key, default_category=default_category)
    if not isinstance(data, dict):
        return []
    if isinstance(data.get("subjects"), list) or isinstance(data.get("data"), list):
        parsed_sub = parse_douban_subjects_json(data, feed_key)
        if default_category:
            return [replace(e, category=default_category) for e in parsed_sub]
        return parsed_sub
    raw_items = data.get("items")
    if not isinstance(raw_items, list):
        raw_items = data.get("subject_collection_items")
    if not isinstance(raw_items, list):
        return []
    cat = default_category or _VERTICAL_CATEGORY_LABELS.get(feed_key, "影视")
    out: list[CuratedEntry] = []
    for row in raw_items:
        if not isinstance(row, dict) or _is_non_media_rexxar_card(row):
            continue
        title = str(row.get("title") or "").strip()
        if not title:
            continue
        r_obj = row.get("rating")
        raw_val = r_obj.get("value") if isinstance(r_obj, dict) else r_obj
        rating = _format_valid_rating(raw_val)
        subtitle = str(row.get("card_subtitle") or "").strip()
        year = str(row.get("year") or "").strip()
        if not year and subtitle:
            ym = re.search(r"\b((?:19|20)\d{2})\b", subtitle)
            if ym:
                year = ym.group(1)
        area = ""
        if subtitle:
            parts = [p.strip() for p in subtitle.split("/") if p.strip()]
            if len(parts) >= 2 and re.fullmatch(r"(?:19|20)\d{2}", parts[0]):
                area = parts[1][:30]
        pic = row.get("pic")
        poster = ""
        if isinstance(pic, dict):
            poster = str(pic.get("large") or pic.get("normal") or "").strip()
        if not poster:
            cov = row.get("cover")
            poster = str(cov.get("url") if isinstance(cov, dict) else (cov or row.get("cover_url") or "")).strip()
        poster = normalize_curated_cover_url(poster)
        sid = str(row.get("id") or "").strip()
        detail_url = str(row.get("url") or "").strip()
        if not detail_url and sid.isdigit():
            detail_url = f"https://movie.douban.com/subject/{sid}/"
        entry = CuratedEntry(
            title=title,
            rating=rating,
            year=year,
            poster_url=poster,
            category=cat,
            area=area,
            summary=subtitle[:260],
            feed_key=feed_key,
            detail_url=detail_url,
        )
        _index_entry(entry)
        out.append(entry)
    return out


def parse_bangumi_calendar_json(data: Any) -> dict[int, list[CuratedEntry]]:
    """Parse Bangumi api.bgm.tv/calendar JSON into {weekday_1_to_7: [CuratedEntry, ...]}."""
    if not isinstance(data, list):
        return {}
    cal: dict[int, list[CuratedEntry]] = {d: [] for d in range(1, 8)}
    for day_obj in data:
        if not isinstance(day_obj, dict):
            continue
        wd_obj = day_obj.get("weekday") if isinstance(day_obj.get("weekday"), dict) else {}
        try:
            wd_id = int(wd_obj.get("id") or 0)
        except (TypeError, ValueError):
            wd_id = 0
        if not (1 <= wd_id <= 7):
            continue
        items = day_obj.get("items")
        if not isinstance(items, list):
            continue
        for row in items:
            if not isinstance(row, dict):
                continue
            title = str(row.get("name_cn") or row.get("name") or "").strip()
            if not title:
                continue
            r_obj = row.get("rating") if isinstance(row.get("rating"), dict) else {}
            rating = _format_valid_rating(r_obj.get("score"))
            imgs = row.get("images") if isinstance(row.get("images"), dict) else {}
            raw_poster = str(imgs.get("large") or imgs.get("common") or imgs.get("medium") or "").strip()
            poster = normalize_curated_cover_url(raw_poster)
            air_date = str(row.get("air_date") or "").strip()
            year = air_date[:4] if len(air_date) >= 4 and air_date[:4].isdigit() else ""
            summary = " ".join(str(row.get("summary") or "").split())[:260]
            detail_url = str(row.get("url") or "").strip()
            if detail_url.startswith("http://bgm.tv/"):
                detail_url = "https://" + detail_url[len("http://") :]
            entry = CuratedEntry(
                title=title,
                rating=rating,
                year=year,
                poster_url=poster,
                category="动漫",
                area="日本",
                summary=summary,
                weekday=wd_id,
                feed_key="anime_calendar",
                detail_url=detail_url,
            )
            _index_entry(entry)
            cal[wd_id].append(entry)
    return cal


def fetch_douban_feed(
    feed_key: str,
    *,
    page: int = 1,
    proxy: str | None = None,
    timeout: float = 5.0,
    fetcher: FetcherFn | None = None,
    base_dir: Path | None = None,
    force_refresh: bool = False,
) -> list[CuratedEntry]:
    """Fetch a Douban curated feed with 6h disk cache, multi-endpoint failover, pagination & offline seeds."""
    _ensure_seed_index()
    fk = str(feed_key or "movie_hot").strip()
    if fk not in DOUBAN_FEED_URLS:
        fk = "movie_hot"
    pg = max(1, int(page or 1))
    cache_key = fk if pg == 1 else f"{fk}:p{pg}"

    now = time.time()
    cache_ro = _read_disk_cache_readonly(base_dir)
    feeds_ro = cache_ro.get("feeds") if isinstance(cache_ro.get("feeds"), dict) else {}
    cached_entry = feeds_ro.get(cache_key)
    if (
        not force_refresh
        and isinstance(cached_entry, dict)
        and (now - float(cached_entry.get("ts") or 0.0)) < CURATED_CACHE_TTL_SEC
    ):
        raw_items = cached_entry.get("items")
        if isinstance(raw_items, list) and raw_items:
            parsed = [e for e in (_entry_from_dict(x) for x in raw_items) if e is not None]
            if parsed:
                return parsed

    if _is_pytest_offline(fetcher):
        return list(_OFFLINE_DOUBAN_SEEDS.get(fk, ())) if pg == 1 else []

    lk = _inflight_lock(base_dir, f"feed:{cache_key}") if (fetcher is None and not force_refresh) else None
    if lk is not None:
        lk.acquire()
    try:
        if lk is not None:
            cache_ro = _read_disk_cache_readonly(base_dir)
            feeds_ro = cache_ro.get("feeds") if isinstance(cache_ro.get("feeds"), dict) else {}
            cached_entry = feeds_ro.get(cache_key)
            if (
                isinstance(cached_entry, dict)
                and (time.time() - float(cached_entry.get("ts") or 0.0)) < CURATED_CACHE_TTL_SEC
                and isinstance(cached_entry.get("items"), list)
            ):
                rechecked = [e for e in (_entry_from_dict(x) for x in cached_entry["items"]) if e is not None]
                if rechecked:
                    return rechecked

        start = (pg - 1) * CURATED_PAGE_SIZE
        primary_url = DOUBAN_FEED_URLS[fk]
        chain: list[str] = [primary_url]
        for fb in DOUBAN_FEED_FALLBACK_URLS.get(fk, ()):
            if _format_template_url(fb, start=0, limit=CURATED_PAGE_SIZE) != _format_template_url(
                primary_url, start=0, limit=CURATED_PAGE_SIZE
            ):
                chain.append(fb)

        parsed = _run_failover_chain(
            chain,
            start=start,
            limit=CURATED_PAGE_SIZE,
            timeout=timeout,
            proxy=proxy,
            fetcher=fetcher,
            parser=lambda payload, key=fk: parse_douban_rexxar_json(payload, key),
            bypass_cooldown=force_refresh,
        )
        if parsed:
            _write_disk_cache(
                {"schema": 1, "feeds": {cache_key: {"ts": time.time(), "items": [asdict(e) for e in parsed]}}},
                base_dir,
            )
            return parsed
    finally:
        if lk is not None:
            lk.release()

    # Fallback to stale disk cache if present, then built-in offline seeds (page 1 only)
    if isinstance(cached_entry, dict) and isinstance(cached_entry.get("items"), list):
        stale = [e for e in (_entry_from_dict(x) for x in cached_entry["items"]) if e is not None]
        if stale:
            return stale
    return list(_OFFLINE_DOUBAN_SEEDS.get(fk, ())) if pg == 1 else []


def _fetch_douban_vertical_with_origin(
    vertical_id: str,
    *,
    page: int = 1,
    proxy: str | None = None,
    timeout: float = 5.0,
    fetcher: FetcherFn | None = None,
    base_dir: Path | None = None,
    force_refresh: bool = False,
) -> tuple[list[CuratedEntry], bool]:
    """Internal vertical helper returning `(entries, is_live_or_cached)`."""
    _ensure_seed_index()
    vid = str(vertical_id or "").strip().lower()
    templates = DOUBAN_REXXAR_VERTICAL_URLS.get(vid)
    if not templates:
        return [], False
    pg = max(1, int(page or 1))
    cache_key = f"vertical:{vid}:p{pg}"

    now = time.time()
    cache_ro = _read_disk_cache_readonly(base_dir)
    feeds_ro = cache_ro.get("feeds") if isinstance(cache_ro.get("feeds"), dict) else {}
    cached_entry = feeds_ro.get(cache_key)
    if (
        not force_refresh
        and isinstance(cached_entry, dict)
        and (now - float(cached_entry.get("ts") or 0.0)) < CURATED_CACHE_TTL_SEC
    ):
        raw_items = cached_entry.get("items")
        if isinstance(raw_items, list) and raw_items:
            parsed = [e for e in (_entry_from_dict(x) for x in raw_items) if e is not None]
            if parsed:
                return parsed, True

    if _is_pytest_offline(fetcher):
        seeds = list(_OFFLINE_VERTICAL_SEEDS.get(vid, ())) if pg == 1 else []
        return seeds, False

    start = (pg - 1) * CURATED_PAGE_SIZE
    cat_label = _VERTICAL_CATEGORY_LABELS.get(vid, "影视")
    parsed = _run_failover_chain(
        templates,
        start=start,
        limit=CURATED_PAGE_SIZE,
        timeout=timeout,
        proxy=proxy,
        fetcher=fetcher,
        parser=lambda payload, v=vid, cl=cat_label: parse_douban_rexxar_json(payload, v, default_category=cl),
        bypass_cooldown=force_refresh,
    )
    if parsed:
        _write_disk_cache(
            {"schema": 1, "feeds": {cache_key: {"ts": now, "items": [asdict(e) for e in parsed]}}},
            base_dir,
        )
        return parsed, True

    if isinstance(cached_entry, dict) and isinstance(cached_entry.get("items"), list):
        stale = [e for e in (_entry_from_dict(x) for x in cached_entry["items"]) if e is not None]
        if stale:
            return stale, True

    seeds = list(_OFFLINE_VERTICAL_SEEDS.get(vid, ())) if pg == 1 else []
    return seeds, False


def fetch_douban_vertical_feed(
    vertical_id: str,
    *,
    page: int = 1,
    proxy: str | None = None,
    timeout: float = 5.0,
    fetcher: FetcherFn | None = None,
    base_dir: Path | None = None,
    force_refresh: bool = False,
) -> list[CuratedEntry]:
    """Fetch Douban vertical tag feed for documentary/variety/sports/short_drama with 6h cache & seed fallback."""
    entries, _live = _fetch_douban_vertical_with_origin(
        vertical_id,
        page=page,
        proxy=proxy,
        timeout=timeout,
        fetcher=fetcher,
        base_dir=base_dir,
        force_refresh=force_refresh,
    )
    return entries


def _resolve_vertical_category_candidates(vertical_id: str, cats: list[CinemaCategory]) -> list[str]:
    """Return ordered MacCMS category IDs to try (leaf subcategories first, then generic vertical match)."""
    from .cinema_sources import match_vertical_provider_category

    candidates: list[str] = []
    for kw in _MACCMS_LEAF_CATEGORY_PREFS.get(vertical_id, ()):
        kl = kw.lower()
        # Exact leaf name match first, then substring match
        for c in cats:
            cname = str(c.name or "").strip().lower()
            if cname == kl and c.id and c.id not in candidates:
                candidates.append(c.id)
        for c in cats:
            cname = str(c.name or "").strip().lower()
            if kl in cname and c.id and c.id not in candidates:
                candidates.append(c.id)
    fallback_id = match_vertical_provider_category(vertical_id, cats)
    if fallback_id and fallback_id not in candidates:
        candidates.append(fallback_id)
    return candidates


def _clean_maccms_item_title(item: CinemaItem) -> CinemaItem:
    if "$" in item.title:
        parts = [p.strip() for p in item.title.split("$") if p.strip()]
        if parts:
            return replace(item, title=" · ".join(parts[:2]))
    return item


def fetch_maccms_vertical_items(
    vertical_id: str,
    *,
    page: int = 1,
    proxy: str | None = None,
    timeout: float = 4.5,
    sources: Iterable[Any] | None = None,
    fetcher: FetcherFn | None = None,
    base_dir: Path | None = None,
    force_refresh: bool = False,
    on_partial: Callable[..., None] | None = None,
) -> list[CinemaItem]:
    """Aggregate directly-playable vertical category items from Top-6 ``<1.0s`` Wave-1 MacCMS (JSON/XML) VOD sources."""
    if sources is None and _is_pytest_offline(fetcher):
        return []
    vid = str(vertical_id or "").strip().lower()
    if vid not in ("documentary", "variety", "sports", "short_drama"):
        return []

    pg = max(1, int(page or 1))
    mc_cache_key = f"{vid}:p{pg}"
    now_wall = time.time()
    if sources is None and not force_refresh:
        cache_ro = _read_disk_cache_readonly(base_dir)
        mc_sec = cache_ro.get("maccms_verticals") if isinstance(cache_ro.get("maccms_verticals"), dict) else {}
        cached_mc = mc_sec.get(mc_cache_key)
        if isinstance(cached_mc, dict) and (now_wall - float(cached_mc.get("ts") or 0.0)) < CURATED_CACHE_TTL_SEC:
            raw_list = cached_mc.get("items")
            if isinstance(raw_list, list) and raw_list:
                restored = [it for it in (_deserialize_cinema_item_compact(x) for x in raw_list) if it and it.playable]
                if restored:
                    if callable(on_partial):
                        from .cinema_providers import _invoke_partial_callback

                        _invoke_partial_callback(on_partial, restored, 1, 1, {"cache": "warm"})
                    return restored

    from .cinema_providers import (
        _MACCMS_VOD_KINDS,
        _WAVE1_FAST_COUNT,
        _invoke_partial_callback,
        fetch_cinema_catalog,
        get_source_latency_ms,
        merge_and_rank_cinema_items,
        partition_search_waves,
        resolver_sources_from,
    )
    from .cinema_sources import default_cinema_sources, filter_items_for_vertical

    pool_src = list(sources) if sources is not None else list(default_cinema_sources())
    maccms_all = [s for s in resolver_sources_from(pool_src) if getattr(s, "kind", "") in _MACCMS_VOD_KINDS]
    wave1_pool, wave2_pool = partition_search_waves(maccms_all, wave1_size=_WAVE1_FAST_COUNT)
    if not wave1_pool:
        return []

    now_mono = time.monotonic()
    wave_budget = max(0.05, min(float(timeout or CURATED_POOL_DEADLINE_SEC), CURATED_POOL_DEADLINE_SEC))
    deadline = now_mono + wave_budget

    def _timeout_for_remaining() -> tuple[float, float]:
        rem = max(0.05, deadline - time.monotonic())
        return (min(CURATED_CONNECT_TIMEOUT_SEC, rem), min(CURATED_READ_TIMEOUT_SEC, rem))

    def _fetch_src(src) -> tuple[str, list[CinemaItem]]:
        sid = str(getattr(src, "id", "") or "")
        ep_key = str(getattr(src, "endpoint", "") or "").rstrip("/").lower()
        t_call = time.monotonic()
        cats: list[CinemaCategory] = []
        with _MACCMS_CAT_CACHE_LOCK:
            cached = _MACCMS_CAT_CACHE.get(ep_key)
            if cached is not None and (now_mono - cached[0]) < _MACCMS_CAT_CACHE_TTL:
                cats = list(cached[1])
        if not cats:
            if deadline - time.monotonic() <= 0.05:
                return sid, []
            try:
                _init_items, fetched_cats = fetch_cinema_catalog(
                    src, category="", page=1, proxy=proxy, timeout=_timeout_for_remaining()
                )
                if fetched_cats:
                    cats = list(fetched_cats)
                    with _MACCMS_CAT_CACHE_LOCK:
                        _MACCMS_CAT_CACHE[ep_key] = (time.monotonic(), cats)
            except Exception:
                return sid, []
        cat_candidates = _resolve_vertical_category_candidates(vid, cats)
        if not cat_candidates:
            return sid, []
        for cat_id in cat_candidates[:2]:
            if deadline - time.monotonic() <= 0.05:
                break
            try:
                items, _c = fetch_cinema_catalog(
                    src, category=cat_id, page=pg, proxy=proxy, timeout=_timeout_for_remaining()
                )
            except Exception:
                continue
            call_ms = max(1, int((time.monotonic() - t_call) * 1000))
            known_lat = get_source_latency_ms(sid) or call_ms
            playable = [
                replace(
                    _clean_maccms_item_title(it),
                    routes=tuple(rt if rt.latency_ms > 0 else replace(rt, latency_ms=known_lat) for rt in it.routes),
                )
                for it in items
                if it.playable
            ]
            filtered = filter_items_for_vertical(playable, vid)
            if filtered:
                return sid, filtered
        return sid, []

    collected: list[CinemaItem] = []
    statuses_v: dict[str, str] = {}

    def _run_wave(wave_srcs: list[Any], budget_sec: float) -> None:
        if not wave_srcs or budget_sec <= 0.05:
            return
        done_cnt = 0
        tot_cnt = len(wave_srcs)
        pool = ThreadPoolExecutor(max_workers=min(_WAVE1_FAST_COUNT, tot_cnt))
        try:
            fut_map = {pool.submit(_fetch_src, s): s for s in wave_srcs}
            try:
                for fut in as_completed(fut_map, timeout=budget_sec):
                    done_cnt += 1
                    try:
                        sid, batch_its = fut.result()
                    except Exception:
                        sid = str(getattr(fut_map[fut], "id", ""))
                        batch_its = []
                    statuses_v[sid] = f"命中 {len(batch_its)} 条"
                    if batch_its:
                        collected.extend(batch_its)
                        if callable(on_partial):
                            snap = [it for it in merge_and_rank_cinema_items(collected) if it.playable]
                            snap.sort(
                                key=lambda it: (
                                    -(it.routes[0].latency_ms if it.routes and it.routes[0].latency_ms > 0 else 950),
                                    len(it.routes),
                                    1 if it.poster_url else 0,
                                ),
                                reverse=True,
                            )
                            _invoke_partial_callback(on_partial, snap[:CURATED_PAGE_SIZE], done_cnt, tot_cnt, statuses_v)
            except TimeoutError:
                pass
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    _run_wave(wave1_pool, max(0.05, deadline - time.monotonic()))
    if len(collected) < 6 and wave2_pool and (deadline - time.monotonic()) > 0.25:
        _run_wave(wave2_pool[:_WAVE1_FAST_COUNT], max(0.05, deadline - time.monotonic()))

    if not collected:
        return []
    merged = [it for it in merge_and_rank_cinema_items(collected) if it.playable]
    merged.sort(
        key=lambda it: (
            len(it.routes),
            -(it.routes[0].latency_ms if it.routes and it.routes[0].latency_ms > 0 else 950),
            1 if it.poster_url else 0,
        ),
        reverse=True,
    )
    result = merged[:CURATED_PAGE_SIZE]
    if sources is None and result:
        _write_disk_cache(
            {
                "schema": 1,
                "maccms_verticals": {
                    mc_cache_key: {"ts": now_wall, "items": [_serialize_cinema_item_compact(it) for it in result]}
                },
            },
            base_dir,
        )
    return result


def _ensure_complete_calendar_days(cal: dict[int, list[CuratedEntry]]) -> dict[int, list[CuratedEntry]]:
    """Ensure every weekday 1..7 has entries, backfilling any sparse/missing day from offline seeds."""
    complete: dict[int, list[CuratedEntry]] = {}
    for d in range(1, 8):
        day_items = list(cal.get(d) or ())
        if not day_items:
            day_items = list(_OFFLINE_BANGUMI_CALENDAR.get(d, ()))
        complete[d] = day_items
    return complete


def _calendar_from_douban_anime_fallback(entries: list[CuratedEntry]) -> dict[int, list[CuratedEntry]]:
    """Distribute live Douban seasonal anime fallback entries across Mon-Sun when api.bgm.tv is down."""
    if not entries:
        return {}
    cal: dict[int, list[CuratedEntry]] = {d: [] for d in range(1, 8)}
    for idx, entry in enumerate(entries):
        wd = (idx % 7) + 1
        cal[wd].append(
            replace(
                entry,
                category="动漫",
                area=entry.area or "日本",
                weekday=wd,
                feed_key="anime_calendar",
            )
        )
    return _ensure_complete_calendar_days(cal)


def fetch_bangumi_calendar(
    *,
    proxy: str | None = None,
    timeout: float = 5.0,
    fetcher: FetcherFn | None = None,
    base_dir: Path | None = None,
    force_refresh: bool = False,
) -> dict[int, list[CuratedEntry]]:
    """Fetch Bangumi Mon-Sun anime calendar with 6h disk cache, live anime failover, and offline seed fallback."""
    _ensure_seed_index()
    now = time.time()
    cache_ro = _read_disk_cache_readonly(base_dir)
    cal_cache = cache_ro.get("calendar") if isinstance(cache_ro.get("calendar"), dict) else {}
    if (
        not force_refresh
        and cal_cache
        and (now - float(cal_cache.get("ts") or 0.0)) < CURATED_CACHE_TTL_SEC
        and isinstance(cal_cache.get("days"), dict)
    ):
        days_map: dict[int, list[CuratedEntry]] = {}
        for d in range(1, 8):
            raw_list = cal_cache["days"].get(str(d)) or []
            days_map[d] = [e for e in (_entry_from_dict(x) for x in raw_list) if e is not None]
        if any(days_map.values()):
            return _ensure_complete_calendar_days(days_map)

    if _is_pytest_offline(fetcher):
        return {d: list(_OFFLINE_BANGUMI_CALENDAR.get(d, ())) for d in range(1, 8)}

    lk = _inflight_lock(base_dir, "calendar") if (fetcher is None and not force_refresh) else None
    if lk is not None:
        lk.acquire()
    try:
        if lk is not None:
            cache_ro = _read_disk_cache_readonly(base_dir)
            cal_cache = cache_ro.get("calendar") if isinstance(cache_ro.get("calendar"), dict) else {}
            if (
                cal_cache
                and (time.time() - float(cal_cache.get("ts") or 0.0)) < CURATED_CACHE_TTL_SEC
                and isinstance(cal_cache.get("days"), dict)
            ):
                rechecked_days = {
                    d: [e for e in (_entry_from_dict(x) for x in (cal_cache["days"].get(str(d)) or [])) if e is not None]
                    for d in range(1, 8)
                }
                if any(rechecked_days.values()):
                    return _ensure_complete_calendar_days(rechecked_days)

        fn = fetcher or _default_json_fetcher
        use_cooldown = fetcher is None and not force_refresh
        data = None
        cal_to = min(float(timeout or CURATED_READ_TIMEOUT_SEC), CURATED_READ_TIMEOUT_SEC)
        if not (use_cooldown and _is_endpoint_cooled_down(BANGUMI_CALENDAR_URL)):
            try:
                data = fn(BANGUMI_CALENDAR_URL, cal_to, proxy)
            except Exception:
                if fetcher is None:
                    _mark_endpoint_failure(BANGUMI_CALENDAR_URL, cooldown_sec=60.0)
                data = None
        parsed = parse_bangumi_calendar_json(data) if data is not None else {}

        # Secondary live fallback when Bangumi API is unreachable / 403 / 5xx
        if not any(parsed.values()):
            fb_entries = _run_failover_chain(
                BANGUMI_CALENDAR_FALLBACK_URLS,
                start=0,
                limit=35,
                timeout=cal_to,
                proxy=proxy,
                fetcher=fetcher,
                parser=lambda payload: parse_douban_rexxar_json(payload, "anime_calendar", default_category="动漫"),
                bypass_cooldown=force_refresh,
            )
            if fb_entries:
                parsed = _calendar_from_douban_anime_fallback(fb_entries)

        if any(parsed.values()):
            complete = _ensure_complete_calendar_days(parsed)
            _write_disk_cache(
                {
                    "schema": 1,
                    "calendar": {
                        "ts": time.time(),
                        "days": {str(d): [asdict(e) for e in complete.get(d, [])] for d in range(1, 8)},
                    },
                },
                base_dir,
            )
            return complete
    finally:
        if lk is not None:
            lk.release()

    if isinstance(cal_cache.get("days"), dict):
        stale_map = {
            d: [e for e in (_entry_from_dict(x) for x in (cal_cache["days"].get(str(d)) or [])) if e is not None]
            for d in range(1, 8)
        }
        if any(stale_map.values()):
            return _ensure_complete_calendar_days(stale_map)

    return {d: list(_OFFLINE_BANGUMI_CALENDAR.get(d, ())) for d in range(1, 8)}


def curated_entry_to_cinema_item(entry: CuratedEntry) -> CinemaItem:
    """Convert a CuratedEntry into a CinemaItem ready for the poster wall & watch resolver."""
    _index_entry(entry)
    wd_tag = ""
    if 1 <= entry.weekday <= 7:
        wd_tag = dict(WEEKDAY_LABELS).get(entry.weekday, "")
    rem_bits: list[str] = []
    if entry.rating:
        rem_bits.append(f"豆瓣 {entry.rating}" if entry.feed_key != "anime_calendar" else f"BGM {entry.rating}")
    if wd_tag:
        rem_bits.append(f"{wd_tag}更新")
    elif entry.feed_key == "movie_top":
        rem_bits.append("高分经典")
    elif entry.feed_key == "movie_hot":
        rem_bits.append("热门电影")
    elif entry.feed_key == "tv_hot":
        rem_bits.append("热门剧集")
    elif entry.feed_key == "documentary":
        rem_bits.append("人文纪实")
    elif entry.feed_key == "variety":
        rem_bits.append("口碑综艺")
    elif entry.feed_key == "sports":
        rem_bits.append("体育赛事")
    elif entry.feed_key == "short_drama":
        rem_bits.append("精选短剧")
    remarks = " · ".join(rem_bits) or entry.category or "精选"
    return CinemaItem(
        key=make_item_key(entry.title, entry.year, entry.detail_url or entry.feed_key),
        title=entry.title,
        source_id=f"curated_{entry.feed_key or 'douban'}",
        source_name="豆瓣精选" if entry.feed_key != "anime_calendar" else "Bangumi 新番",
        poster_url=normalize_curated_cover_url(entry.poster_url),
        year=entry.year,
        area=entry.area,
        category=entry.category or "影视",
        remarks=remarks,
        summary=entry.summary,
        detail_url=entry.detail_url,
    )


def _run_bounded_call(fn: Callable[[], Any], budget_sec: float, fallback: Any) -> Any:
    """Execute a cold single-source fetch under a hard wall deadline with non-blocking pool shutdown."""
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        fut = pool.submit(fn)
        done, _pending = wait([fut], timeout=max(0.05, float(budget_sec)))
        if fut in done:
            try:
                return fut.result()
            except Exception:
                return fallback
        return fallback
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _warm_feed_entries_from_disk(feed_key: str, *, page: int, base_dir: Path | None) -> list[CuratedEntry] | None:
    cache_key = feed_key if page == 1 else f"{feed_key}:p{page}"
    cache_ro = _read_disk_cache_readonly(base_dir)
    feeds_ro = cache_ro.get("feeds") if isinstance(cache_ro.get("feeds"), dict) else {}
    cached_entry = feeds_ro.get(cache_key)
    if (
        isinstance(cached_entry, dict)
        and (time.time() - float(cached_entry.get("ts") or 0.0)) < CURATED_CACHE_TTL_SEC
        and isinstance(cached_entry.get("items"), list)
        and cached_entry["items"]
    ):
        parsed = [e for e in (_entry_from_dict(x) for x in cached_entry["items"]) if e is not None]
        if parsed:
            return parsed
    return None


def _warm_calendar_from_disk(base_dir: Path | None) -> dict[int, list[CuratedEntry]] | None:
    cache_ro = _read_disk_cache_readonly(base_dir)
    cal_cache = cache_ro.get("calendar") if isinstance(cache_ro.get("calendar"), dict) else {}
    if (
        cal_cache
        and (time.time() - float(cal_cache.get("ts") or 0.0)) < CURATED_CACHE_TTL_SEC
        and isinstance(cal_cache.get("days"), dict)
    ):
        days_map = {
            d: [e for e in (_entry_from_dict(x) for x in (cal_cache["days"].get(str(d)) or [])) if e is not None]
            for d in range(1, 8)
        }
        if any(days_map.values()):
            return _ensure_complete_calendar_days(days_map)
    return None


def get_curated_vertical_items(
    vertical_id: str,
    *,
    weekday: int = 0,
    sub_feed: str = "all",
    page: int = 1,
    proxy: str | None = None,
    timeout: float = 5.0,
    fetcher: FetcherFn | None = None,
    sources: Iterable[Any] | None = None,
    base_dir: Path | None = None,
    force_refresh: bool = False,
    on_partial: Callable[..., None] | None = None,
) -> list[CinemaItem]:
    """Return live dynamic CinemaItem list for any of the 8 Cinema verticals (offline seeds as network-down fallback)."""
    from .cinema_sources import filter_items_for_vertical

    _ensure_seed_index()
    vid = str(vertical_id or "curated").strip().lower()
    pg = max(1, int(page or 1))
    wave_budget = max(0.05, min(float(timeout or CURATED_POOL_DEADLINE_SEC), CURATED_POOL_DEADLINE_SEC))
    if vid == "anime":
        if pg > 1:
            return []
        cal = None if force_refresh else _warm_calendar_from_disk(base_dir)
        if cal is None:
            if _is_pytest_offline(fetcher):
                cal = {d: list(_OFFLINE_BANGUMI_CALENDAR.get(d, ())) for d in range(1, 8)}
            else:
                cal = _run_bounded_call(
                    lambda: fetch_bangumi_calendar(
                        proxy=proxy,
                        timeout=wave_budget,
                        fetcher=fetcher,
                        base_dir=base_dir,
                        force_refresh=force_refresh,
                    ),
                    wave_budget,
                    {d: list(_OFFLINE_BANGUMI_CALENDAR.get(d, ())) for d in range(1, 8)},
                )
        wd_int = int(weekday or 0)
        if 1 <= wd_int <= 7:
            entries = cal.get(wd_int, []) or list(_OFFLINE_BANGUMI_CALENDAR.get(wd_int, ()))
        else:
            entries = []
            for d in range(1, 8):
                entries.extend(cal.get(d, []))
        return [curated_entry_to_cinema_item(e) for e in entries]

    if vid in ("documentary", "variety", "sports", "short_drama"):
        if _is_pytest_offline(fetcher) and sources is None and base_dir is None:
            return [curated_entry_to_cinema_item(e) for e in _OFFLINE_VERTICAL_SEEDS.get(vid, ())] if pg == 1 else []

        douban_entries: list[CuratedEntry] = []
        douban_is_live = False
        maccms_items: list[CinemaItem] = []
        run_maccms = (fetcher is None and not _is_pytest_offline(fetcher)) or sources is not None

        # Fast-path warm disk cache hit (<50ms, zero worker threads)
        warm_db = None if force_refresh else _warm_feed_entries_from_disk(f"vertical:{vid}", page=pg, base_dir=base_dir)
        warm_mc: list[CinemaItem] | None = None
        if not force_refresh and sources is None and run_maccms:
            cache_ro = _read_disk_cache_readonly(base_dir)
            mc_sec = cache_ro.get("maccms_verticals") if isinstance(cache_ro.get("maccms_verticals"), dict) else {}
            cached_mc = mc_sec.get(f"{vid}:p{pg}")
            if isinstance(cached_mc, dict) and (time.time() - float(cached_mc.get("ts") or 0.0)) < CURATED_CACHE_TTL_SEC:
                raw_list = cached_mc.get("items")
                if isinstance(raw_list, list) and raw_list:
                    restored = [it for it in (_deserialize_cinema_item_compact(x) for x in raw_list) if it and it.playable]
                    if restored:
                        warm_mc = restored

        if warm_db is not None and (not run_maccms or warm_mc is not None):
            douban_entries, douban_is_live = warm_db, True
            maccms_items = list(warm_mc or ())
        else:
            pool = ThreadPoolExecutor(max_workers=2 if run_maccms else 1)
            try:
                f_db = (
                    None
                    if warm_db is not None
                    else pool.submit(
                        _fetch_douban_vertical_with_origin,
                        vid,
                        page=pg,
                        proxy=proxy,
                        timeout=wave_budget,
                        fetcher=fetcher,
                        base_dir=base_dir,
                        force_refresh=force_refresh,
                    )
                )
                f_mc = (
                    None
                    if (not run_maccms or warm_mc is not None)
                    else pool.submit(
                        fetch_maccms_vertical_items,
                        vid,
                        page=pg,
                        proxy=proxy,
                        timeout=wave_budget,
                        sources=sources,
                        fetcher=fetcher,
                        base_dir=base_dir,
                        force_refresh=force_refresh,
                        on_partial=on_partial,
                    )
                )
                active_futs = [f for f in (f_db, f_mc) if f is not None]
                done, _pending = wait(active_futs, timeout=wave_budget)
                if warm_db is not None:
                    douban_entries, douban_is_live = warm_db, True
                elif f_db is not None and f_db in done:
                    try:
                        douban_entries, douban_is_live = f_db.result()
                    except Exception:
                        douban_entries, douban_is_live = [], False
                if warm_mc is not None:
                    maccms_items = list(warm_mc)
                elif f_mc is not None and f_mc in done:
                    try:
                        maccms_items = f_mc.result()
                    except Exception:
                        maccms_items = []
            finally:
                pool.shutdown(wait=False, cancel_futures=True)

        douban_items = [curated_entry_to_cinema_item(e) for e in douban_entries]
        mc_by_norm: dict[str, CinemaItem] = {}
        for mi in maccms_items:
            nk = normalize_cinema_title(mi.title)
            if nk and nk not in mc_by_norm:
                mc_by_norm[nk] = mi

        combined_items: list[CinemaItem] = []
        seen_norms: set[str] = set()
        if vid in ("short_drama", "sports") or (maccms_items and not douban_is_live):
            # Prioritize directly playable MacCMS feeds for daily short_drama/sports or when Douban fell back to seeds
            primary, secondary = maccms_items, douban_items
        else:
            primary, secondary = douban_items, maccms_items

        for it in primary:
            nk = normalize_cinema_title(it.title)
            if not nk or nk in seen_norms:
                continue
            seen_norms.add(nk)
            if not it.playable and nk in mc_by_norm:
                matched_mc = mc_by_norm[nk]
                it = replace(
                    it,
                    routes=matched_mc.routes,
                    poster_url=it.poster_url or matched_mc.poster_url,
                )
            combined_items.append(it)
        for it in secondary:
            nk = normalize_cinema_title(it.title)
            if not nk or nk in seen_norms:
                continue
            seen_norms.add(nk)
            combined_items.append(it)

        filtered = filter_items_for_vertical(combined_items, vid)
        if filtered:
            return filtered
        return [curated_entry_to_cinema_item(e) for e in _OFFLINE_VERTICAL_SEEDS.get(vid, ())] if pg == 1 else []

    if vid == "movie":
        entries = None if force_refresh else _warm_feed_entries_from_disk("movie_hot", page=pg, base_dir=base_dir)
        if entries is None:
            if _is_pytest_offline(fetcher):
                entries = list(_OFFLINE_DOUBAN_SEEDS["movie_hot"]) if pg == 1 else []
            else:
                entries = _run_bounded_call(
                    lambda: fetch_douban_feed(
                        "movie_hot",
                        page=pg,
                        proxy=proxy,
                        timeout=wave_budget,
                        fetcher=fetcher,
                        base_dir=base_dir,
                        force_refresh=force_refresh,
                    ),
                    wave_budget,
                    [],
                )
        items = filter_items_for_vertical([curated_entry_to_cinema_item(e) for e in entries], "movie")
        if items or pg > 1:
            return items
        return [curated_entry_to_cinema_item(e) for e in _OFFLINE_DOUBAN_SEEDS["movie_hot"]]

    if vid == "tv":
        entries = None if force_refresh else _warm_feed_entries_from_disk("tv_hot", page=pg, base_dir=base_dir)
        if entries is None:
            if _is_pytest_offline(fetcher):
                entries = list(_OFFLINE_DOUBAN_SEEDS["tv_hot"]) if pg == 1 else []
            else:
                entries = _run_bounded_call(
                    lambda: fetch_douban_feed(
                        "tv_hot",
                        page=pg,
                        proxy=proxy,
                        timeout=wave_budget,
                        fetcher=fetcher,
                        base_dir=base_dir,
                        force_refresh=force_refresh,
                    ),
                    wave_budget,
                    [],
                )
        items = filter_items_for_vertical([curated_entry_to_cinema_item(e) for e in entries], "tv")
        if items or pg > 1:
            return items
        return [curated_entry_to_cinema_item(e) for e in _OFFLINE_DOUBAN_SEEDS["tv_hot"]]

    # Default: "curated" (精选热榜)
    if sub_feed in DOUBAN_FEED_URLS:
        entries = None if force_refresh else _warm_feed_entries_from_disk(sub_feed, page=pg, base_dir=base_dir)
        if entries is None:
            if _is_pytest_offline(fetcher):
                entries = list(_OFFLINE_DOUBAN_SEEDS[sub_feed]) if pg == 1 else []
            else:
                entries = _run_bounded_call(
                    lambda: fetch_douban_feed(
                        sub_feed,
                        page=pg,
                        proxy=proxy,
                        timeout=wave_budget,
                        fetcher=fetcher,
                        base_dir=base_dir,
                        force_refresh=force_refresh,
                    ),
                    wave_budget,
                    [],
                )
        items = filter_items_for_vertical([curated_entry_to_cinema_item(e) for e in entries], "curated")
        if items or pg > 1:
            return items
        return [curated_entry_to_cinema_item(e) for e in _OFFLINE_DOUBAN_SEEDS[sub_feed]]

    feed_order = ("movie_hot", "tv_hot", "movie_top")
    per_feed: dict[str, list[CuratedEntry]] = {}
    missing_feeds: list[str] = []
    if not force_refresh:
        for fk in feed_order:
            warm = _warm_feed_entries_from_disk(fk, page=pg, base_dir=base_dir)
            if warm is not None:
                per_feed[fk] = warm
            else:
                missing_feeds.append(fk)
    else:
        missing_feeds = list(feed_order)

    if missing_feeds:
        if _is_pytest_offline(fetcher):
            for fk in missing_feeds:
                per_feed[fk] = list(_OFFLINE_DOUBAN_SEEDS.get(fk, ())) if pg == 1 else []
        else:
            pool = ThreadPoolExecutor(max_workers=len(missing_feeds))
            try:
                fut_map = {
                    pool.submit(
                        fetch_douban_feed,
                        fk,
                        page=pg,
                        proxy=proxy,
                        timeout=wave_budget,
                        fetcher=fetcher,
                        base_dir=base_dir,
                        force_refresh=force_refresh,
                    ): fk
                    for fk in missing_feeds
                }
                done, _pending = wait(list(fut_map), timeout=wave_budget)
                for fut in done:
                    fk = fut_map[fut]
                    try:
                        per_feed[fk] = fut.result()
                    except Exception:
                        per_feed[fk] = []
            finally:
                pool.shutdown(wait=False, cancel_futures=True)

    combined: list[CuratedEntry] = []
    seen: set[str] = set()
    for fk in feed_order:
        for e in per_feed.get(fk, ()):
            nk = normalize_cinema_title(e.title)
            if nk and nk not in seen:
                seen.add(nk)
                combined.append(e)
    items = filter_items_for_vertical([curated_entry_to_cinema_item(e) for e in combined], "curated")
    if items or pg > 1:
        return items
    return [curated_entry_to_cinema_item(e) for e in _OFFLINE_DOUBAN_SEEDS["movie_hot"]]
