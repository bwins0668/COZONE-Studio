"""QQ音乐 / 网易云 歌单与专辑解析（免登录公开接口）。

支持四类输入：
* 网易云歌单（``music.163.com/playlist?id=…``）
* 网易云专辑（``music.163.com/album?id=…``）
* QQ音乐歌单（``y.qq.com/n/ryqq/playlist/…``）
* QQ音乐专辑（``y.qq.com/n/ryqq/albumDetail/<albummid>``）

也接受 ``wy:`` / ``wyalbum:`` / ``qq:`` / ``qqalbum:`` 前缀。只读取公开页面
接口，不复制任何账号 Cookie；私密歌单会得到明确的失败原因。解析结果直接
变成 ``qing_wy`` / ``qing_tx`` 的 :class:`CatalogItem`，因此现有的在线播放、
音质菜单和下载队列都能继续使用。
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, quote, urlsplit

from .aggregation_http import fetch_document
from .aggregation_models import CatalogItem
from .music_genre_taxonomy import GENRE_BY_ID, normalize_genre_id

MAX_TRACKS = 500
MAX_BODY = 4_000_000
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
_DIGITS = re.compile(r"[0-9]{1,20}")
_ALBUM_MID = re.compile(r"[A-Za-z0-9]{8,32}")
_SOURCE_NAMES = {"wy": "网易云音乐", "tx": "QQ音乐"}


class PlaylistError(ValueError):
    """一句可以直接显示给用户的歌单/专辑解析失败原因。"""


class PlaylistCancelled(PlaylistError):
    """用户取消了解析：不是接口失败，任何回落/重试都必须直接 re-raise。"""


@dataclass(frozen=True)
class Playlist:
    source: str                 # 'wy' | 'tx'
    kind: str                   # 'playlist' | 'album'
    playlist_id: str
    title: str
    creator: str = ""
    cover_url: str = ""
    description: str = ""
    total: int = 0
    tracks: tuple = ()
    truncated: bool = False

    @property
    def source_name(self):
        return _SOURCE_NAMES.get(self.source, self.source)

    @property
    def kind_name(self):
        return "专辑" if self.kind == "album" else "歌单"

    @property
    def track_count(self):
        return len(self.tracks)


def _clean(value, limit=512):
    if not isinstance(value, str):
        return ""
    text = " ".join(value.replace("\xa0", " ").split())
    return text[:limit]


def _https(value):
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if value.startswith("http://"):
        return "https://" + value[7:]
    return value if value.startswith("https://") else ""


def _duration(value, *, milliseconds=False):
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return None
    if not 0 < amount <= 7 * 86400 * (1000 if milliseconds else 1):
        return None
    return amount / 1000 if milliseconds else amount


def _query(text):
    parsed = urlsplit(text)
    query = parse_qs(parsed.query)
    if parsed.fragment.startswith("/") or "?" in parsed.fragment:
        fragment = urlsplit("https://x" + parsed.fragment if parsed.fragment.startswith("/") else parsed.fragment)
        for key, values in parse_qs(fragment.query).items():
            query.setdefault(key, values)
    return parsed, query


def parse_ref(text):
    """把链接或前缀 ID 解析成 ``(source, kind, identifier)``。"""
    raw = str(text or "").strip()
    if not raw:
        raise PlaylistError("请粘贴 QQ音乐/网易云的歌单或专辑链接")
    lowered = raw.lower()
    for prefix, source, kind in (("wyalbum:", "wy", "album"), ("wy:", "wy", "playlist"),
                                 ("qqalbum:", "tx", "album"), ("qq:", "tx", "playlist")):
        if lowered.startswith(prefix):
            value = raw[len(prefix):].strip()
            if source == "wy" and not _DIGITS.fullmatch(value):
                raise PlaylistError("网易云歌单/专辑 ID 应为数字")
            if source == "tx" and kind == "album" and not _ALBUM_MID.fullmatch(value):
                raise PlaylistError("QQ音乐专辑 mid 格式不正确")
            if source == "tx" and kind == "playlist" and not _DIGITS.fullmatch(value):
                raise PlaylistError("QQ音乐歌单 ID 应为数字")
            return source, kind, value
    parsed, query = _query(raw)
    host = (parsed.hostname or "").lower()
    path = parsed.path
    if host.endswith("music.163.com"):
        value = (query.get("id") or [""])[0].strip()
        if "album" in path.lower() or "album" in parsed.fragment.lower():
            if not _DIGITS.fullmatch(value):
                raise PlaylistError("网易云专辑链接里没有有效的专辑 ID")
            return "wy", "album", value
        if "playlist" in path.lower() or "toplist" in path.lower() or "playlist" in parsed.fragment.lower():
            if not _DIGITS.fullmatch(value):
                raise PlaylistError("网易云歌单链接里没有有效的歌单 ID")
            return "wy", "playlist", value
        raise PlaylistError("只支持网易云的歌单或专辑链接")
    if host.endswith("qq.com"):
        album = re.search(r"/albumDetail/([A-Za-z0-9]{8,32})", path)
        if album is None:
            album_mid = (query.get("albummid") or query.get("albumMid") or [""])[0]
            album = re.fullmatch(r"[A-Za-z0-9]{8,32}", album_mid) if album_mid else None
            album_value = album_mid if album else ""
        else:
            album_value = album.group(1)
        if album_value:
            return "tx", "album", album_value
        playlist = re.search(r"/playlist/([0-9]{1,20})", path)
        if playlist is None:
            playlist = re.search(r"/taoge[^0-9]*([0-9]{1,20})", path)
        if playlist is None:
            value = (query.get("id") or query.get("disstid") or [""])[0]
            playlist = re.fullmatch(r"[0-9]{1,20}", value) if value else None
        if playlist is not None:
            return "tx", "playlist", playlist.group(1)
        raise PlaylistError("只支持 QQ音乐的歌单或专辑链接")
    raise PlaylistError("无法识别链接；请粘贴 QQ音乐/网易云歌单或专辑页面地址，或使用 wy:/wyalbum:/qq:/qqalbum: 前缀")


def _is_share_link(text):
    """手机 App / 电脑客户端分享出来的短链（跳转后才见歌单/专辑 ID）。"""
    parsed, query = _query(str(text or "").strip())
    host = (parsed.hostname or "").lower()
    if host.endswith("y.qq.com") and (parsed.path.rstrip("/").endswith("/u") or "__" in query):
        return True
    if host == "163cn.tv" or host.endswith(".163cn.tv"):
        return True
    return False


def _resolve_share_link(url, *, proxy, cancel, timeout):
    """跟随分享短链的跳转，返回 canonical 歌单/专辑页面地址。"""
    budget = timeout() if callable(timeout) else timeout
    try:
        response = fetch_document(url, referer="", cancel=cancel, timeout=budget, proxy=proxy,
                                  max_bytes=262144, user_agent=_UA)
    except Exception as error:  # noqa: BLE001 - transport errors are already bounded
        if "Cancel" in type(error).__name__:
            raise PlaylistCancelled("已取消解析") from None
        raise PlaylistError("分享短链暂时连接不上（%s）" % type(error).__name__) from None
    final = getattr(response, "url", "") or url
    if final != url:
        return final
    # 有些短链不跳转而是页面内嵌 canonical 链接：从正文提取歌单/专辑地址。
    body = getattr(response, "body", b"") or b""
    try:
        text = body.decode("utf-8-sig", errors="replace")
    except (UnicodeError, AttributeError):
        text = ""
    match = re.search(r"https?://y\.qq\.com/n/ryqq[^\"'\s<>]*/(?:playlist/\d+|albumDetail/[A-Za-z0-9]+)", text)
    if match is None:
        match = re.search(r"https?://music\.163\.com/(?:playlist|album)\?id=\d+", text)
    if match is not None:
        return match.group(0)
    raise PlaylistError("分享链接没有跳转到歌单/专辑页面；请改用歌单或专辑页面地址")


def _fetch_json(url, *, referer, timeout, proxy, cancel):
    if callable(cancel) and cancel():
        raise PlaylistCancelled("已取消解析")
    # timeout 可以是 callable：批处理里每次请求都取当前剩余预算，总 deadline 不变。
    budget = timeout() if callable(timeout) else timeout
    try:
        response = fetch_document(url, referer=referer, cancel=cancel, timeout=budget, proxy=proxy,
                                  max_bytes=MAX_BODY, user_agent=_UA)
    except Exception as error:  # noqa: BLE001 - transport errors are already bounded
        name = type(error).__name__
        if "Cancel" in name:
            raise PlaylistCancelled("已取消解析") from None
        raise PlaylistError("歌单接口暂时连接不上（%s）" % name) from None
    if getattr(response, "status", 0) != 200:
        raise PlaylistError("歌单接口返回 HTTP %s" % getattr(response, "status", "错误"))
    try:
        value = json.loads(response.body.decode("utf-8-sig"))
    except (ValueError, UnicodeError):
        raise PlaylistError("歌单接口返回的数据无法解析") from None
    if not isinstance(value, dict):
        raise PlaylistError("歌单接口返回的数据结构无效")
    return value


def _netease_track(row, fallback_cover=""):
    if not isinstance(row, dict):
        return None
    identity = row.get("id")
    if type(identity) is not int or identity <= 0:
        return None
    title = _clean(row.get("name"), 1024)
    if not title:
        return None
    album = row.get("al") or row.get("album") or {}
    album = album if isinstance(album, dict) else {}
    artists = row.get("ar") or row.get("artists") or []
    artists = artists if isinstance(artists, list) else []
    creators = tuple(_clean(item.get("name") if isinstance(item, dict) else item, 512) for item in artists)
    creators = tuple(name for name in creators if name)
    artwork = _https(album.get("picUrl") if isinstance(album, dict) else "") or fallback_cover
    return CatalogItem(
        "qing_wy", str(identity), "music", title, creators=creators,
        album=_clean(album.get("name") if isinstance(album, dict) else "", 1024),
        duration=_duration(row.get("dt") or row.get("duration"), milliseconds=True),
        source_url=f"https://music.163.com/song?id={identity}", artwork_url=artwork,
        description="网易云歌单/专辑条目；完整文件由匿名网关解析。",
        formats=("FLAC", "MP3"), evidence=("netease:playlist",))


def _netease_tracks(rows, fallback_cover=""):
    result, seen = [], set()
    for row in rows if isinstance(rows, (list, tuple)) else ():
        item = _netease_track(row, fallback_cover)
        if item is None or item.item_id in seen:
            continue
        seen.add(item.item_id)
        result.append(item)
    return result


def _netease_playlist(identifier, **kwargs):
    value = _fetch_json(
        f"https://music.163.com/api/v6/playlist/detail?id={identifier}&n=1000&s=0&t=0",
        referer="https://music.163.com/", **kwargs)
    playlist = value.get("playlist")
    if not isinstance(playlist, dict):
        raise PlaylistError("歌单不存在、是私密歌单或需要登录；本版不复制任何账号 Cookie")
    cover = _https(playlist.get("coverImgUrl"))
    rows = playlist.get("tracks") if isinstance(playlist.get("tracks"), list) else []
    tracks = _netease_tracks(rows, cover)
    ids = []
    for entry in playlist.get("trackIds") if isinstance(playlist.get("trackIds"), list) else ():
        identity = entry.get("id") if isinstance(entry, dict) else entry
        if type(identity) is int and identity > 0:
            ids.append(identity)
    known = {item.item_id for item in tracks}
    missing = [identity for identity in ids if str(identity) not in known]
    for start in range(0, min(len(missing), MAX_TRACKS * 2), 200):
        if len(tracks) >= MAX_TRACKS:
            break
        batch = missing[start:start + 200]
        if not batch:
            continue
        value = _fetch_json(
            "https://music.163.com/api/song/detail?ids=" + quote(json.dumps(batch, separators=(",", ":"))),
            referer="https://music.163.com/", **kwargs)
        tracks.extend(_netease_tracks(value.get("songs"), cover))
    creator = playlist.get("creator") if isinstance(playlist.get("creator"), dict) else {}
    total = playlist.get("trackCount")
    total = total if type(total) is int and total >= 0 else len(ids) or len(tracks)
    return _playlist("wy", "playlist", identifier, playlist.get("name"), creator.get("nickname"),
                     cover, playlist.get("description"), total, tracks)


def _netease_album(identifier, **kwargs):
    try:
        value = _fetch_json(f"https://music.163.com/api/v1/album/{identifier}",
                            referer="https://music.163.com/", **kwargs)
    except PlaylistCancelled:
        raise
    except PlaylistError:
        value = {}
    album = value.get("album") if isinstance(value.get("album"), dict) else {}
    rows = value.get("songs") if isinstance(value.get("songs"), list) else []
    if not rows and isinstance(album.get("songs"), list):
        rows = album["songs"]
    if not album or not rows:
        # 旧接口在部分网络下仍可用；v1 被风控时再试一次。
        value = _fetch_json(f"https://music.163.com/api/album/{identifier}",
                            referer="https://music.163.com/", **kwargs)
        album = value.get("album") if isinstance(value.get("album"), dict) else {}
        rows = value.get("songs") if isinstance(value.get("songs"), list) else []
        if not rows and isinstance(album.get("songs"), list):
            rows = album["songs"]
    if not album:
        raise PlaylistError("专辑不存在或接口没有返回专辑信息")
    cover = _https(album.get("picUrl"))
    tracks = _netease_tracks(rows, cover)
    if not tracks:
        raise PlaylistError("专辑里没有可解析的歌曲")
    artists = album.get("artists") if isinstance(album.get("artists"), list) else []
    creator = "、".join(name for name in (_clean(item.get("name") if isinstance(item, dict) else item, 512)
                                         for item in artists) if name)
    total = album.get("size") if type(album.get("size")) is int else len(tracks)
    return _playlist("wy", "album", identifier, album.get("name"), creator, cover,
                     album.get("description"), max(total, len(tracks)), tracks)


def _qq_track(row, fallback_cover=""):
    if not isinstance(row, dict):
        return None
    mid = row.get("songmid") or row.get("mid")
    title = _clean(row.get("songname") or row.get("name"), 1024)
    if not isinstance(mid, str) or not _ALBUM_MID.fullmatch(mid) or not title:
        return None
    album = row.get("album") if isinstance(row.get("album"), dict) else {}
    album_mid = album.get("mid") or row.get("albummid") or ""
    artwork = _https(row.get("pic")) or fallback_cover
    if not artwork and isinstance(album_mid, str) and _ALBUM_MID.fullmatch(album_mid):
        artwork = f"https://y.qq.com/music/photo_new/T002R500x500M000{album_mid}.jpg"
    singers = row.get("singer") if isinstance(row.get("singer"), list) else []
    creators = tuple(name for name in (_clean(item.get("name") if isinstance(item, dict) else item, 512)
                                       for item in singers) if name)
    return CatalogItem(
        "qing_tx", mid, "music", title, creators=creators,
        album=_clean(album.get("name") or row.get("albumname"), 1024),
        duration=_duration(row.get("interval") or row.get("duration")),
        source_url=f"https://y.qq.com/n/ryqq/songDetail/{mid}", artwork_url=artwork,
        description="QQ音乐歌单/专辑条目；完整文件由匿名网关解析。",
        formats=("FLAC", "MP3"), evidence=("qq:playlist",))


def _qq_tracks(rows, fallback_cover=""):
    result, seen = [], set()
    for row in rows if isinstance(rows, (list, tuple)) else ():
        item = _qq_track(row, fallback_cover)
        if item is None or item.item_id in seen:
            continue
        seen.add(item.item_id)
        result.append(item)
    return result


def _qq_playlist(identifier, **kwargs):
    value = _fetch_json(
        f"https://c.y.qq.com/v8/fcg-bin/fcg_v8_playlist_cp.fcg?id={identifier}&format=json&newsong=1&platform=jqspaframe.json",
        referer="https://y.qq.com/", **kwargs)
    data = value.get("data") if isinstance(value.get("data"), dict) else {}
    cdlist = data.get("cdlist") if isinstance(data.get("cdlist"), list) else []
    if not cdlist or not isinstance(cdlist[0], dict):
        raise PlaylistError("QQ音乐歌单不存在、未公开或接口受限；私密歌单请先在网页版设为公开")
    playlist = cdlist[0]
    cover = _https(playlist.get("logo")) or _https(playlist.get("dir_pic_url2"))
    tracks = _qq_tracks(playlist.get("songlist"), cover)
    if not tracks:
        raise PlaylistError("QQ音乐歌单里没有可解析的歌曲")
    total = playlist.get("songnum")
    total = total if type(total) is int and total >= 0 else len(tracks)
    return _playlist("tx", "playlist", identifier, playlist.get("dissname"), playlist.get("nickname"),
                     cover, playlist.get("desc"), max(total, len(tracks)), tracks)


def _qq_album(identifier, **kwargs):
    value = _fetch_json(
        f"https://c.y.qq.com/v8/fcg-bin/fcg_v8_album_info_cp.fcg?albummid={identifier}&format=json",
        referer="https://y.qq.com/", **kwargs)
    album = value.get("data") if isinstance(value.get("data"), dict) else {}
    tracks = _qq_tracks(album.get("list"),
                        f"https://y.qq.com/music/photo_new/T002R500x500M000{identifier}.jpg")
    if not tracks:
        raise PlaylistError("QQ音乐专辑不存在或没有可解析的歌曲")
    total = album.get("total_song_num") or album.get("cur_song_num")
    total = total if type(total) is int and total >= 0 else len(tracks)
    return _playlist("tx", "album", identifier, album.get("name"), album.get("singername"),
                     f"https://y.qq.com/music/photo_new/T002R500x500M000{identifier}.jpg",
                     album.get("desc"), max(total, len(tracks)), tracks)


def _playlist(source, kind, identifier, title, creator, cover, description, total, tracks):
    unique, seen = [], set()
    for item in tracks:
        if item.item_id in seen:
            continue
        seen.add(item.item_id)
        unique.append(item)
        if len(unique) >= MAX_TRACKS:
            break
    name = _clean(title, 1024) or ("未命名" + ("专辑" if kind == "album" else "歌单"))
    total = max(0, int(total or 0))
    return Playlist(source, kind, str(identifier), name, _clean(creator, 512), _https(cover),
                    _clean(description, 2048), total, tuple(unique),
                    total > len(unique) or len(unique) >= MAX_TRACKS)


def fetch_playlist(text, *, proxy=None, timeout=25, cancel=None):
    """解析链接并读取歌单/专辑；失败抛 :class:`PlaylistError`。

    手机 App 与电脑客户端的分享短链（``c6.y.qq.com/base/fcgi-bin/u?__=…``、
    ``163cn.tv/…``）先跟随跳转得到 canonical 页面地址，再走同一解析链路。
    """
    deadline = time.monotonic() + max(5.0, min(float(timeout), 60.0))

    def remaining():
        if callable(cancel) and cancel():
            raise PlaylistCancelled("已取消解析")
        left = deadline - time.monotonic()
        if left <= 1:
            raise PlaylistError("歌单解析超时，请重试")
        return left

    ref = str(text or "").strip()
    if _is_share_link(ref):
        ref = _resolve_share_link(ref, proxy=proxy, cancel=cancel, timeout=remaining)
    source, kind, identifier = parse_ref(ref)

    # 剩余预算以 callable 传入：网易云补全 batches 等每个请求都用当前剩余，
    # 而不是开头算一次后反复使用同一份预算（总 deadline 不变）。
    kwargs = dict(proxy=proxy, cancel=cancel, timeout=remaining)
    if source == "wy":
        result = _netease_playlist(identifier, **kwargs) if kind == "playlist" else _netease_album(identifier, **kwargs)
    else:
        result = _qq_playlist(identifier, **kwargs) if kind == "playlist" else _qq_album(identifier, **kwargs)
    remaining()
    if not result.tracks:
        raise PlaylistError("歌单/专辑里没有可解析的歌曲")
    return result


# 24 曲风无损发现种子映射（网易云公开榜单/歌单、QQ音乐官方榜 ID、高质量搜索种子）。
# 所有 wy:<id> / qq:<id> 引用均可直接交由 parse_ref / fetch_playlist 解析。
GENRE_PLAYLIST_DISCOVERY_MAP: dict[str, dict[str, object]] = {
    "cpop": {
        "genre_id": "cpop",
        "family_id": "pop_region",
        "title_zh": "华语流行",
        "netease_playlists": ("wy:3778678", "wy:3779629", "wy:19723756"),
        "qq_toplists": (26, 27, 5, 62),
        "search_seeds": (
            "周杰伦 晴天",
            "林俊杰 江南",
            "陈奕迅 十年",
            "王菲 匆匆那年",
            "孙燕姿 遇见",
            "邓紫棋 泡沫",
        ),
        "quality_preference": "lossless",
        "hifi_priority": False,
    },
    "cantopop": {
        "genre_id": "cantopop",
        "family_id": "pop_region",
        "title_zh": "粤语港乐",
        "netease_playlists": ("wy:21845217", "wy:3778678"),
        "qq_toplists": (59, 26),
        "search_seeds": (
            "Beyond 海阔天空",
            "陈奕迅 富士山下",
            "张国荣 风继续吹",
            "张学友 遥远的她",
            "陈慧娴 千千阙歌",
            "林忆莲 至少还有你",
        ),
        "quality_preference": "lossless",
        "hifi_priority": True,
    },
    "western_pop": {
        "genre_id": "western_pop",
        "family_id": "pop_region",
        "title_zh": "欧美流行",
        "netease_playlists": ("wy:2809513713", "wy:60198", "wy:180106"),
        "qq_toplists": (3, 108),
        "search_seeds": (
            "Adele Rolling in the Deep",
            "Taylor Swift Cruel Summer",
            "The Weeknd Blinding Lights",
            "Bruno Mars Just the Way You Are",
            "Billie Eilish Birds of a Feather",
            "Coldplay Viva La Vida",
        ),
        "quality_preference": "lossless",
        "hifi_priority": False,
    },
    "jpop": {
        "genre_id": "jpop",
        "family_id": "pop_region",
        "title_zh": "J-Pop 日音",
        "netease_playlists": ("wy:5059644681", "wy:60131"),
        "qq_toplists": (17,),
        "search_seeds": (
            "宇多田光 First Love",
            "米津玄师 Lemon",
            "YOASOBI 夜に駆ける",
            "玉置浩二 行かないで",
            "Official髭男dism Pretender",
            "藤井风 死ぬのがいいわ",
        ),
        "quality_preference": "lossless",
        "hifi_priority": False,
    },
    "kpop": {
        "genre_id": "kpop",
        "family_id": "pop_region",
        "title_zh": "K-Pop 韩流",
        "netease_playlists": ("wy:745956260", "wy:3778678"),
        "qq_toplists": (16,),
        "search_seeds": (
            "IU Through the Night",
            "NewJeans Ditto",
            "Taeyeon Fine",
            "AKMU How can I love the heartbreak",
            "BLACKPINK Lovesick Girls",
            "BIGBANG HARU HARU",
        ),
        "quality_preference": "lossless",
        "hifi_priority": False,
    },
    "indie": {
        "genre_id": "indie",
        "family_id": "pop_region",
        "title_zh": "独立音乐",
        "netease_playlists": ("wy:2884035", "wy:5059633707"),
        "qq_toplists": (52, 62),
        "search_seeds": (
            "万能青年旅店 杀死那个石家庄人",
            "草东没有派对 大风吹",
            "落日飞车 My Jinji",
            "告五人 披星戴月的想你",
            "陈粒 奇妙能力歌",
            "Radiohead Creep",
        ),
        "quality_preference": "lossless",
        "hifi_priority": True,
    },
    "classical": {
        "genre_id": "classical",
        "family_id": "hifi_instrumental",
        "title_zh": "古典交响",
        "netease_playlists": ("wy:71384707",),
        "qq_toplists": (26,),
        "search_seeds": (
            "Karajan Beethoven Symphony No. 9",
            "Vivaldi The Four Seasons Spring",
            "Tchaikovsky Swan Lake Suite",
            "Debussy Clair de Lune",
            "Mahler Symphony No. 5 Adagietto",
            "Rachmaninoff Piano Concerto No. 2",
        ),
        "quality_preference": "hires",
        "hifi_priority": True,
    },
    "jazz_blues": {
        "genre_id": "jazz_blues",
        "family_id": "hifi_instrumental",
        "title_zh": "爵士蓝调",
        "netease_playlists": ("wy:71384707", "wy:2809513713"),
        "qq_toplists": (3,),
        "search_seeds": (
            "Miles Davis So What",
            "Bill Evans Waltz for Debby",
            "Dave Brubeck Take Five",
            "Diana Krall The Look of Love",
            "Norah Jones Don't Know Why",
            "Chet Baker Autumn Leaves",
        ),
        "quality_preference": "hires",
        "hifi_priority": True,
    },
    "audiophile_vocal": {
        "genre_id": "audiophile_vocal",
        "family_id": "hifi_instrumental",
        "title_zh": "发烧人声",
        "netease_playlists": ("wy:71384707", "wy:3778678"),
        "qq_toplists": (26, 59),
        "search_seeds": (
            "蔡琴 渡口",
            "王菲 天空",
            "赵鹏 船歌",
            "陈洁丽 一水隔天涯",
            "童丽 烟花三月",
            "邓丽君 月亮代表我的心",
        ),
        "quality_preference": "hires",
        "hifi_priority": True,
    },
    "new_age_ambient": {
        "genre_id": "new_age_ambient",
        "family_id": "hifi_instrumental",
        "title_zh": "纯音新世纪",
        "netease_playlists": ("wy:71384707",),
        "qq_toplists": (29,),
        "search_seeds": (
            "坂本龙一 Merry Christmas Mr. Lawrence",
            "久石让 Summer",
            "Bandari Annie's Wonderland",
            "Secret Garden Song from a Secret Garden",
            "Yiruma River Flows in You",
            "Brian Eno An Ending Ascent",
        ),
        "quality_preference": "hires",
        "hifi_priority": True,
    },
    "chamber_solo": {
        "genre_id": "chamber_solo",
        "family_id": "hifi_instrumental",
        "title_zh": "室内乐独奏",
        "netease_playlists": ("wy:71384707",),
        "qq_toplists": (29,),
        "search_seeds": (
            "Yo-Yo Ma Bach Cello Suite No. 1",
            "Martha Argerich Chopin Nocturne",
            "Hilary Hahn Bach Violin Partita",
            "Glenn Gould Goldberg Variations",
            "Yuja Wang Liszt La Campanella",
            "Paganini Caprice No. 24",
        ),
        "quality_preference": "hires",
        "hifi_priority": True,
    },
    "live_soundboard": {
        "genre_id": "live_soundboard",
        "family_id": "hifi_instrumental",
        "title_zh": "现场无损",
        "netease_playlists": ("wy:5059633707", "wy:2809513713"),
        "qq_toplists": (3, 26),
        "search_seeds": (
            "Eagles Hotel California Live 1994",
            "Eric Clapton Tears in Heaven Unplugged",
            "Nirvana The Man Who Sold the World Unplugged",
            "John Mayer Slow Dancing in a Burning Room Live",
            "陈奕迅 浮夸 演唱会",
            "张学友 饿狼传说 Live",
        ),
        "quality_preference": "hires",
        "hifi_priority": True,
    },
    "rock_metal": {
        "genre_id": "rock_metal",
        "family_id": "rock_groove",
        "title_zh": "摇滚金属",
        "netease_playlists": ("wy:5059633707", "wy:2809513713"),
        "qq_toplists": (3, 52),
        "search_seeds": (
            "Pink Floyd Comfortably Numb",
            "Queen Bohemian Rhapsody",
            "许巍 蓝莲花",
            "Beyond 光辉岁月",
            "Dire Straits Sultans of Swing",
            "Metallica Nothing Else Matters",
        ),
        "quality_preference": "lossless",
        "hifi_priority": True,
    },
    "folk_acoustic": {
        "genre_id": "folk_acoustic",
        "family_id": "rock_groove",
        "title_zh": "民谣原声",
        "netease_playlists": ("wy:5059661515", "wy:2884035"),
        "qq_toplists": (52, 5),
        "search_seeds": (
            "赵雷 成都",
            "毛不易 消愁",
            "李健 贝加尔湖畔",
            "朴树 平凡之路",
            "李宗盛 山丘",
            "Simon Garfunkel The Sound of Silence",
        ),
        "quality_preference": "lossless",
        "hifi_priority": True,
    },
    "rnb_soul": {
        "genre_id": "rnb_soul",
        "family_id": "rock_groove",
        "title_zh": "R&B 灵魂乐",
        "netease_playlists": ("wy:2809513713", "wy:3778678"),
        "qq_toplists": (3, 26),
        "search_seeds": (
            "陶喆 爱很简单",
            "方大同 爱爱爱",
            "袁娅维 说散就散",
            "Frank Ocean Pink White",
            "Alicia Keys If I Ain't Got You",
            "Daniel Caesar Best Part",
        ),
        "quality_preference": "lossless",
        "hifi_priority": False,
    },
    "hiphop": {
        "genre_id": "hiphop",
        "family_id": "rock_groove",
        "title_zh": "说唱嘻哈",
        "netease_playlists": ("wy:991319590", "wy:60198"),
        "qq_toplists": (58, 3),
        "search_seeds": (
            "Kendrick Lamar HUMBLE",
            "Eminem Lose Yourself",
            "热狗 差不多先生",
            "GAI 沧海一声笑",
            "法老 亲密爱人",
            "Nujabes Feather",
        ),
        "quality_preference": "lossless",
        "hifi_priority": False,
    },
    "edm_synthwave": {
        "genre_id": "edm_synthwave",
        "family_id": "rock_groove",
        "title_zh": "电子合成器",
        "netease_playlists": ("wy:1978921795", "wy:3812895"),
        "qq_toplists": (57, 3),
        "search_seeds": (
            "Daft Punk Instant Crush",
            "Daft Punk Get Lucky",
            "LAWA 火花",
            "Kavinsky Nightcall",
            "Alan Walker Faded",
            "Avicii Wake Me Up",
        ),
        "quality_preference": "hires",
        "hifi_priority": True,
    },
    "city_pop_funk": {
        "genre_id": "city_pop_funk",
        "family_id": "rock_groove",
        "title_zh": "City Pop 放克",
        "netease_playlists": ("wy:5059644681", "wy:1978921795"),
        "qq_toplists": (17, 57),
        "search_seeds": (
            "竹内玛莉亚 Plastic Love",
            "松原美纪 Stay With Me",
            "山下达郎 Ride on Time",
            "杏里 Remember Summer Days",
            "Vulfpeck Dean Town",
            "Jamiroquai Virtual Insanity",
        ),
        "quality_preference": "hires",
        "hifi_priority": True,
    },
    "guofeng_folk": {
        "genre_id": "guofeng_folk",
        "family_id": "eastern_screen",
        "title_zh": "国风民乐",
        "netease_playlists": ("wy:5059642708", "wy:71384707"),
        "qq_toplists": (65, 5),
        "search_seeds": (
            "林海 琵琶语",
            "周杰伦 青花瓷",
            "周深 大鱼",
            "谭盾 卧虎藏龙",
            "方锦龙 十面埋伏",
            "霍尊 卷珠帘",
        ),
        "quality_preference": "hires",
        "hifi_priority": True,
    },
    "gufeng_opera": {
        "genre_id": "gufeng_opera",
        "family_id": "eastern_screen",
        "title_zh": "古风戏腔",
        "netease_playlists": ("wy:5059642708",),
        "qq_toplists": (65, 26),
        "search_seeds": (
            "李玉刚 新贵妃醉酒",
            "赤伶 戏腔",
            "银临 锦鲤抄",
            "河图 倾尽天下",
            "许嵩 清明雨上",
            "胡彦斌 红颜",
        ),
        "quality_preference": "lossless",
        "hifi_priority": False,
    },
    "ost_score": {
        "genre_id": "ost_score",
        "family_id": "eastern_screen",
        "title_zh": "影视原声",
        "netease_playlists": ("wy:71384707", "wy:3778678"),
        "qq_toplists": (29,),
        "search_seeds": (
            "Hans Zimmer Time",
            "Hans Zimmer Cornfield Chase",
            "久石让 天空之城",
            "Ennio Morricone Cinema Paradiso",
            "Ramin Djawadi Light of the Seven",
            "Celine Dion My Heart Will Go On",
        ),
        "quality_preference": "hires",
        "hifi_priority": True,
    },
    "acg_anime": {
        "genre_id": "acg_anime",
        "family_id": "eastern_screen",
        "title_zh": "ACG 动漫",
        "netease_playlists": ("wy:71385702", "wy:5059644681"),
        "qq_toplists": (72, 17),
        "search_seeds": (
            "RADWIMPS 前前前世",
            "泽野弘之 aLIEz",
            "Aimer Brave Shine",
            "LiSA 紅蓮華",
            "YOASOBI アイドル",
            "梶浦由记 Swordland",
        ),
        "quality_preference": "lossless",
        "hifi_priority": False,
    },
    "game_ost": {
        "genre_id": "game_ost",
        "family_id": "eastern_screen",
        "title_zh": "游戏交响",
        "netease_playlists": ("wy:71385702", "wy:71384707"),
        "qq_toplists": (72, 29),
        "search_seeds": (
            "陈致逸 璃月",
            "植松伸夫 Zanarkand",
            "冈部启一 Weight of the World",
            "Christopher Larkin Greenpath",
            "Jeremy Soule Secunda",
            "黑神话悟空 云宫迅音",
        ),
        "quality_preference": "hires",
        "hifi_priority": True,
    },
    "podcast": {
        "genre_id": "podcast",
        "family_id": "eastern_screen",
        "title_zh": "有声播客",
        "netease_playlists": ("wy:2884035",),
        "qq_toplists": (75,),
        "search_seeds": (
            "内核恐慌",
            "故事FM",
            "疯投圈",
            "忽左忽右",
            "声动早咖啡",
            "随机波动",
        ),
        "quality_preference": "exhigh",
        "hifi_priority": False,
    },
}


def get_genre_discovery_seeds(genre_id: str) -> dict[str, object] | None:
    """按曲风 ID 返回对应的网易云/QQ 榜单与无损搜索种子；未知曲风返回 None。"""
    key = str(genre_id or "").strip().lower()
    entry = GENRE_PLAYLIST_DISCOVERY_MAP.get(key)
    return dict(entry) if entry is not None else None


@dataclass(frozen=True)
class CuratedPlaylist:
    """24 曲风乐库精选歌单与官方榜单描述符（免登录即播）。"""

    playlist_id: str
    title: str
    subtitle: str
    source: str                         # 'qq' | 'wy' | 'ia_lma' | 'podcast'
    genre_ids: tuple[str, ...]
    tags: tuple[str, ...] = ()
    toplist_id: int = 0                 # QQ 音乐官方榜 ID（>0 表示官方实时榜）
    playlist_url: str = ""              # 网易云/QQ 公开歌单地址或播客 RSS 地址
    search_query: str = ""              # 主搜索种子（实时兜底）
    seed_queries: tuple[str, ...] = ()  # 精选多曲目种子列表
    category: str = "all"               # 兼容旧分类标识
    badge: str = "无损精选"
    cover_url: str = ""
    rss_url: str = ""

    @property
    def card_id(self) -> str:
        return self.playlist_id

    @property
    def genre_id(self) -> str:
        return self.genre_ids[0] if self.genre_ids else ""

    @property
    def qq_top_id(self) -> int:
        return int(self.toplist_id) if self.source == "qq" and self.toplist_id > 0 else 0

    @property
    def seed_query(self) -> str:
        return self.search_query or (self.seed_queries[0] if self.seed_queries else self.title)

    @property
    def is_playable(self) -> bool:
        return bool(
            (self.source == "qq" and self.toplist_id > 0)
            or self.playlist_url.strip()
            or self.rss_url.strip()
            or self.search_query.strip()
            or self.seed_queries
        )

    def to_card_dict(self) -> dict[str, object]:
        return {
            "card_id": self.playlist_id,
            "source": self.source,
            "title": self.title,
            "subtitle": self.subtitle,
            "category": self.category,
            "cover_url": self.cover_url,
            "badge": self.badge,
            "playlist_url": self.playlist_url,
            "seed_query": self.seed_query,
            "qq_top_id": self.qq_top_id,
            "seed_queries": self.seed_queries,
            "rss_url": self.rss_url,
            "genre_id": self.genre_id,
        }


# ---------------------------------------------------------------------------
# 24-Genre Rich Curated Playlists & Official Charts (5-8 playable lists/genre)
# ---------------------------------------------------------------------------

CURATED_MUSIC_PLAYLISTS: tuple[CuratedPlaylist, ...] = (
    # ==================== 1. cpop (华语流行) ====================
    CuratedPlaylist(
        playlist_id="cpop-qq-hot",
        title="QQ音乐热歌榜",
        subtitle="QQ音乐官方实时热歌 · 全网华语人气单曲",
        source="qq",
        genre_ids=("cpop",),
        tags=("华语", "官方榜", "热歌"),
        toplist_id=26,
        search_query="周杰伦 晴天",
        seed_queries=(
            "周杰伦 晴天",
            "林俊杰 江南",
            "陈奕迅 十年",
            "邓紫棋 泡沫",
            "孙燕姿 遇见",
            "毛不易 消愁",
        ),
        category="hot",
        badge="官方热歌榜",
    ),
    CuratedPlaylist(
        playlist_id="cpop-wy-hot",
        title="网易云热歌榜",
        subtitle="云村全站热播榜 · 实时更新华语热门曲目",
        source="wy",
        genre_ids=("cpop",),
        tags=("华语", "网易云", "官方榜"),
        playlist_url="https://music.163.com/playlist?id=3778678",
        search_query="陈奕迅 十年",
        seed_queries=(
            "陈奕迅 十年",
            "周杰伦 七里香",
            "林俊杰 修炼爱情",
            "王菲 匆匆那年",
            "薛之谦 演员",
            "周深 大鱼",
        ),
        category="hot",
        badge="官方热榜",
    ),
    CuratedPlaylist(
        playlist_id="cpop-qq-new",
        title="华语新歌速递榜",
        subtitle="官方每日新歌速递 · 无损流行单曲",
        source="qq",
        genre_ids=("cpop",),
        tags=("华语", "新歌", "官方榜"),
        toplist_id=27,
        search_query="周深 小美满",
        seed_queries=(
            "周深 小美满",
            "毛不易 无名的人",
            "汪苏泷 像晴天像雨天",
            "单依纯 永不失联的爱",
            "林俊杰 愿与愁",
            "邓紫棋 光年之外",
        ),
        category="new",
        badge="官方新歌榜",
    ),
    CuratedPlaylist(
        playlist_id="cpop-qq-mainland",
        title="内地巅峰金曲榜",
        subtitle="内地华语实力唱将与高口碑热播单曲",
        source="qq",
        genre_ids=("cpop",),
        tags=("华语", "内地", "官方榜"),
        toplist_id=5,
        search_query="毛不易 消愁",
        seed_queries=(
            "毛不易 消愁",
            "周深 大鱼",
            "李荣浩 年少有为",
            "张靓颖 画心",
            "郁可唯 时间煮雨",
            "张杰 这就是爱",
        ),
        category="mandopop",
        badge="内地官方榜",
    ),
    CuratedPlaylist(
        playlist_id="cpop-qq-taiwan",
        title="台湾华语精选榜",
        subtitle="台湾流行金曲、抒情男声与独立唱作榜",
        source="qq",
        genre_ids=("cpop",),
        tags=("华语", "台湾", "官方榜"),
        toplist_id=62,
        search_query="田馥甄 小幸运",
        seed_queries=(
            "田馥甄 小幸运",
            "林宥嘉 说谎",
            "周兴哲 以后别做朋友",
            "梁静茹 勇气",
            "张惠妹 听海",
            "蔡依林 倒带",
        ),
        category="mandopop",
        badge="台湾官方榜",
    ),
    CuratedPlaylist(
        playlist_id="cpop-decade-classics",
        title="华语十年经典人声",
        subtitle="周杰伦 / 林俊杰 / 孙燕姿 / 梁静茹 · 时代金曲选",
        source="qq",
        genre_ids=("cpop",),
        tags=("华语", "经典", "怀旧"),
        search_query="孙燕姿 遇见",
        seed_queries=(
            "周杰伦 稻香",
            "林俊杰 江南",
            "孙燕姿 遇见",
            "梁静茹 暖暖",
            "王力宏 唯一",
            "莫文蔚 阴天",
            "张韶涵 隐形的翅膀",
            "吴青峰 小情歌",
        ),
        category="mandopop",
        badge="华语金曲",
    ),
    # ==================== 2. cantopop (粤语港乐) ====================
    CuratedPlaylist(
        playlist_id="cantopop-qq-hktw",
        title="港台地区粤语热榜",
        subtitle="QQ音乐官方港台热播单曲与粤语风向标",
        source="qq",
        genre_ids=("cantopop",),
        tags=("粤语", "港乐", "官方榜"),
        toplist_id=59,
        search_query="陈奕迅 富士山下",
        seed_queries=(
            "陈奕迅 富士山下",
            "张学友 遥远的她",
            "张敬轩 樱花树下",
            "杨千嬅 可惜我是水瓶座",
            "谢安琪 喜帖街",
            "陈奕迅 明年今日",
        ),
        category="mandopop",
        badge="港台官方榜",
    ),
    CuratedPlaylist(
        playlist_id="cantopop-wy-classic",
        title="港乐黄金年代经典",
        subtitle="香港黄金时期粤语原声与殿堂级声线",
        source="wy",
        genre_ids=("cantopop",),
        tags=("粤语", "经典", "网易云"),
        playlist_url="https://music.163.com/playlist?id=21845217",
        search_query="张国荣 风继续吹",
        seed_queries=(
            "张国荣 风继续吹",
            "陈百强 偏偏喜欢你",
            "谭咏麟 讲不出再见",
            "梅艳芳 女人花",
            "陈慧娴 千千阙歌",
            "林子祥 男儿当自强",
        ),
        category="mandopop",
        badge="经典粤语",
    ),
    CuratedPlaylist(
        playlist_id="cantopop-golden-ballads",
        title="80/90 粤语深情金曲",
        subtitle="张学友 / 王菲 / 林忆莲 / 陈慧娴 · 经典情歌",
        source="qq",
        genre_ids=("cantopop",),
        tags=("粤语", "情歌", "80/90"),
        search_query="陈慧娴 千千阙歌",
        seed_queries=(
            "张学友 每天爱你多一些",
            "王菲 约定",
            "林忆莲 至少还有你",
            "陈慧娴 千千阙歌",
            "李克勤 红日",
            "陈百强 一生何求",
            "关淑怡 难得有情人",
            "许冠杰 沧海一声笑",
        ),
        category="mandopop",
        badge="粤语精选",
    ),
    CuratedPlaylist(
        playlist_id="cantopop-hk-bands",
        title="香港乐队与红馆摇滚",
        subtitle="Beyond / 达明一派 / 谢霆锋 · 粤语摇滚力量",
        source="qq",
        genre_ids=("cantopop", "rock_metal"),
        tags=("粤语", "乐队", "摇滚"),
        search_query="Beyond 海阔天空",
        seed_queries=(
            "Beyond 海阔天空",
            "Beyond 光辉岁月",
            "Beyond 喜欢你",
            "谢霆锋 活着VIVA",
            "郑中基 无赖",
            "古巨基 爱得太迟",
        ),
        category="mandopop",
        badge="港乐乐队",
    ),
    CuratedPlaylist(
        playlist_id="cantopop-modern-hk",
        title="新世代港乐与深夜电台",
        subtitle="陈奕迅 / 张敬轩 / 容祖儿 / 杨千嬅 · 现代港乐",
        source="wy",
        genre_ids=("cantopop",),
        tags=("粤语", "现代港乐", "抒情"),
        search_query="张敬轩 樱花树下",
        seed_queries=(
            "陈奕迅 浮夸",
            "张敬轩 樱花树下",
            "容祖儿 挥着翅膀的女孩",
            "杨千嬅 少女的祈祷",
            "陈奕迅 K歌之王",
            "卢冠廷 一生所爱",
        ),
        category="mandopop",
        badge="港乐精选",
    ),
    # ==================== 3. western_pop (欧美流行) ====================
    CuratedPlaylist(
        playlist_id="western-qq-pop",
        title="欧美流行热歌榜",
        subtitle="QQ音乐欧美官方热歌 · 全球流行单曲精选",
        source="qq",
        genre_ids=("western_pop",),
        tags=("欧美", "官方榜", "流行"),
        toplist_id=3,
        search_query="The Weeknd Blinding Lights",
        seed_queries=(
            "The Weeknd Blinding Lights",
            "Taylor Swift Cruel Summer",
            "Billie Eilish Birds of a Feather",
            "Dua Lipa Levitating",
            "Bruno Mars Just the Way You Are",
            "Coldplay Viva La Vida",
        ),
        category="pop",
        badge="欧美官方榜",
    ),
    CuratedPlaylist(
        playlist_id="western-wy-hot",
        title="云音乐欧美热歌榜",
        subtitle="网易云欧美流行高口碑单曲与新热金曲",
        source="wy",
        genre_ids=("western_pop",),
        tags=("欧美", "网易云", "官方榜"),
        playlist_url="https://music.163.com/playlist?id=2809513713",
        search_query="Taylor Swift Cruel Summer",
        seed_queries=(
            "Taylor Swift Cruel Summer",
            "Adele Rolling in the Deep",
            "Ed Sheeran Shape of You",
            "Ariana Grande 7 rings",
            "Charlie Puth Attention",
            "Harry Styles As It Was",
        ),
        category="pop",
        badge="欧美热榜",
    ),
    CuratedPlaylist(
        playlist_id="western-billboard-hot",
        title="美国 Billboard 单曲榜",
        subtitle="北美公告牌流行热门单曲风向标",
        source="wy",
        genre_ids=("western_pop",),
        tags=("欧美", "Billboard", "排行榜"),
        playlist_url="https://music.163.com/playlist?id=60198",
        search_query="Adele Rolling in the Deep",
        seed_queries=(
            "Adele Rolling in the Deep",
            "Olivia Rodrigo drivers license",
            "Lady Gaga Bad Romance",
            "Katy Perry Firework",
            "Maroon 5 Sugar",
            "Imagine Dragons Believer",
        ),
        category="pop",
        badge="Billboard",
    ),
    CuratedPlaylist(
        playlist_id="western-uk-official",
        title="英国 UK 流行单曲榜",
        subtitle="英伦流行唱作、格莱美热单与欧陆旋律",
        source="wy",
        genre_ids=("western_pop",),
        tags=("欧美", "英伦", "排行榜"),
        playlist_url="https://music.163.com/playlist?id=180106",
        search_query="Coldplay Yellow",
        seed_queries=(
            "Coldplay Yellow",
            "Adele Someone Like You",
            "Ed Sheeran Perfect",
            "Sam Smith Stay With Me",
            "Dua Lipa Don't Start Now",
            "Sia Chandelier",
        ),
        category="pop",
        badge="UK 排行",
    ),
    CuratedPlaylist(
        playlist_id="western-diva-ballads",
        title="欧美实力唱将抒情集",
        subtitle="Adele / Celine Dion / Lana Del Rey · 质感声线",
        source="qq",
        genre_ids=("western_pop",),
        tags=("欧美", "抒情", "人声"),
        search_query="Adele Easy on Me",
        seed_queries=(
            "Adele Easy on Me",
            "Celine Dion My Heart Will Go On",
            "Lana Del Rey Young and Beautiful",
            "Billie Eilish lovely",
            "Sam Smith Writing's on the Wall",
            "Lady Gaga Shallow",
            "Sia Unstoppable",
            "Rihanna Diamonds",
        ),
        category="pop",
        badge="欧美精选",
    ),
    CuratedPlaylist(
        playlist_id="western-dance-retro",
        title="欧美节奏舞曲与流行传奇",
        subtitle="Michael Jackson / Bruno Mars / Dua Lipa · 流行律动",
        source="qq",
        genre_ids=("western_pop",),
        tags=("欧美", "舞曲", "传奇"),
        search_query="Michael Jackson Billie Jean",
        seed_queries=(
            "Michael Jackson Billie Jean",
            "Michael Jackson Beat It",
            "Bruno Mars Uptown Funk",
            "Dua Lipa Physical",
            "Justin Bieber Peaches",
            "Madonna Like a Prayer",
            "Rihanna Umbrella",
            "Taylor Swift Style",
        ),
        category="pop",
        badge="节奏金曲",
    ),
    # ==================== 4. jpop (J-Pop 日音) ====================
    CuratedPlaylist(
        playlist_id="jpop-qq-oricon",
        title="日本 Oricon 日音榜",
        subtitle="日系流行与人气单曲官方实时榜单",
        source="qq",
        genre_ids=("jpop",),
        tags=("日音", "Oricon", "官方榜"),
        toplist_id=17,
        search_query="米津玄师 Lemon",
        seed_queries=(
            "米津玄师 Lemon",
            "YOASOBI 夜に駆ける",
            "Official髭男dism Pretender",
            "宇多田光 First Love",
            "藤井风 死ぬのがいいわ",
            "Aimyon Marigold",
        ),
        category="pop",
        badge="日系官方榜",
    ),
    CuratedPlaylist(
        playlist_id="jpop-wy-oricon",
        title="日本公信榜热播精选",
        subtitle="东京流行金曲与日本榜单实时人气单曲",
        source="wy",
        genre_ids=("jpop",),
        tags=("日音", "公信榜", "网易云"),
        playlist_url="https://music.163.com/playlist?id=60131",
        search_query="YOASOBI 夜に駆ける",
        seed_queries=(
            "YOASOBI 夜に駆ける",
            "米津玄师 Kick Back",
            "King Gnu 白日",
            "Vaundy 怪獣の花唄",
            "Official髭男dism Subtitle",
            "菅田将晖 虹",
        ),
        category="pop",
        badge="日本公信榜",
    ),
    CuratedPlaylist(
        playlist_id="jpop-wy-hits",
        title="云音乐日语流行热榜",
        subtitle="日系高分流行、乐队单曲与唱作精选",
        source="wy",
        genre_ids=("jpop",),
        tags=("日音", "日语", "官方榜"),
        playlist_url="https://music.163.com/playlist?id=5059644681",
        search_query="Official髭男dism Pretender",
        seed_queries=(
            "Official髭男dism Pretender",
            "米津玄师 Flamingo",
            "YOASOBI 群青",
            "宇多田光 Automatic",
            "椎名林檎 丸之内虐待狂",
            "生物股长 青鸟",
        ),
        category="pop",
        badge="日语热榜",
    ),
    CuratedPlaylist(
        playlist_id="jpop-heisei-classics",
        title="平成日音经典与深情歌姬",
        subtitle="宇多田光 / 玉置浩二 / 中岛美雪 / 滨崎步",
        source="qq",
        genre_ids=("jpop",),
        tags=("日音", "平成", "经典"),
        search_query="宇多田光 First Love",
        seed_queries=(
            "宇多田光 First Love",
            "玉置浩二 行かないで",
            "中岛美雪 银の龍の背に乗って",
            "滨崎步 Dearest",
            "仓木麻衣 Time after time",
            "椎名林檎 罪与罚",
            "东京事变 群青日和",
            "宇多田光 Prisoner of Love",
        ),
        category="pop",
        badge="平成经典",
    ),
    CuratedPlaylist(
        playlist_id="jpop-reiwa-bands",
        title="令和新锐日音与东京乐队",
        subtitle="藤井风 / King Gnu / Vaundy / Aimyon · 新声力量",
        source="wy",
        genre_ids=("jpop",),
        tags=("日音", "令和", "乐队"),
        search_query="藤井风 死ぬのがいいわ",
        seed_queries=(
            "藤井风 死ぬのがいいわ",
            "藤井风 きらり",
            "King Gnu 白日",
            "Vaundy 踊り子",
            "Aimyon 裸の心",
            "米津玄师 Pale Blue",
            "YOASOBI 怪物",
            "菅田将晖 まちがいさがし",
        ),
        category="pop",
        badge="令和新声",
    ),
    CuratedPlaylist(
        playlist_id="jpop-tokyo-midnight",
        title="东京深夜日系唱作人",
        subtitle="椎名林檎 / 藤井风 / 玉置浩二 · 深夜都市氛围",
        source="wy",
        genre_ids=("jpop",),
        tags=("日音", "深夜", "唱作"),
        search_query="椎名林檎 丸之内虐待狂",
        seed_queries=(
            "椎名林檎 丸之内虐待狂",
            "玉置浩二 Friend",
            "Aimyon 爱を伝えたいだとか",
            "中岛美雪 骑在银龙的背上",
            "米津玄师 打上花火",
            "宇多田光 One Last Kiss",
        ),
        category="pop",
        badge="日音夜色",
    ),
    # ==================== 5. kpop (K-Pop 韩流) ====================
    CuratedPlaylist(
        playlist_id="kpop-melon-hot",
        title="韩国 Melon 热歌榜",
        subtitle="韩流实时热门单曲与人气偶像官方榜单",
        source="qq",
        genre_ids=("kpop",),
        tags=("韩流", "Melon", "官方榜"),
        toplist_id=16,
        search_query="IU Blueming",
        seed_queries=(
            "IU Blueming",
            "NewJeans Ditto",
            "aespa Supernova",
            "BLACKPINK Lovesick Girls",
            "BTS Dynamite",
            "IVE Love Dive",
        ),
        category="pop",
        badge="韩流官方榜",
    ),
    CuratedPlaylist(
        playlist_id="kpop-wy-korea",
        title="云音乐韩语热歌榜",
        subtitle="韩国流行新曲与热门女团男团精选榜单",
        source="wy",
        genre_ids=("kpop",),
        tags=("韩流", "韩语", "网易云"),
        playlist_url="https://music.163.com/playlist?id=745956260",
        search_query="NewJeans Ditto",
        seed_queries=(
            "NewJeans Ditto",
            "IU Celebrity",
            "LE SSERAFIM ANTIFRAGILE",
            "SEVENTEEN Super",
            "Taeyeon Fine",
            "AKMU How can I love the heartbreak",
        ),
        category="pop",
        badge="韩语热榜",
    ),
    CuratedPlaylist(
        playlist_id="kpop-girl-groups",
        title="K-Pop 精选女团主打",
        subtitle="NewJeans / BLACKPINK / aespa / IVE / TWICE",
        source="qq",
        genre_ids=("kpop",),
        tags=("韩流", "女团", "主打"),
        search_query="NewJeans Hype Boy",
        seed_queries=(
            "NewJeans Hype Boy",
            "NewJeans Attention",
            "BLACKPINK How You Like That",
            "aespa Supernova",
            "TWICE What is Love",
            "IVE I AM",
            "LE SSERAFIM Perfect Night",
            "aespa Next Level",
        ),
        category="pop",
        badge="女团主打",
    ),
    CuratedPlaylist(
        playlist_id="kpop-boy-groups",
        title="K-Pop 男团舞台金曲",
        subtitle="BIGBANG / BTS / EXO / SEVENTEEN / Stray Kids",
        source="qq",
        genre_ids=("kpop",),
        tags=("韩流", "男团", "舞台"),
        search_query="BIGBANG HARU HARU",
        seed_queries=(
            "BIGBANG HARU HARU",
            "BIGBANG BANG BANG BANG",
            "BTS Spring Day",
            "BTS Dynamite",
            "EXO Growl",
            "EXO Love Shot",
            "SEVENTEEN Very Nice",
            "Stray Kids God's Menu",
        ),
        category="pop",
        badge="男团金曲",
    ),
    CuratedPlaylist(
        playlist_id="kpop-kdrama-ost",
        title="韩剧 OST 精选原声",
        subtitle="鬼怪 / 请回答1988 / 爱的迫降 · 经典韩剧原声",
        source="wy",
        genre_ids=("kpop", "ost_score"),
        tags=("韩流", "韩剧", "OST"),
        search_query="Chanyeol Punch Stay With Me",
        seed_queries=(
            "Chanyeol Punch Stay With Me",
            "Crush Beautiful",
            "IU Give You My Heart",
            "Taeyeon All About You",
            "Ailee I Will Go to You Like the First Snow",
            "Gummy You Are My Everything",
            "Lyn My Destiny",
            "Jo Jung Suk Aloha",
        ),
        category="ost",
        badge="韩剧原声",
    ),
    CuratedPlaylist(
        playlist_id="kpop-seoul-krnb",
        title="首尔 K-R&B 都市夜曲",
        subtitle="IU / Taeyeon / AKMU / Crush / Heize · 首尔夜色",
        source="wy",
        genre_ids=("kpop", "rnb_soul"),
        tags=("韩流", "K-R&B", "深夜"),
        search_query="IU Through the Night",
        seed_queries=(
            "IU Through the Night",
            "Taeyeon Fine",
            "AKMU How can I love the heartbreak",
            "DEAN Instagram",
            "Heize You Clouds Rain",
            "Crush Sofa",
            "Zion.T Yanghwa BRDG",
            "NewJeans OMG",
        ),
        category="pop",
        badge="首尔夜曲",
    ),
    # ==================== 6. indie (独立音乐) ====================
    CuratedPlaylist(
        playlist_id="indie-wy-original",
        title="网易云原创独立榜",
        subtitle="华语独立乐队与原创音乐人高分佳作",
        source="wy",
        genre_ids=("indie",),
        tags=("独立", "原创", "官方榜"),
        playlist_url="https://music.163.com/playlist?id=2884035",
        search_query="草东没有派对 大风吹",
        seed_queries=(
            "草东没有派对 大风吹",
            "万能青年旅店 杀死那个石家庄人",
            "落日飞车 My Jinji",
            "告五人 披星戴月的想你",
            "郭顶 水星记",
            "LAWA 火花",
        ),
        category="new",
        badge="原创官方榜",
    ),
    CuratedPlaylist(
        playlist_id="indie-qq-original",
        title="QQ音乐原创与独立榜",
        subtitle="华语独立唱作人与乐队现场口碑新声",
        source="qq",
        genre_ids=("indie",),
        tags=("独立", "QQ音乐", "官方榜"),
        toplist_id=52,
        search_query="万能青年旅店 杀死那个石家庄人",
        seed_queries=(
            "万能青年旅店 杀死那个石家庄人",
            "万能青年旅店 秦皇岛",
            "草东没有派对 山海",
            "郭顶 凄美地",
            "陈粒 奇妙能力歌",
            "房东的猫 云烟成雨",
        ),
        category="new",
        badge="独立原创榜",
    ),
    CuratedPlaylist(
        playlist_id="indie-cn-bands",
        title="华语独立乐队代表作",
        subtitle="万能青年旅店 / 草东没有派对 / 落日飞车 / LAWA",
        source="wy",
        genre_ids=("indie",),
        tags=("独立", "乐队", "华语"),
        search_query="落日飞车 My Jinji",
        seed_queries=(
            "LAWA 火花",
            "万能青年旅店 冀西南林路行",
            "草东没有派对 烂泥",
            "落日飞车 My Jinji",
            "新裤子 你要跳舞吗",
            "告五人 爱人错过",
            "郭顶 保留",
            "海龟先生 男孩别哭",
        ),
        category="pop",
        badge="独立乐队",
    ),
    CuratedPlaylist(
        playlist_id="indie-tw-mandarin",
        title="台湾独立唱作与城市夜色",
        subtitle="告五人 / 落日飞车 / 陈绮贞 / 茄子蛋",
        source="qq",
        genre_ids=("indie",),
        tags=("独立", "台湾", "城市"),
        search_query="告五人 披星戴月的想你",
        seed_queries=(
            "告五人 披星戴月的想你",
            "陈绮贞 旅行的意义",
            "苏打绿 我好想你",
            "茄子蛋 浪子回头",
            "老王乐队 我还年轻 我还年轻",
            "deca joins 浴室",
            "椅子乐团 Rollin' On",
            "安溥 宝贝",
        ),
        category="pop",
        badge="台产独立",
    ),
    CuratedPlaylist(
        playlist_id="indie-dreampop-alt",
        title="欧美另类摇滚与梦幻流行",
        subtitle="Radiohead / Tame Impala / Beach House / The xx",
        source="wy",
        genre_ids=("indie",),
        tags=("独立", "梦幻流行", "欧美"),
        search_query="Radiohead Creep",
        seed_queries=(
            "Radiohead Creep",
            "Radiohead No Surprises",
            "Tame Impala The Less I Know the Better",
            "Cigarettes After Sex Apocalypse",
            "The xx Intro",
            "Beach House Space Song",
            "Arctic Monkeys Do I Wanna Know",
            "Men I Trust Show Me How",
        ),
        category="pop",
        badge="另类独立",
    ),
    CuratedPlaylist(
        playlist_id="indie-postrock-scene",
        title="器乐后摇与氛围实验",
        subtitle="惘闻 / Sigur Ros / Mogwai · 器乐张力与音墙",
        source="wy",
        genre_ids=("indie",),
        tags=("后摇", "器乐", "独立"),
        search_query="惘闻 垂死的岁末",
        seed_queries=(
            "惘闻 垂死的岁末",
            "Explosions in the Sky Your Hand in Mine",
            "Sigur Ros Hoppipolla",
            "Mogwai Take Me Somewhere Nice",
            "God Is an Astronaut All Is Violent All Is Bright",
            "Radiohead Paranoid Android",
        ),
        category="audiophile",
        badge="后摇精选",
    ),
    # ==================== 7. classical (古典交响) ====================
    CuratedPlaylist(
        playlist_id="classical-wy-chart",
        title="云音乐古典音乐榜",
        subtitle="古典管弦、协奏曲与爱乐乐团经典名演榜",
        source="wy",
        genre_ids=("classical",),
        tags=("古典", "交响", "官方榜"),
        playlist_url="https://music.163.com/playlist?id=71384707",
        search_query="Karajan Beethoven Symphony No. 9",
        seed_queries=(
            "Karajan Beethoven Symphony No. 9",
            "Vivaldi The Four Seasons Spring",
            "Tchaikovsky Swan Lake Suite",
            "Debussy Clair de Lune",
            "Mozart Symphony No. 40",
            "Mahler Symphony No. 5 Adagietto",
        ),
        category="audiophile",
        badge="古典官方榜",
    ),
    CuratedPlaylist(
        playlist_id="classical-symphony-masters",
        title="古典交响 · 爱乐名演集",
        subtitle="卡拉扬 / 柏林爱乐 / 维也纳爱乐 · 大动态交响",
        source="qq",
        genre_ids=("classical",),
        tags=("古典", "交响曲", "爱乐"),
        search_query="Beethoven Symphony No. 9 Karajan",
        seed_queries=(
            "Karajan Beethoven Symphony No. 9",
            "Berlin Philharmonic Tchaikovsky Symphony No. 6",
            "Mahler Symphony No. 5 Adagietto",
            "Dvorak Symphony No. 9 From the New World",
            "Mozart Symphony No. 40 in G Minor",
            "Beethoven Symphony No. 5 in C Minor",
            "Brahms Symphony No. 4",
            "Ravel Bolero",
        ),
        category="audiophile",
        badge="交响名演",
    ),
    CuratedPlaylist(
        playlist_id="classical-baroque-strings",
        title="巴洛克弦乐与维瓦尔第",
        subtitle="维瓦尔第四季 / 巴赫勃兰登堡 / 帕赫贝尔卡农",
        source="qq",
        genre_ids=("classical",),
        tags=("巴洛克", "弦乐", "古典"),
        search_query="Vivaldi The Four Seasons Spring",
        seed_queries=(
            "Vivaldi The Four Seasons Spring",
            "Vivaldi The Four Seasons Winter",
            "Bach Brandenburg Concerto No. 3",
            "Bach Air on the G String",
            "Pachelbel Canon in D",
            "Handel Water Music",
            "Albinoni Adagio in G Minor",
            "Bach Toccata and Fugue in D Minor",
        ),
        category="audiophile",
        badge="巴洛克精选",
    ),
    CuratedPlaylist(
        playlist_id="classical-romantic-concertos",
        title="浪漫派协奏曲与管弦诗",
        subtitle="拉赫玛尼诺夫 / 柴可夫斯基 / 肖邦 · 浪漫华章",
        source="wy",
        genre_ids=("classical",),
        tags=("浪漫派", "协奏曲", "古典"),
        search_query="Rachmaninoff Piano Concerto No. 2",
        seed_queries=(
            "Rachmaninoff Piano Concerto No. 2",
            "Tchaikovsky Piano Concerto No. 1",
            "Tchaikovsky Swan Lake Suite",
            "Mendelssohn Violin Concerto in E Minor",
            "Grieg Peer Gynt Morning Mood",
            "Saint-Saens The Carnival of the Animals",
            "Elgar Enigma Variations Nimrod",
            "Sibelius Finlandia",
        ),
        category="audiophile",
        badge="浪漫协奏",
    ),
    CuratedPlaylist(
        playlist_id="classical-impressionist",
        title="德彪西与印象派音画",
        subtitle="德彪西 / 拉威尔 / 萨蒂 · 光影与色彩交织",
        source="wy",
        genre_ids=("classical",),
        tags=("印象派", "德彪西", "管弦"),
        search_query="Debussy Clair de Lune",
        seed_queries=(
            "Debussy Clair de Lune",
            "Debussy La Mer",
            "Debussy Arabesque No. 1",
            "Ravel Pavane pour une infante defunte",
            "Erik Satie Gymnopedie No. 1",
            "Faure Pavane",
        ),
        category="audiophile",
        badge="印象派古典",
    ),
    CuratedPlaylist(
        playlist_id="classical-vienna-waltz",
        title="维也纳圆舞曲与歌剧序曲",
        subtitle="施特劳斯 / 比才 / 罗西尼 · 音乐厅经典华章",
        source="qq",
        genre_ids=("classical",),
        tags=("圆舞曲", "序曲", "音乐厅"),
        search_query="Johann Strauss The Blue Danube",
        seed_queries=(
            "Johann Strauss The Blue Danube",
            "Johann Strauss Radetzky March",
            "Bizet Carmen Suite No. 1",
            "Rossini William Tell Overture",
            "Tchaikovsky The Nutcracker Waltz of the Flowers",
            "Mozart Eine kleine Nachtmusik",
        ),
        category="audiophile",
        badge="音乐厅名曲",
    ),
    # ==================== 8. jazz_blues (爵士蓝调) ====================
    CuratedPlaylist(
        playlist_id="jazz-bluenote-midnight",
        title="午夜爵士 · Blue Note 经典",
        subtitle="Miles Davis / Bill Evans / John Coltrane / Chet Baker",
        source="qq",
        genre_ids=("jazz_blues",),
        tags=("爵士", "Blue Note", "经典"),
        search_query="Miles Davis So What",
        seed_queries=(
            "Miles Davis So What",
            "Miles Davis Blue in Green",
            "Bill Evans Waltz for Debby",
            "John Coltrane Blue Train",
            "Dave Brubeck Take Five",
            "Chet Baker Autumn Leaves",
            "Art Blakey Moanin",
            "Herbie Hancock Cantaloupe Island",
        ),
        category="audiophile",
        badge="爵士经典",
    ),
    CuratedPlaylist(
        playlist_id="jazz-vocal-velvet",
        title="丝绒爵士女声与深夜酒馆",
        subtitle="Diana Krall / Norah Jones / Ella Fitzgerald / Nina Simone",
        source="qq",
        genre_ids=("jazz_blues",),
        tags=("爵士女声", "人声", "小酒馆"),
        search_query="Diana Krall The Look of Love",
        seed_queries=(
            "Diana Krall The Look of Love",
            "Norah Jones Don't Know Why",
            "Norah Jones Come Away With Me",
            "Ella Fitzgerald Summertime",
            "Billie Holiday Strange Fruit",
            "Nina Simone Feeling Good",
            "Melody Gardot Your Heart Is as Black as Night",
            "Stacey Kent What a Wonderful World",
        ),
        category="audiophile",
        badge="爵士人声",
    ),
    CuratedPlaylist(
        playlist_id="jazz-piano-trio",
        title="爵士钢琴三重奏声场集",
        subtitle="Bill Evans / Oscar Peterson / Keith Jarrett · 器乐对话",
        source="wy",
        genre_ids=("jazz_blues",),
        tags=("爵士钢琴", "三重奏", "器乐"),
        search_query="Bill Evans Waltz for Debby",
        seed_queries=(
            "Bill Evans Waltz for Debby",
            "Bill Evans My Foolish Heart",
            "Oscar Peterson Night Train",
            "Keith Jarrett The Koln Concert",
            "Brad Mehldau Exit Music",
            "Ahmad Jamal Poinciana",
            "Thelonious Monk Round Midnight",
            "Hiromi Place to Be",
        ),
        category="audiophile",
        badge="钢琴三重奏",
    ),
    CuratedPlaylist(
        playlist_id="jazz-bossa-nova",
        title="波萨诺瓦与海岸微风",
        subtitle="Stan Getz / 小野丽莎 / Jobim · 舒缓拉丁爵士",
        source="wy",
        genre_ids=("jazz_blues",),
        tags=("波萨诺瓦", "爵士", "微风"),
        search_query="Stan Getz The Girl from Ipanema",
        seed_queries=(
            "Stan Getz The Girl from Ipanema",
            "Antonio Carlos Jobim Wave",
            "Lisa Ono Fly Me to the Moon",
            "Lisa Ono La Vie en Rose",
            "Joao Gilberto Desafinado",
            "Chet Baker Almost Blue",
        ),
        category="audiophile",
        badge="波萨诺瓦",
    ),
    CuratedPlaylist(
        playlist_id="jazz-electric-blues",
        title="芝加哥蓝调与质感布鲁斯",
        subtitle="B.B. King / Stevie Ray Vaughan / Eric Clapton",
        source="wy",
        genre_ids=("jazz_blues",),
        tags=("蓝调", "布鲁斯", "吉他"),
        search_query="B.B. King The Thrill Is Gone",
        seed_queries=(
            "B.B. King The Thrill Is Gone",
            "Stevie Ray Vaughan Tin Pan Alley",
            "Eric Clapton Wonderful Tonight",
            "Gary Moore Still Got the Blues",
            "Muddy Waters Mannish Boy",
            "Etta James At Last",
            "John Mayer Gravity",
            "Stevie Ray Vaughan Pride and Joy",
        ),
        category="pop",
        badge="蓝调精选",
    ),
    CuratedPlaylist(
        playlist_id="jazz-tokyo-kissa",
        title="东京爵士喫茶与融合爵士",
        subtitle="Ryo Fukui / Casiopea / T-Square · 复古和风爵士",
        source="wy",
        genre_ids=("jazz_blues",),
        tags=("日系爵士", "融合爵士", "东京"),
        search_query="Ryo Fukui Scenery",
        seed_queries=(
            "Ryo Fukui Scenery",
            "Ryo Fukui Early Summer",
            "Casiopea Mint Jams",
            "T-Square Truth",
            "Hiromi Spark",
            "Nujabes Luv sic",
        ),
        category="audiophile",
        badge="和风爵士",
    ),
    # ==================== 9. audiophile_vocal (发烧人声) ====================
    CuratedPlaylist(
        playlist_id="audiophile-female-ref",
        title="发烧试音 · 经典人声母带",
        subtitle="蔡琴 / 王菲 / 陈洁丽 / 童丽 · 近场人声参考",
        source="qq",
        genre_ids=("audiophile_vocal",),
        tags=("发烧人声", "试音", "无损"),
        search_query="蔡琴 渡口",
        seed_queries=(
            "蔡琴 渡口",
            "蔡琴 被遗忘的时光",
            "王菲 天空",
            "陈洁丽 一水隔天涯",
            "童丽 烟花三月",
            "邓丽君 月亮代表我的心",
            "陈洁仪 心动",
            "林忆莲 至少还有你",
        ),
        category="audiophile",
        badge="无损试音",
    ),
    CuratedPlaylist(
        playlist_id="audiophile-male-bass",
        title="男声低音炮与醇厚磁性人声",
        subtitle="赵鹏 / 区瑞强 / 王晰 / 李健 · 浑厚低频人声",
        source="qq",
        genre_ids=("audiophile_vocal",),
        tags=("男低音", "发烧", "人声"),
        search_query="赵鹏 船歌",
        seed_queries=(
            "赵鹏 船歌",
            "赵鹏 外婆的澎湖湾",
            "赵鹏 北国之春",
            "区瑞强 偏偏喜欢你",
            "王晰 贝加尔湖畔",
            "李健 传奇",
            "卢冠廷 一生所爱",
            "玉置浩二 行かないで",
        ),
        category="audiophile",
        badge="低音炮试音",
    ),
    CuratedPlaylist(
        playlist_id="audiophile-western-divas",
        title="欧美发烧天碟与人声定位",
        subtitle="Eva Cassidy / Susan Wong / Patricia Barber",
        source="wy",
        genre_ids=("audiophile_vocal",),
        tags=("发烧天碟", "欧美", "人声"),
        search_query="Eva Cassidy Fields of Gold",
        seed_queries=(
            "Eva Cassidy Fields of Gold",
            "Eva Cassidy Autumn Leaves",
            "Susan Wong Close to You",
            "Susan Wong Killing Me Softly",
            "Patricia Barber Cafe Blue",
            "Rebecca Pidgeon Spanish Harlem",
            "Jennifer Warnes Way Down Deep",
            "Alison Krauss Down to the River to Pray",
        ),
        category="audiophile",
        badge="发烧天碟",
    ),
    CuratedPlaylist(
        playlist_id="audiophile-dynamic-bench",
        title="HiFi 试音 · 大动态器乐与人声",
        subtitle="加州旅馆 / 鼓诗 / 梁祝 / Dire Straits · 动态检验",
        source="qq",
        genre_ids=("audiophile_vocal", "live_soundboard"),
        tags=("HiFi试音", "大动态", "参考"),
        search_query="Eagles Hotel California Live 1994",
        seed_queries=(
            "Eagles Hotel California Live 1994",
            "阎学敏 鼓诗",
            "吕思清 梁祝",
            "Dire Straits Private Investigations",
            "Nils Lofgren Keith Don't Go",
            "蔡琴 渡口",
            "陈百强 偏偏喜欢你",
            "Leonard Cohen Famous Blue Raincoat",
        ),
        category="audiophile",
        badge="母带试音",
    ),
    CuratedPlaylist(
        playlist_id="audiophile-cantonese-hifi",
        title="港台 HiFi 试音碟精选",
        subtitle="陈慧娴 / 李克勤 / 关淑怡 / 林子祥 · 高解析人声",
        source="qq",
        genre_ids=("audiophile_vocal", "cantopop"),
        tags=("发烧", "港乐", "人声"),
        search_query="陈慧娴 飘雪",
        seed_queries=(
            "陈慧娴 飘雪",
            "李克勤 月半小夜曲",
            "关淑怡 缱绻星光下",
            "林子祥 最爱是谁",
            "王菲 容易受伤的女人",
            "张学友 遥远的她",
        ),
        category="audiophile",
        badge="港乐发烧",
    ),
    CuratedPlaylist(
        playlist_id="audiophile-intimate-vocal",
        title="近场清唱与微动态人声",
        subtitle="王菲 / 蔡琴 / 齐豫 / 顺子 · 细节口型定位",
        source="wy",
        genre_ids=("audiophile_vocal",),
        tags=("近场人声", "发烧", "清唱"),
        search_query="王菲 矜持",
        seed_queries=(
            "王菲 矜持",
            "蔡琴 恰似你的温柔",
            "齐豫 橄榄树",
            "彭羚 囚鸟",
            "顺子 回家",
            "陈洁丽 爱的箴言",
        ),
        category="audiophile",
        badge="近场试音",
    ),
    # ==================== 10. new_age_ambient (纯音新世纪) ====================
    CuratedPlaylist(
        playlist_id="ambient-piano-healing",
        title="现代钢琴纯音与夜色治愈",
        subtitle="坂本龙一 / 久石让 / Ludovico Einaudi / Yiruma",
        source="wy",
        genre_ids=("new_age_ambient",),
        tags=("纯音", "钢琴", "新古典"),
        search_query="坂本龙一 Merry Christmas Mr. Lawrence",
        seed_queries=(
            "坂本龙一 Merry Christmas Mr. Lawrence",
            "久石让 Summer",
            "Ludovico Einaudi Nuvole Bianche",
            "Ludovico Einaudi Experience",
            "Yiruma River Flows in You",
            "Max Richter On the Nature of Daylight",
            "Nils Frahm Says",
            "Olafur Arnalds Near Light",
        ),
        category="audiophile",
        badge="钢琴纯音",
    ),
    CuratedPlaylist(
        playlist_id="ambient-newage-classic",
        title="经典新世纪与自然声景",
        subtitle="神秘园 / 班得瑞 / 恩雅 / 雅尼 · 空灵纯音",
        source="qq",
        genre_ids=("new_age_ambient",),
        tags=("新世纪", "自然", "轻音乐"),
        search_query="Secret Garden Song from a Secret Garden",
        seed_queries=(
            "Secret Garden Song from a Secret Garden",
            "Secret Garden Nocturne",
            "Bandari Annie's Wonderland",
            "Bandari Childhood Memory",
            "Enya Only Time",
            "Yanni Santorini",
            "Kitaro Silk Road",
            "Vangelis Conquest of Paradise",
        ),
        category="audiophile",
        badge="新世纪经典",
    ),
    CuratedPlaylist(
        playlist_id="ambient-space-minimal",
        title="极简氛围与空间声景",
        subtitle="Brian Eno / Boards of Canada / Tycho · 静谧声场",
        source="wy",
        genre_ids=("new_age_ambient",),
        tags=("氛围", "极简", "空间"),
        search_query="Brian Eno Music for Airports",
        seed_queries=(
            "Brian Eno Music for Airports",
            "Brian Eno An Ending Ascent",
            "Boards of Canada Dayvan Cowboy",
            "Tycho Awake",
            "Hammock Turn Away and Return",
            "Nils Frahm Ambre",
        ),
        category="audiophile",
        badge="氛围声景",
    ),
    CuratedPlaylist(
        playlist_id="ambient-focus-lofi",
        title="深度专注 · 书房纯音与轻律动",
        subtitle="Nujabes / Haruka Nakamura / Joep Beving · 专注伴音",
        source="wy",
        genre_ids=("new_age_ambient",),
        tags=("专注", "Lo-Fi", "轻音乐"),
        search_query="Nujabes Aruarian Dance",
        seed_queries=(
            "Nujabes Aruarian Dance",
            "Nujabes Counting Stars",
            "Uyama Hiroto Stratus",
            "Haruka Nakamura Lamp",
            "Joep Beving Sleeping Lotus",
            "坂本龙一 Energy Flow",
            "久石让 One Summer's Day",
            "Yiruma Kiss the Rain",
        ),
        category="audiophile",
        badge="专注轻音",
    ),
    CuratedPlaylist(
        playlist_id="ambient-sleep-calm",
        title="夜间助眠与冥想舒缓",
        subtitle="Max Richter / Enya / 班得瑞 · 温和低动态纯音",
        source="qq",
        genre_ids=("new_age_ambient",),
        tags=("助眠", "冥想", "舒缓"),
        search_query="Max Richter Dream 3",
        seed_queries=(
            "Max Richter Dream 3",
            "Enya Watermark",
            "Bandari Snowdreams",
            "Secret Garden Adagio",
            "坂本龙一 Aqua",
            "George Winston Thanksgiving",
        ),
        category="audiophile",
        badge="助眠冥想",
    ),
    # ==================== 11. chamber_solo (室内乐独奏) ====================
    CuratedPlaylist(
        playlist_id="chamber-solo-piano",
        title="钢琴独奏 · 肖邦夜曲与巴赫",
        subtitle="阿格里奇 / 古尔德 / 王羽佳 / 齐默尔曼",
        source="wy",
        genre_ids=("chamber_solo",),
        tags=("钢琴独奏", "肖邦", "巴赫"),
        search_query="Martha Argerich Chopin Nocturne",
        seed_queries=(
            "Martha Argerich Chopin Nocturne",
            "Glenn Gould Goldberg Variations",
            "Yuja Wang Liszt La Campanella",
            "Krystian Zimerman Chopin Ballade No. 1",
            "Vladimir Horowitz Schumann Traumerei",
            "Lang Lang Beethoven Fur Elise",
            "Maurizio Pollini Chopin Etude",
            "Artur Rubinstein Chopin Nocturne Op. 9 No. 2",
        ),
        category="audiophile",
        badge="钢琴独奏",
    ),
    CuratedPlaylist(
        playlist_id="chamber-cello-suites",
        title="大提琴无伴奏与深沉弓弦",
        subtitle="马友友 / 杜普蕾 / 罗斯特罗波维奇 · 巴赫组曲",
        source="qq",
        genre_ids=("chamber_solo",),
        tags=("大提琴", "独奏", "巴赫"),
        search_query="Yo-Yo Ma Bach Cello Suite No. 1",
        seed_queries=(
            "Yo-Yo Ma Bach Cello Suite No. 1",
            "Yo-Yo Ma Saint-Saens The Swan",
            "Jacqueline du Pre Elgar Cello Concerto",
            "Mischa Maisky Bach Cello Suite",
            "Mstislav Rostropovich Schubert Arpeggione",
            "Pablo Casals Song of the Birds",
            "Yo-Yo Ma Gabriel's Oboe",
            "Sol Gabetta Rachmaninoff Vocalise",
        ),
        category="audiophile",
        badge="大提琴独奏",
    ),
    CuratedPlaylist(
        playlist_id="chamber-violin-virtuoso",
        title="小提琴独奏与帕格尼尼名曲",
        subtitle="希拉里·哈恩 / 帕尔曼 / 海菲兹 · 弦乐松香质感",
        source="qq",
        genre_ids=("chamber_solo",),
        tags=("小提琴", "独奏", "帕格尼尼"),
        search_query="Hilary Hahn Bach Violin Partita",
        seed_queries=(
            "Hilary Hahn Bach Violin Partita",
            "Itzhak Perlman Paganini Caprice No. 24",
            "Itzhak Perlman Schindler's List",
            "Jascha Heifetz Vitali Chaconne",
            "Anne-Sophie Mutter Massenet Meditation",
            "David Oistrakh Beethoven Violin Sonata Spring",
            "Maxim Vengerov Sarasate Zigeunerweisen",
            "Nathan Milstein Bach Chaconne",
        ),
        category="audiophile",
        badge="小提琴独奏",
    ),
    CuratedPlaylist(
        playlist_id="chamber-string-quartet",
        title="弦乐四重奏与室内乐名盘",
        subtitle="舒伯特 / 贝多芬 / 德沃夏克 · 音乐厅近场定位",
        source="wy",
        genre_ids=("chamber_solo", "classical"),
        tags=("四重奏", "室内乐", "弦乐"),
        search_query="Schubert String Quartet Death and the Maiden",
        seed_queries=(
            "Schubert String Quartet Death and the Maiden",
            "Dvorak String Quartet No. 12 American",
            "Beethoven String Quartet Op. 131",
            "Mozart Clarinet Quintet K. 581",
            "Haydn String Quartet Op. 76 No. 3",
            "Brahms Piano Trio No. 1",
        ),
        category="audiophile",
        badge="室内乐名盘",
    ),
    CuratedPlaylist(
        playlist_id="chamber-guitar-harp",
        title="古典吉他与竖琴私密声场",
        subtitle="约翰·威廉姆斯 / 村治佳织 / 塞戈维亚 · 拨弦细节",
        source="wy",
        genre_ids=("chamber_solo",),
        tags=("古典吉他", "竖琴", "拨弦"),
        search_query="John Williams Cavatina",
        seed_queries=(
            "John Williams Cavatina",
            "John Williams Asturias",
            "Andres Segovia Recuerdos de la Alhambra",
            "Julian Bream Concierto de Aranjuez",
            "Kaori Muraji Cavatina",
            "David Russell Bach Lute Suite",
        ),
        category="audiophile",
        badge="吉他独奏",
    ),
    # ==================== 12. live_soundboard (现场无损) ====================
    CuratedPlaylist(
        playlist_id="live-ia-acoustic-jazz",
        title="IA 现场无损 · 爵士与不插电音乐会",
        subtitle="Internet Archive Live Music Archive · 授权现场 FLAC",
        source="ia_lma",
        genre_ids=("live_soundboard",),
        tags=("现场无损", "FLAC", "爵士现场"),
        search_query="Acoustic Jazz Trio Live",
        category="live_flac",
        badge="现场 FLAC 无损",
    ),
    CuratedPlaylist(
        playlist_id="live-ia-classic-rock",
        title="IA 现场无损 · 传奇摇滚音乐会集",
        subtitle="Grateful Dead / 经典摇滚调音台 16/24-bit FLAC",
        source="ia_lma",
        genre_ids=("live_soundboard",),
        tags=("现场无损", "FLAC", "调音台"),
        search_query="Grateful Dead Soundboard",
        category="live_flac",
        badge="现场 FLAC 无损",
    ),
    CuratedPlaylist(
        playlist_id="live-ia-string-bluegrass",
        title="IA 现场无损 · 器乐民谣与弦乐现场",
        subtitle="Live Music Archive 现场原声弦乐与器乐实录",
        source="ia_lma",
        genre_ids=("live_soundboard",),
        tags=("现场无损", "FLAC", "弦乐"),
        search_query="Bluegrass Acoustic String",
        category="live_flac",
        badge="现场 FLAC 无损",
    ),
    CuratedPlaylist(
        playlist_id="live-mtv-unplugged",
        title="MTV 不插电经典现场集",
        subtitle="Eagles / Eric Clapton / Nirvana / John Mayer",
        source="qq",
        genre_ids=("live_soundboard",),
        tags=("不插电", "演唱会", "经典现场"),
        search_query="Eric Clapton Tears in Heaven Unplugged",
        seed_queries=(
            "Eagles Hotel California Live 1994",
            "Eric Clapton Tears in Heaven Unplugged",
            "Eric Clapton Layla Unplugged",
            "Nirvana The Man Who Sold the World Unplugged",
            "John Mayer Slow Dancing in a Burning Room Live",
            "Nils Lofgren Keith Don't Go Acoustic Live",
            "Alicia Keys If I Ain't Got You Unplugged",
            "Pearl Jam Black Unplugged",
        ),
        category="audiophile",
        badge="不插电现场",
    ),
    CuratedPlaylist(
        playlist_id="live-hk-concert-halls",
        title="红馆与华语演唱会实录",
        subtitle="陈奕迅 / 张学友 / Beyond / 王菲 · 万人合唱现场",
        source="qq",
        genre_ids=("live_soundboard", "cantopop"),
        tags=("演唱会", "红馆", "Live"),
        search_query="陈奕迅 浮夸 演唱会",
        seed_queries=(
            "陈奕迅 浮夸 演唱会",
            "陈奕迅 富士山下 DUO Live",
            "张学友 饿狼传说 Live",
            "Beyond 海阔天空 1991 Live",
            "王菲 旋木 演唱会",
            "伍佰 挪威的森林 Live",
            "李宗盛 山丘 演唱会",
            "周杰伦 晴天 演唱会",
        ),
        category="audiophile",
        badge="演唱会实录",
    ),
    CuratedPlaylist(
        playlist_id="live-jazz-stage-masters",
        title="爵士与器乐大师舞台实录",
        subtitle="Snarky Puppy / Bill Evans / Keith Jarrett · 舞台临场感",
        source="wy",
        genre_ids=("live_soundboard", "jazz_blues"),
        tags=("爵士现场", "器乐", "调音台"),
        search_query="Snarky Puppy Lingus Live",
        seed_queries=(
            "Snarky Puppy Lingus Live",
            "Bill Evans Waltz for Debby Village Vanguard",
            "Keith Jarrett Koln Concert Part I",
            "John Mayer Neon Live in LA",
            "Dave Matthews Band Crash Into Me Live",
            "Phish You Enjoy Myself Live",
        ),
        category="audiophile",
        badge="大师现场",
    ),
    # ==================== 13. rock_metal (摇滚金属) ====================
    CuratedPlaylist(
        playlist_id="rock-wy-chart",
        title="云音乐摇滚榜",
        subtitle="摇滚乐队、吉他失真与海内外高分摇滚热榜",
        source="wy",
        genre_ids=("rock_metal",),
        tags=("摇滚", "官方榜", "乐队"),
        playlist_url="https://music.163.com/playlist?id=5059633707",
        search_query="Pink Floyd Comfortably Numb",
        seed_queries=(
            "Pink Floyd Comfortably Numb",
            "Queen Bohemian Rhapsody",
            "许巍 蓝莲花",
            "Linkin Park Numb",
            "Nirvana Smells Like Teen Spirit",
            "Metallica Nothing Else Matters",
        ),
        category="pop",
        badge="摇滚官方榜",
    ),
    CuratedPlaylist(
        playlist_id="rock-classic-masters",
        title="经典摇滚 · 黄金年代名作",
        subtitle="Pink Floyd / Queen / Led Zeppelin / Dire Straits",
        source="qq",
        genre_ids=("rock_metal",),
        tags=("经典摇滚", "欧美", "吉他"),
        search_query="Queen Bohemian Rhapsody",
        seed_queries=(
            "Pink Floyd Comfortably Numb",
            "Pink Floyd Time",
            "Queen Bohemian Rhapsody",
            "Led Zeppelin Stairway to Heaven",
            "Eagles Hotel California",
            "Dire Straits Sultans of Swing",
            "Guns N' Roses Sweet Child O' Mine",
            "The Rolling Stones Paint It Black",
        ),
        category="pop",
        badge="经典摇滚",
    ),
    CuratedPlaylist(
        playlist_id="rock-chinese-legends",
        title="华语摇滚传奇与吉他之声",
        subtitle="许巍 / Beyond / 窦唯 / 崔健 / 伍佰 · 热血经典",
        source="qq",
        genre_ids=("rock_metal",),
        tags=("华语摇滚", "经典", "乐队"),
        search_query="许巍 蓝莲花",
        seed_queries=(
            "许巍 蓝莲花",
            "许巍 曾经的你",
            "Beyond 光辉岁月",
            "窦唯 无地自容",
            "崔健 一无所有",
            "唐朝 梦回唐朝",
            "黑豹 Don't Break My Heart",
            "伍佰 突然的自我",
        ),
        category="pop",
        badge="华语摇滚",
    ),
    CuratedPlaylist(
        playlist_id="rock-alt-grunge",
        title="另类摇滚与 90 年代现场",
        subtitle="Nirvana / Linkin Park / Oasis / Muse · 失真狂潮",
        source="wy",
        genre_ids=("rock_metal",),
        tags=("另类摇滚", "朋克", "90年代"),
        search_query="Nirvana Smells Like Teen Spirit",
        seed_queries=(
            "Nirvana Smells Like Teen Spirit",
            "Linkin Park Numb",
            "Linkin Park In the End",
            "Oasis Wonderwall",
            "Oasis Don't Look Back in Anger",
            "Green Day Boulevard of Broken Dreams",
            "Muse Supermassive Black Hole",
            "Red Hot Chili Peppers Californication",
        ),
        category="pop",
        badge="另类摇滚",
    ),
    CuratedPlaylist(
        playlist_id="rock-heavy-metal",
        title="重金属与硬摇滚高能歌单",
        subtitle="Metallica / AC/DC / Bon Jovi / Deep Purple",
        source="qq",
        genre_ids=("rock_metal",),
        tags=("重金属", "硬摇滚", "鼓组"),
        search_query="Metallica Enter Sandman",
        seed_queries=(
            "Metallica Enter Sandman",
            "Metallica Nothing Else Matters",
            "AC/DC Back in Black",
            "Deep Purple Smoke on the Water",
            "Bon Jovi It's My Life",
            "Iron Maiden The Trooper",
        ),
        category="pop",
        badge="硬派摇滚",
    ),
    # ==================== 14. folk_acoustic (民谣原声) ====================
    CuratedPlaylist(
        playlist_id="folk-wy-chart",
        title="云音乐民谣热榜",
        subtitle="木吉他弹唱、城市叙事与高分原创民谣榜",
        source="wy",
        genre_ids=("folk_acoustic",),
        tags=("民谣", "官方榜", "木吉他"),
        playlist_url="https://music.163.com/playlist?id=5059661515",
        search_query="赵雷 成都",
        seed_queries=(
            "赵雷 成都",
            "宋冬野 安和桥",
            "毛不易 消愁",
            "李健 贝加尔湖畔",
            "陈粒 奇妙能力歌",
            "房东的猫 云烟成雨",
        ),
        category="mandopop",
        badge="民谣官方榜",
    ),
    CuratedPlaylist(
        playlist_id="folk-cn-urban",
        title="华语城市民谣与弹唱叙事",
        subtitle="赵雷 / 宋冬野 / 陈粒 / 房东的猫 · 温柔吟唱",
        source="qq",
        genre_ids=("folk_acoustic",),
        tags=("城市民谣", "华语", "弹唱"),
        search_query="赵雷 南方姑娘",
        seed_queries=(
            "赵雷 成都",
            "赵雷 南方姑娘",
            "宋冬野 安和桥",
            "宋冬野 董小姐",
            "陈粒 奇妙能力歌",
            "陈粒 易燃易爆炸",
            "房东的猫 下一站茶山刘",
            "马頔 南山南",
        ),
        category="mandopop",
        badge="城市民谣",
    ),
    CuratedPlaylist(
        playlist_id="folk-campus-era",
        title="校园民谣与白衣飘飘年代",
        subtitle="老狼 / 朴树 / 李健 / 李宗盛 · 青春与岁月",
        source="qq",
        genre_ids=("folk_acoustic",),
        tags=("校园民谣", "怀旧", "木吉他"),
        search_query="老狼 同桌的你",
        seed_queries=(
            "老狼 同桌的你",
            "老狼 睡在我上铺的兄弟",
            "朴树 平凡之路",
            "朴树 那些花儿",
            "李健 风吹麦浪",
            "李宗盛 山丘",
            "水木年华 一生有你",
            "罗大佑 童年",
        ),
        category="mandopop",
        badge="校园民谣",
    ),
    CuratedPlaylist(
        playlist_id="folk-western-poets",
        title="欧美经典民谣与叙事诗人",
        subtitle="Bob Dylan / Simon & Garfunkel / Leonard Cohen",
        source="wy",
        genre_ids=("folk_acoustic",),
        tags=("欧美民谣", "原声", "诗人"),
        search_query="Simon Garfunkel The Sound of Silence",
        seed_queries=(
            "Simon Garfunkel The Sound of Silence",
            "Simon Garfunkel Scarborough Fair",
            "Bob Dylan Blowin' in the Wind",
            "Leonard Cohen Hallelujah",
            "Don McLean Vincent",
            "John Denver Take Me Home Country Roads",
            "Cat Stevens Father and Son",
            "Nick Drake Pink Moon",
        ),
        category="audiophile",
        badge="欧美民谣",
    ),
    CuratedPlaylist(
        playlist_id="folk-fingerstyle-guitar",
        title="指弹原声吉他与原木共鸣",
        subtitle="押尾光太郎 / 岸部真明 / Tommy Emmanuel",
        source="wy",
        genre_ids=("folk_acoustic",),
        tags=("指弹吉他", "原声", "器乐"),
        search_query="押尾光太郎 Wind Song",
        seed_queries=(
            "押尾光太郎 Wind Song",
            "押尾光太郎 黄昏",
            "岸部真明 流行之云",
            "Tommy Emmanuel Classical Gas",
            "Andy McKee Drifting",
            "Sungha Jung River Flows in You",
        ),
        category="audiophile",
        badge="原声指弹",
    ),
    # ==================== 15. rnb_soul (R&B 灵魂乐) ====================
    CuratedPlaylist(
        playlist_id="rnb-cn-pioneers",
        title="华语 R&B 黄金教父精选",
        subtitle="陶喆 / 方大同 / 袁娅维 / 王力宏 · 丝绒转音",
        source="qq",
        genre_ids=("rnb_soul",),
        tags=("R&B", "华语", "经典"),
        search_query="陶喆 爱很简单",
        seed_queries=(
            "陶喆 爱很简单",
            "陶喆 普通朋友",
            "陶喆 小镇姑娘",
            "方大同 爱爱爱",
            "方大同 特别的人",
            "袁娅维 说散就散",
            "王力宏 Kiss Goodbye",
            "胡彦斌 你要的全拿走",
        ),
        category="mandopop",
        badge="华语 R&B",
    ),
    CuratedPlaylist(
        playlist_id="rnb-modern-velvet",
        title="当代欧美 R&B 与低频律动",
        subtitle="Frank Ocean / SZA / Daniel Caesar / The Weeknd",
        source="qq",
        genre_ids=("rnb_soul",),
        tags=("欧美R&B", "律动", "当代"),
        search_query="Frank Ocean Pink White",
        seed_queries=(
            "Frank Ocean Pink White",
            "Frank Ocean Thinkin Bout You",
            "Daniel Caesar Best Part",
            "SZA Kill Bill",
            "The Weeknd Die for You",
            "H.E.R. Best Part",
            "Giveon Heartbreak Anniversary",
            "Khalid Location",
        ),
        category="pop",
        badge="当代 R&B",
    ),
    CuratedPlaylist(
        playlist_id="rnb-neosoul-classics",
        title="新灵魂乐与温暖质感嗓音",
        subtitle="Alicia Keys / Stevie Wonder / Amy Winehouse",
        source="wy",
        genre_ids=("rnb_soul",),
        tags=("灵魂乐", "Neo-Soul", "质感"),
        search_query="Alicia Keys If I Ain't Got You",
        seed_queries=(
            "Alicia Keys If I Ain't Got You",
            "Alicia Keys Fallin",
            "Stevie Wonder Superstition",
            "Amy Winehouse Back to Black",
            "John Legend All of Me",
            "D'Angelo Untitled",
            "Erykah Badu On and On",
            "Marvin Gaye What's Going On",
        ),
        category="pop",
        badge="灵魂精选",
    ),
    CuratedPlaylist(
        playlist_id="rnb-midnight-chill",
        title="深夜微醺 R&B 与独立灵魂",
        subtitle="方大同 / 9m88 / 窦靖童 / 单依纯 · 都市夜律动",
        source="wy",
        genre_ids=("rnb_soul",),
        tags=("深夜", "R&B", "都市"),
        search_query="方大同 三人游",
        seed_queries=(
            "方大同 三人游",
            "陶喆 就是爱你",
            "袁娅维 阿楚姑娘",
            "9m88 Nine Head Hinano",
            "单依纯 想你时风起",
            "李荣浩 模特",
        ),
        category="pop",
        badge="微醺夜律动",
    ),
    CuratedPlaylist(
        playlist_id="rnb-motown-golden",
        title="摩城灵魂与复古布鲁斯",
        subtitle="Bill Withers / Otis Redding / Aretha Franklin",
        source="qq",
        genre_ids=("rnb_soul",),
        tags=("摩城", "复古", "灵魂乐"),
        search_query="Bill Withers Ain't No Sunshine",
        seed_queries=(
            "Bill Withers Ain't No Sunshine",
            "Bill Withers Lovely Day",
            "Otis Redding Sittin' on the Dock of the Bay",
            "Aretha Franklin Respect",
            "Al Green Let's Stay Together",
            "Sam Cooke A Change Is Gonna Come",
        ),
        category="audiophile",
        badge="摩城灵魂",
    ),
    # ==================== 16. hiphop (说唱嘻哈) ====================
    CuratedPlaylist(
        playlist_id="hiphop-wy-chart",
        title="云音乐说唱榜",
        subtitle="国内外高人气说唱单曲与街头节拍官方榜",
        source="wy",
        genre_ids=("hiphop",),
        tags=("说唱", "嘻哈", "官方榜"),
        playlist_url="https://music.163.com/playlist?id=991319590",
        search_query="Kendrick Lamar HUMBLE",
        seed_queries=(
            "Kendrick Lamar HUMBLE",
            "Eminem Lose Yourself",
            "蛋堡 关于小熊",
            "马思唯 崂山道士",
            "GAI 华夏",
            "法老 亲密爱人",
        ),
        category="pop",
        badge="说唱官方榜",
    ),
    CuratedPlaylist(
        playlist_id="hiphop-qq-chart",
        title="QQ音乐说唱巅峰榜",
        subtitle="中文说唱热单与欧美嘻哈实时榜单",
        source="qq",
        genre_ids=("hiphop",),
        tags=("说唱", "QQ音乐", "官方榜"),
        toplist_id=58,
        search_query="马思唯 崂山道士",
        seed_queries=(
            "马思唯 崂山道士",
            "热狗 差不多先生",
            "GAI 沧海一声笑",
            "Higher Brothers Made in China",
            "蛋堡 史诗",
            "Kendrick Lamar Not Like Us",
        ),
        category="pop",
        badge="说唱巅峰榜",
    ),
    CuratedPlaylist(
        playlist_id="hiphop-cn-cypher",
        title="中文说唱与爵士嘻哈精选",
        subtitle="蛋堡 / 热狗 / 马思唯 / GAI · 中文押韵代表作",
        source="qq",
        genre_ids=("hiphop",),
        tags=("中文说唱", "爵士嘻哈", "街头"),
        search_query="蛋堡 关于小熊",
        seed_queries=(
            "蛋堡 关于小熊",
            "蛋堡 过程",
            "热狗 差不多先生",
            "马思唯 豆瓣酱",
            "GAI 苦行僧",
            "法老 亲密爱人",
            "Higher Brothers WeChat",
            "顽童MJ116 干大事",
        ),
        category="pop",
        badge="中文说唱",
    ),
    CuratedPlaylist(
        playlist_id="hiphop-golden-boombap",
        title="欧美黄金年代 Boom Bap",
        subtitle="Nas / Eminem / 2Pac / Wu-Tang Clan · 街头传奇",
        source="wy",
        genre_ids=("hiphop",),
        tags=("Boom Bap", "黄金年代", "经典"),
        search_query="Nas N.Y. State of Mind",
        seed_queries=(
            "Nas N.Y. State of Mind",
            "Eminem Lose Yourself",
            "Eminem Stan",
            "2Pac California Love",
            "The Notorious B.I.G. Juicy",
            "Dr. Dre Still D.R.E.",
            "Wu-Tang Clan C.R.E.A.M.",
            "OutKast Ms. Jackson",
        ),
        category="pop",
        badge="经典嘻哈",
    ),
    CuratedPlaylist(
        playlist_id="hiphop-jazz-beats",
        title="当代嘻哈与爵士采样节拍",
        subtitle="Kendrick Lamar / Nujabes / Tyler / Drake",
        source="wy",
        genre_ids=("hiphop",),
        tags=("爵士说唱", "采样", "节奏"),
        search_query="Nujabes Feather",
        seed_queries=(
            "Nujabes Feather",
            "Kendrick Lamar Alright",
            "Drake God's Plan",
            "J. Cole No Role Modelz",
            "Tyler the Creator See You Again",
            "Kanye West Stronger",
            "Travis Scott SICKO MODE",
            "MF DOOM Rapp Snitch Knishes",
        ),
        category="pop",
        badge="节奏采样",
    ),
    # ==================== 17. edm_synthwave (电子合成器) ====================
    CuratedPlaylist(
        playlist_id="edm-qq-chart",
        title="QQ音乐电音热歌榜",
        subtitle="QQ音乐官方电子舞曲与节奏合成器热榜",
        source="qq",
        genre_ids=("edm_synthwave",),
        tags=("电音", "官方榜", "EDM"),
        toplist_id=57,
        search_query="Avicii Wake Me Up",
        seed_queries=(
            "Avicii Wake Me Up",
            "Alan Walker Faded",
            "Daft Punk Get Lucky",
            "Porter Robinson Shelter",
            "Kavinsky Nightcall",
            "Calvin Harris Summer",
        ),
        category="pop",
        badge="电音官方榜",
    ),
    CuratedPlaylist(
        playlist_id="edm-wy-chart",
        title="云音乐电音榜",
        subtitle="全球电音制作人热播单曲与低频节拍精选",
        source="wy",
        genre_ids=("edm_synthwave",),
        tags=("电音", "网易云", "官方榜"),
        playlist_url="https://music.163.com/playlist?id=1978921795",
        search_query="Alan Walker Faded",
        seed_queries=(
            "Alan Walker Faded",
            "Avicii Levels",
            "Avicii Waiting for Love",
            "Martin Garrix Animals",
            "Zedd Clarity",
            "Kygo Firestone",
        ),
        category="pop",
        badge="电音热榜",
    ),
    CuratedPlaylist(
        playlist_id="edm-beatport-global",
        title="Beatport 全球电子舞曲榜",
        subtitle="House / Techno / Progressive 全球俱乐部风向",
        source="wy",
        genre_ids=("edm_synthwave",),
        tags=("Beatport", "舞曲", "俱乐部"),
        playlist_url="https://music.163.com/playlist?id=3812895",
        search_query="Daft Punk Get Lucky",
        seed_queries=(
            "Daft Punk Get Lucky",
            "Disclosure Latch",
            "Deadmau5 Strobe",
            "Justice D.A.N.C.E.",
            "Calvin Harris Feel So Close",
            "Flume Never Be Like You",
        ),
        category="pop",
        badge="Beatport 榜",
    ),
    CuratedPlaylist(
        playlist_id="edm-synthwave-night",
        title="Synthwave · 复古合成器夜航",
        subtitle="Kavinsky / The Midnight / Gunship / FM-84 · 霓虹夜色",
        source="wy",
        genre_ids=("edm_synthwave",),
        tags=("Synthwave", "复古合成器", "赛博"),
        search_query="Kavinsky Nightcall",
        seed_queries=(
            "Kavinsky Nightcall",
            "The Midnight Sunset",
            "The Midnight Los Angeles",
            "Gunship Tech Noir",
            "FM-84 Running in the Night",
            "Timecop1983 On the Run",
            "Perturbator Future Club",
            "Daft Punk Veridis Quo",
        ),
        category="pop",
        badge="Synthwave",
    ),
    CuratedPlaylist(
        playlist_id="edm-french-analog",
        title="法式电子与模拟合成器名盘",
        subtitle="Daft Punk / Porter Robinson / Aphex Twin / Deadmau5",
        source="qq",
        genre_ids=("edm_synthwave",),
        tags=("模拟合成器", "法式电音", "发烧"),
        search_query="Daft Punk Instant Crush",
        seed_queries=(
            "Daft Punk Instant Crush",
            "Daft Punk Harder Better Faster Stronger",
            "Daft Punk Giorgio by Moroder",
            "Porter Robinson Shelter",
            "Porter Robinson Sad Machine",
            "Deadmau5 Ghosts 'n' Stuff",
            "Aphex Twin Avril 14th",
            "ODESZA A Moment Apart",
        ),
        category="audiophile",
        badge="合成器名盘",
    ),
    # ==================== 18. city_pop_funk (City Pop 放克) ====================
    CuratedPlaylist(
        playlist_id="citypop-tokyo-neon",
        title="City Pop · 东京霓虹都市流行",
        subtitle="竹内玛莉亚 / 松原美纪 / 山下达郎 / 杏里 · 80 年代",
        source="wy",
        genre_ids=("city_pop_funk",),
        tags=("City Pop", "东京", "复古"),
        search_query="竹内玛莉亚 Plastic Love",
        seed_queries=(
            "竹内玛莉亚 Plastic Love",
            "松原美纪 Stay With Me",
            "山下达郎 Ride on Time",
            "杏里 Remember Summer Days",
            "大贯妙子 4:00 A.M.",
            "山下达郎 Sparkle",
            "杏里 Shyness Boy",
            "角松敏生 Airport Lady",
        ),
        category="pop",
        badge="City Pop",
    ),
    CuratedPlaylist(
        playlist_id="citypop-summer-coast",
        title="80 年代夏日海滨 City Pop",
        subtitle="杏里 / 山下达郎 / 杉山清贵 / 高中正义 · 晴空律动",
        source="qq",
        genre_ids=("city_pop_funk", "jpop"),
        tags=("City Pop", "夏日", "日音"),
        search_query="杏里 Remember Summer Days",
        seed_queries=(
            "杏里 Remember Summer Days",
            "杏里 Last Summer Whisper",
            "山下达郎 Magic Ways",
            "松原美纪 真夜中のドア",
            "大贯妙子 Summer Connection",
            "菊池桃子 Blind Curve",
            "中原明子 Fantasy",
            "高中正义 Blue Lagoon",
        ),
        category="pop",
        badge="海滨律动",
    ),
    CuratedPlaylist(
        playlist_id="citypop-funk-disco",
        title="复古放克与铜管迪斯科",
        subtitle="Earth, Wind & Fire / Jamiroquai / Chic / Prince",
        source="qq",
        genre_ids=("city_pop_funk",),
        tags=("放克", "迪斯科", "铜管"),
        search_query="Earth Wind Fire September",
        seed_queries=(
            "Earth Wind Fire September",
            "Earth Wind Fire Boogie Wonderland",
            "Jamiroquai Virtual Insanity",
            "Jamiroquai Canned Heat",
            "Chic Le Freak",
            "Kool and the Gang Celebration",
            "Bee Gees Stayin' Alive",
            "Stevie Wonder Sir Duke",
        ),
        category="pop",
        badge="放克迪斯科",
    ),
    CuratedPlaylist(
        playlist_id="citypop-modern-groove",
        title="当代新放克与贝斯切分乐队",
        subtitle="Vulfpeck / Parcels / Jungle / Bruno Mars · 贝斯律动",
        source="wy",
        genre_ids=("city_pop_funk",),
        tags=("新放克", "贝斯", "乐队"),
        search_query="Vulfpeck Dean Town",
        seed_queries=(
            "Vulfpeck Dean Town",
            "Vulfpeck Back Pocket",
            "Parcels Tieduprightnow",
            "Jungle Back on 74",
            "Tom Misch It Runs Through Me",
            "Bruno Mars Treasure",
        ),
        category="pop",
        badge="新放克律动",
    ),
    CuratedPlaylist(
        playlist_id="citypop-mandarin-retro",
        title="华语复古都市与摩登放克",
        subtitle="落日飞车 / 9m88 / 告五人 / 林忆莲 · 华语都市夜色",
        source="wy",
        genre_ids=("city_pop_funk", "indie"),
        tags=("华语复古", "City Pop", "都市"),
        search_query="落日飞车 Vanilla",
        seed_queries=(
            "落日飞车 Vanilla",
            "落日飞车 Burgundy Red",
            "9m88 Aim High",
            "LINION Can't Find",
            "林忆莲 倾斜",
            "张国荣 Monica",
        ),
        category="pop",
        badge="都市摩登",
    ),
    # ==================== 19. guofeng_folk (国风民乐) ====================
    CuratedPlaylist(
        playlist_id="guofeng-wy-chart",
        title="云音乐国风古典热榜",
        subtitle="民乐器乐、东方意境与新国风热门单曲榜",
        source="wy",
        genre_ids=("guofeng_folk", "gufeng_opera"),
        tags=("国风", "民乐", "官方榜"),
        playlist_url="https://music.163.com/playlist?id=5059642708",
        search_query="周深 大鱼",
        seed_queries=(
            "林海 琵琶语",
            "周杰伦 青花瓷",
            "周深 大鱼",
            "霍尊 卷珠帘",
            "方锦龙 十面埋伏",
            "谭盾 卧虎藏龙",
        ),
        category="mandopop",
        badge="国风官方榜",
    ),
    CuratedPlaylist(
        playlist_id="guofeng-qq-chart",
        title="QQ音乐国风热歌榜",
        subtitle="当代国风与东方美学官方人气榜单",
        source="qq",
        genre_ids=("guofeng_folk",),
        tags=("国风", "QQ音乐", "官方榜"),
        toplist_id=65,
        search_query="周杰伦 青花瓷",
        seed_queries=(
            "周杰伦 青花瓷",
            "周杰伦 兰亭序",
            "周深 大鱼",
            "许嵩 庐州月",
            "林俊杰 醉赤壁",
            "毛不易 不染",
        ),
        category="mandopop",
        badge="国风热歌榜",
    ),
    CuratedPlaylist(
        playlist_id="guofeng-guqin-pipa",
        title="国风器乐 · 古琴琵琶与竹笛",
        subtitle="林海 / 方锦龙 / 巫娜 / 赵聪 · 传统弹拨与丝竹",
        source="wy",
        genre_ids=("guofeng_folk",),
        tags=("古琴", "琵琶", "民乐"),
        search_query="林海 琵琶语",
        seed_queries=(
            "林海 琵琶语",
            "方锦龙 十面埋伏",
            "巫娜 高山流水",
            "赵聪 春江花月夜",
            "贾鹏芳 睡莲",
            "宋飞 二泉映月",
            "女子十二乐坊 奇迹",
            "吴蛮 阳春白雪",
        ),
        category="audiophile",
        badge="国风民乐",
    ),
    CuratedPlaylist(
        playlist_id="guofeng-orchestra",
        title="民族管弦与东方交响画卷",
        subtitle="谭盾 / 梁祝 / 彩云追月 / 渔舟唱晚 · 东方器乐大动态",
        source="qq",
        genre_ids=("guofeng_folk",),
        tags=("民族管弦", "民乐", "交响"),
        search_query="谭盾 卧虎藏龙",
        seed_queries=(
            "谭盾 卧虎藏龙",
            "春江花月夜 民乐合奏",
            "彩云追月 民乐",
            "渔舟唱晚 古筝",
            "瑶族舞曲 民族管弦乐",
            "百鸟朝凤 唢呐",
            "梁祝 小提琴协奏曲",
            "高山流水 古筝",
        ),
        category="audiophile",
        badge="东方管弦",
    ),
    CuratedPlaylist(
        playlist_id="guofeng-new-oriental",
        title="新国风诗意中国风精选",
        subtitle="周杰伦 / 周深 / 霍尊 / 林俊杰 · 诗意东方旋律",
        source="qq",
        genre_ids=("guofeng_folk",),
        tags=("中国风", "新国风", "流行"),
        search_query="周杰伦 兰亭序",
        seed_queries=(
            "周杰伦 青花瓷",
            "周杰伦 兰亭序",
            "周杰伦 东风破",
            "霍尊 卷珠帘",
            "林俊杰 江南",
            "胡彦斌 红颜",
            "许嵩 断桥残雪",
            "周深 梅香如故",
        ),
        category="mandopop",
        badge="诗意中国风",
    ),
    # ==================== 20. gufeng_opera (古风戏腔) ====================
    CuratedPlaylist(
        playlist_id="gufeng-opera-classics",
        title="古风戏腔 · 京昆韵味精选",
        subtitle="李玉刚 / HITA / 银临 / 等什么君 · 戏韵转腔",
        source="qq",
        genre_ids=("gufeng_opera",),
        tags=("古风", "戏腔", "京昆"),
        search_query="李玉刚 新贵妃醉酒",
        seed_queries=(
            "李玉刚 新贵妃醉酒",
            "HITA 赤伶",
            "银临 牵丝戏",
            "等什么君 辞九门回忆",
            "花僮 探窗",
            "音频怪物 典狱司",
            "李玉刚 清明上河图",
            "周深 达拉崩吧",
        ),
        category="mandopop",
        badge="戏腔精选",
    ),
    CuratedPlaylist(
        playlist_id="gufeng-xianxia-melody",
        title="仙侠古韵与江湖侠客",
        subtitle="河图 / 银临 / 双笙 / 董贞 · 仙侠古风词曲",
        source="qq",
        genre_ids=("gufeng_opera",),
        tags=("古风", "仙侠", "江湖"),
        search_query="河图 倾尽天下",
        seed_queries=(
            "河图 倾尽天下",
            "银临 锦鲤抄",
            "银临 棠梨煎雪",
            "双笙 采茶纪",
            "董贞 繁花",
            "许嵩 清明雨上",
            "胡彦斌 月光",
            "张碧晨 凉凉",
        ),
        category="mandopop",
        badge="仙侠古风",
    ),
    CuratedPlaylist(
        playlist_id="gufeng-duet-ballads",
        title="戏韵男女声与古风对唱",
        subtitle="银临 / Aki阿杰 / 等什么君 / 萧忆情 · 声线交织",
        source="wy",
        genre_ids=("gufeng_opera",),
        tags=("古风", "对唱", "戏韵"),
        search_query="银临 牵丝戏",
        seed_queries=(
            "银临 牵丝戏",
            "银临 不老梦",
            "等什么君 关山酒",
            "等什么君 踏雪",
            "双笙 故梦",
            "音频怪物 琴师",
        ),
        category="mandopop",
        badge="古风对唱",
    ),
    CuratedPlaylist(
        playlist_id="gufeng-traditional-opera",
        title="传统戏曲选段与梨园名段",
        subtitle="京剧 / 昆曲 / 越剧 / 黄梅戏 · 传统戏曲雅韵",
        source="qq",
        genre_ids=("gufeng_opera",),
        tags=("戏曲", "京剧", "昆曲"),
        search_query="梅兰芳 贵妃醉酒",
        seed_queries=(
            "梅兰芳 贵妃醉酒",
            "京剧 霸王别姬",
            "昆曲 牡丹亭 游园惊梦",
            "黄梅戏 天仙配",
            "越剧 梁山伯与祝英台",
            "黄梅戏 女驸马",
        ),
        category="mandopop",
        badge="传统戏曲",
    ),
    CuratedPlaylist(
        playlist_id="gufeng-jiangnan-poems",
        title="烟雨江南与诗词古风",
        subtitle="许嵩 / 河图 / 双笙 / 音频怪物 · 诗词入歌",
        source="wy",
        genre_ids=("gufeng_opera",),
        tags=("江南", "诗词", "古风"),
        search_query="许嵩 清明雨上",
        seed_queries=(
            "许嵩 清明雨上",
            "许嵩 半城烟沙",
            "河图 凤凰劫",
            "双笙 千年食谱颂",
            "银临 腐草为萤",
            "HITA 眉间雪",
        ),
        category="mandopop",
        badge="诗词古风",
    ),
    # ==================== 21. ost_score (影视原声) ====================
    CuratedPlaylist(
        playlist_id="ost-qq-chart",
        title="QQ音乐影视金曲榜",
        subtitle="QQ音乐官方热门电影与剧集原声金曲榜",
        source="qq",
        genre_ids=("ost_score",),
        tags=("影视原声", "OST", "官方榜"),
        toplist_id=29,
        search_query="Hans Zimmer Time",
        seed_queries=(
            "Hans Zimmer Time",
            "久石让 天空之城",
            "周深 大鱼",
            "Ennio Morricone Cinema Paradiso",
            "Ramin Djawadi Light of the Seven",
            "Celine Dion My Heart Will Go On",
        ),
        category="ost",
        badge="影视金曲榜",
    ),
    CuratedPlaylist(
        playlist_id="ost-hollywood-epics",
        title="好莱坞银幕配乐大师集",
        subtitle="Hans Zimmer / John Williams / Morricone · 宽银幕声场",
        source="qq",
        genre_ids=("ost_score",),
        tags=("电影配乐", "好莱坞", "交响"),
        search_query="Hans Zimmer Cornfield Chase",
        seed_queries=(
            "Hans Zimmer Time",
            "Hans Zimmer Cornfield Chase",
            "John Williams Schindler's List",
            "Ennio Morricone Cinema Paradiso",
            "Ramin Djawadi Light of the Seven",
            "Howard Shore Concerning Hobbits",
            "James Horner Rose Titanic",
            "Ludwig Goransson Can You Hear the Music",
        ),
        category="ost",
        badge="银幕大师",
    ),
    CuratedPlaylist(
        playlist_id="ost-ghibli-hisaishi",
        title="久石让与宫崎骏动画配乐",
        subtitle="天空之城 / 千与千寻 / 菊次郎的夏天 · 温暖原声",
        source="wy",
        genre_ids=("ost_score", "acg_anime"),
        tags=("久石让", "宫崎骏", "配乐"),
        search_query="久石让 天空之城",
        seed_queries=(
            "久石让 天空之城",
            "久石让 那个夏天",
            "久石让 Summer",
            "久石让 人生的旋转木马",
            "久石让 幽灵公主",
            "久石让 邻居家的龙猫",
            "久石让 风之谷",
            "久石让 看见海的街道",
        ),
        category="ost",
        badge="久石让原声",
    ),
    CuratedPlaylist(
        playlist_id="ost-hk-cn-cinema",
        title="华语电影配乐与港片经典",
        subtitle="花样年华 / 大话西游 / 卧虎藏龙 / 霸王别姬",
        source="qq",
        genre_ids=("ost_score",),
        tags=("华语电影", "港片", "原声"),
        search_query="卢冠廷 一生所爱",
        seed_queries=(
            "卢冠廷 一生所爱",
            "梅林茂 Yumeji's Theme",
            "张国荣 当爱已成往事",
            "李玟 月光爱人",
            "张国荣 倩女幽魂",
            "辛晓琪 莫呼洛迦",
            "川井宪次 叶问",
            "陈奕迅 十年 电影",
        ),
        category="ost",
        badge="华语影史",
    ),
    CuratedPlaylist(
        playlist_id="ost-asian-drama",
        title="高分剧集与亚洲影视配乐",
        subtitle="坂本龙一 / 琅琊榜 / 漫长的季节 · 剧集声影",
        source="wy",
        genre_ids=("ost_score",),
        tags=("剧集原声", "亚洲电影", "配乐"),
        search_query="坂本龙一 Rain The Last Emperor",
        seed_queries=(
            "坂本龙一 Rain The Last Emperor",
            "刘涛 红颜旧",
            "姚贝娜 红颜劫",
            "毛不易 不染",
            "周深 大鱼",
            "郁可唯 知否知否",
        ),
        category="ost",
        badge="剧集原声",
    ),
    CuratedPlaylist(
        playlist_id="ost-oscar-themes",
        title="奥斯卡与经典电影主题曲",
        subtitle="Titanic / 007 / 一个明星的诞生 · 银幕金曲",
        source="qq",
        genre_ids=("ost_score",),
        tags=("奥斯卡", "主题曲", "电影"),
        search_query="Celine Dion My Heart Will Go On",
        seed_queries=(
            "Celine Dion My Heart Will Go On",
            "Whitney Houston I Will Always Love You",
            "Adele Skyfall",
            "Lady Gaga Shallow",
            "Billie Eilish No Time to Die",
            "Elton John Can You Feel the Love Tonight",
        ),
        category="ost",
        badge="奥斯卡金曲",
    ),
    # ==================== 22. acg_anime (ACG 动漫) ====================
    CuratedPlaylist(
        playlist_id="acg-qq-chart",
        title="QQ音乐动漫 ACG 榜",
        subtitle="二次元燃曲、动画 OP/ED 官方实时热榜",
        source="qq",
        genre_ids=("acg_anime", "game_ost"),
        tags=("ACG", "动漫", "官方榜"),
        toplist_id=72,
        search_query="YOASOBI アイドル",
        seed_queries=(
            "YOASOBI アイドル",
            "LiSA 紅蓮華",
            "RADWIMPS 前前前世",
            "Aimer 残响散歌",
            "泽野弘之 aLIEz",
            "Ado 新时代",
        ),
        category="acg",
        badge="ACG 官方榜",
    ),
    CuratedPlaylist(
        playlist_id="acg-wy-chart",
        title="云音乐 ACG 音乐榜",
        subtitle="动画主题曲、剧场版原声与二次元热单榜",
        source="wy",
        genre_ids=("acg_anime",),
        tags=("ACG", "网易云", "官方榜"),
        playlist_url="https://music.163.com/playlist?id=71385702",
        search_query="RADWIMPS 前前前世",
        seed_queries=(
            "RADWIMPS 前前前世",
            "LiSA 炎",
            "Aimer Brave Shine",
            "Eve 回回奇谭",
            "高桥洋子 残酷天使的行动纲领",
            "梶浦由记 Swordland",
        ),
        category="acg",
        badge="云村 ACG 榜",
    ),
    CuratedPlaylist(
        playlist_id="acg-shonen-battle",
        title="热血番剧 OP 与燃系摇滚",
        subtitle="鬼灭之刃 / 进击的巨人 / 咒术回战 / EVA · 燃曲精选",
        source="qq",
        genre_ids=("acg_anime",),
        tags=("热血番", "OP", "燃曲"),
        search_query="LiSA 紅蓮華",
        seed_queries=(
            "LiSA 紅蓮華",
            "Aimer 残响散歌",
            "泽野弘之 aLIEz",
            "Linked Horizon 红莲の弓矢",
            "高桥洋子 残酷天使的行动纲领",
            "Eve 回回奇谭",
            "KANA-BOON Silhouette",
            "Creepy Nuts Bling-Bang-Bang-Born",
        ),
        category="acg",
        badge="热血番剧",
    ),
    CuratedPlaylist(
        playlist_id="acg-shinkai-healing",
        title="新海诚与治愈系动画主题曲",
        subtitle="你的名字 / 铃芽之旅 / 未闻花名 · 青春物语",
        source="wy",
        genre_ids=("acg_anime",),
        tags=("新海诚", "治愈", "动画电影"),
        search_query="RADWIMPS Sparkle",
        seed_queries=(
            "RADWIMPS Sparkle",
            "RADWIMPS 前前前世",
            "RADWIMPS すずめ",
            "米津玄师 打上花火",
            "Supercell 君の知らない物語",
            "Aimer Ref rain",
            "中孝介 夏夕空",
            "茅野爱衣 secret base",
        ),
        category="acg",
        badge="治愈系动漫",
    ),
    CuratedPlaylist(
        playlist_id="acg-composer-ost",
        title="泽野弘之与梶浦由记动漫原声",
        subtitle="史诗合唱、电子管弦与高动态动画配乐",
        source="wy",
        genre_ids=("acg_anime",),
        tags=("泽野弘之", "梶浦由记", "动漫原声"),
        search_query="泽野弘之 βios",
        seed_queries=(
            "泽野弘之 βios",
            "泽野弘之 Vogel im Kafig",
            "泽野弘之 Call of Silence",
            "梶浦由记 Swordland",
            "菅野洋子 Tank",
            "牛尾宪辅 lit",
        ),
        category="acg",
        badge="作曲家精选",
    ),
    # ==================== 23. game_ost (游戏交响) ====================
    CuratedPlaylist(
        playlist_id="game-genshin-hoyomix",
        title="原神与东方游戏交响名曲",
        subtitle="陈致逸 / HOYO-MiX / 黑神话 · 管弦与民乐融合",
        source="qq",
        genre_ids=("game_ost",),
        tags=("游戏交响", "原神", "黑神话"),
        search_query="陈致逸 璃月",
        seed_queries=(
            "陈致逸 璃月",
            "HOYO-MiX 枫丹",
            "HOYO-MiX 须弥",
            "HOYO-MiX 神女劈观",
            "HOYO-MiX 野火",
            "黑神话悟空 云宫迅音",
            "黑神话悟空 往生咒",
            "陈致逸 疾如猛火",
        ),
        category="ost",
        badge="东方游戏交响",
    ),
    CuratedPlaylist(
        playlist_id="game-jrpg-legends",
        title="最终幻想与日式 RPG 原声",
        subtitle="植松伸夫 / 冈部启一 / 下村阳子 / 目黑将司",
        source="wy",
        genre_ids=("game_ost",),
        tags=("JRPG", "最终幻想", "尼尔"),
        search_query="植松伸夫 Zanarkand",
        seed_queries=(
            "植松伸夫 To Zanarkand",
            "植松伸夫 One-Winged Angel",
            "冈部启一 Weight of the World",
            "下村阳子 Somnus",
            "祖坚正庆 Tomorrow and Tomorrow",
            "近藤浩治 The Legend of Zelda Main Theme",
            "目黑将司 Last Surprise",
            "光田康典 Corridors of Time",
        ),
        category="ost",
        badge="JRPG 经典",
    ),
    CuratedPlaylist(
        playlist_id="game-western-symphony",
        title="欧美史诗大作交响配乐",
        subtitle="上古卷轴 / 艾尔登法环 / 巫师 3 / 战神 · 史诗管弦",
        source="qq",
        genre_ids=("game_ost",),
        tags=("史诗游戏", "交响", "欧美"),
        search_query="Jeremy Soule Dragonborn",
        seed_queries=(
            "Jeremy Soule Dragonborn",
            "Jeremy Soule Secunda",
            "Elden Ring Main Theme",
            "Marcin Przybylowicz Silver for Monsters",
            "Bear McCreary God of War",
            "Martin O'Donnell Halo Theme",
            "D'Angelo Unshaken",
            "Christopher Tin Baba Yetu",
        ),
        category="ost",
        badge="史诗交响",
    ),
    CuratedPlaylist(
        playlist_id="game-indie-gems",
        title="独立游戏神作原声精选",
        subtitle="空洞骑士 / Undertale / 蔚蓝 / 奥日 · 精致旋律",
        source="wy",
        genre_ids=("game_ost",),
        tags=("独立游戏", "原声", "钢琴"),
        search_query="Christopher Larkin Greenpath",
        seed_queries=(
            "Christopher Larkin Greenpath",
            "Christopher Larkin City of Tears",
            "Toby Fox Megalovania",
            "Toby Fox His Theme",
            "Lena Raine First Steps Celeste",
            "Gareth Coker Ori Main Theme",
            "ConcernedApe Stardew Valley Overture",
            "Darren Korb Good Riddance Hades",
        ),
        category="ost",
        badge="独立游戏OST",
    ),
    CuratedPlaylist(
        playlist_id="game-cn-wuxia",
        title="国产武侠与仙侠游戏原声",
        subtitle="黑神话悟空 / 仙剑奇侠传 / 剑网 3 / 古剑奇谭",
        source="qq",
        genre_ids=("game_ost", "guofeng_folk"),
        tags=("武侠", "仙侠", "国产游戏"),
        search_query="麦振鸿 蝶恋",
        seed_queries=(
            "麦振鸿 蝶恋",
            "黑神话悟空 戒网",
            "骆集益 榣山遗韵",
            "仙剑奇侠传 回梦游仙",
            "陈致逸 皎洁的笑颜",
            "剑网3 万花谷",
        ),
        category="ost",
        badge="仙侠游戏OST",
    ),
    # ==================== 24. podcast (有声播客) ====================
    CuratedPlaylist(
        playlist_id="pod-kernelpanic",
        title="内核恐慌 Kernel Panic",
        subtitle="科技、编程语言与软件文化深度杂谈播客",
        source="podcast",
        genre_ids=("podcast",),
        tags=("科技", "播客", "RSS"),
        playlist_url="https://pan.icu/feed",
        search_query="内核恐慌",
        category="podcast",
        badge="科技播客 · RSS",
        cover_url="https://pan.icu/assets/icon@16x.png",
        rss_url="https://pan.icu/feed",
    ),
    CuratedPlaylist(
        playlist_id="pod-storyfm",
        title="故事FM",
        subtitle="用你的声音讲述你的故事 · 亲历者口述纪实",
        source="podcast",
        genre_ids=("podcast",),
        tags=("人文", "纪实", "RSS"),
        playlist_url="https://feeds.storyfm.cn/storyfm.xml",
        search_query="故事FM",
        category="podcast",
        badge="人文故事 · RSS",
        cover_url="https://media-one.wavpub.com/covers/1ebcbf5d-9dd2-4b69-b681-b54c22541cf2/977035cf6ab63b6e.png",
        rss_url="https://feeds.storyfm.cn/storyfm.xml",
    ),
    CuratedPlaylist(
        playlist_id="pod-crazycapital",
        title="疯投圈",
        subtitle="投资人聊商业、科技、创业与行业深度观察",
        source="podcast",
        genre_ids=("podcast",),
        tags=("商业", "科技", "RSS"),
        playlist_url="https://crazy.capital/feed",
        search_query="疯投圈",
        category="podcast",
        badge="商业科技 · RSS",
        cover_url="https://crazy.capital/assets/icon-square-normal-dark-cn@4x.png",
        rss_url="https://crazy.capital/feed",
    ),
    CuratedPlaylist(
        playlist_id="pod-etw",
        title="声东击西",
        subtitle="跨越中美与全球视角的科技、文化与社会对谈",
        source="podcast",
        genre_ids=("podcast",),
        tags=("文化", "社会", "RSS"),
        playlist_url="https://feeds.fireside.fm/shengdongjixi/rss",
        search_query="声东击西",
        category="podcast",
        badge="文化社会 · RSS",
        cover_url="https://cdn.fireside.fm/file/fireside-images-2024/podcasts/images/8/8dd8a56f-9636-415a-8c00-f9ca6778e511/cover.jpg?v=4",
        rss_url="https://feeds.fireside.fm/shengdongjixi/rss",
    ),
    CuratedPlaylist(
        playlist_id="pod-jjld",
        title="津津乐道",
        subtitle="科技、数码、历史与生活杂谈播客",
        source="podcast",
        genre_ids=("podcast",),
        tags=("生活", "数码", "RSS"),
        playlist_url="https://feeds.jjldbk.com/all.xml",
        search_query="津津乐道",
        category="podcast",
        badge="生活科技 · RSS",
        cover_url="https://media-one.wavpub.com/covers/e398876c-8602-4786-a959-468fe32115e7/dacfbc36562d8443.png",
        rss_url="https://feeds.jjldbk.com/all.xml",
    ),
    CuratedPlaylist(
        playlist_id="pod-anywayfm",
        title="Anyway.FM 设计杂谈",
        subtitle="视觉设计、用户体验与互联网产品播客",
        source="podcast",
        genre_ids=("podcast",),
        tags=("设计", "产品", "RSS"),
        playlist_url="https://anyway.fm/rss.xml",
        search_query="Anyway.FM",
        category="podcast",
        badge="设计美学 · RSS",
        rss_url="https://anyway.fm/rss.xml",
    ),
    CuratedPlaylist(
        playlist_id="pod-bbc-global",
        title="BBC Global News Podcast",
        subtitle="每日两更全球热点新闻与深度现场报道",
        source="podcast",
        genre_ids=("podcast",),
        tags=("新闻", "英语", "RSS"),
        playlist_url="https://podcasts.files.bbci.co.uk/p02nq0gn.rss",
        search_query="BBC Global News",
        category="podcast",
        badge="全球新闻 · RSS",
        cover_url="https://ichef.bbci.co.uk/images/ic/3000x3000/p0pc2j9y.jpg",
        rss_url="https://podcasts.files.bbci.co.uk/p02nq0gn.rss",
    ),
    CuratedPlaylist(
        playlist_id="pod-npr-planetmoney",
        title="NPR Planet Money",
        subtitle="用有趣的故事拆解全球经济与金融现象",
        source="podcast",
        genre_ids=("podcast",),
        tags=("经济", "英语", "RSS"),
        playlist_url="https://feeds.npr.org/510289/podcast.xml",
        search_query="NPR Planet Money",
        category="podcast",
        badge="经济百科 · RSS",
        cover_url="https://media.npr.org/assets/img/2022/10/24/pm_new_tile_2022_sq-e543deddd0a46a98be481b46e6a72efa6b52236f.jpg?s=1400&c=66&f=jpg",
        rss_url="https://feeds.npr.org/510289/podcast.xml",
    ),
)

CURATED_PLAYLIST_BY_ID: dict[str, CuratedPlaylist] = {
    pl.playlist_id: pl for pl in CURATED_MUSIC_PLAYLISTS
}


def get_curated_playlist_by_id(playlist_id: str) -> CuratedPlaylist | None:
    """按唯一 playlist_id 查找精选歌单/榜单描述符。"""
    return CURATED_PLAYLIST_BY_ID.get(str(playlist_id or "").strip())


def get_playlists_for_genre(genre_id: str) -> list[CuratedPlaylist]:
    """返回指定曲风的全部可播放精选歌单与官方榜单（24 曲风每项保证 >= 4 个）。

    支持 24 曲风标准 ID（``GENRE_TAXONOMY_24``）、常见别名（如 ``city_pop``、``jazz``、
    ``guofeng``、``rock``、``electronic``）及中文曲风名；传入 ``""`` 或 ``"all"`` 返回全集，
    未知曲风返回空列表。主曲风优先排序，跨曲风关联次之并自动去重。
    """
    raw = str(genre_id or "").strip().lower()
    if raw in ("", "all"):
        return list(CURATED_MUSIC_PLAYLISTS)

    canonical = normalize_genre_id(raw)
    if not canonical or canonical not in GENRE_BY_ID:
        return []

    primary: list[CuratedPlaylist] = []
    secondary: list[CuratedPlaylist] = []
    seen_ids: set[str] = set()
    seen_titles: set[str] = set()

    for pl in CURATED_MUSIC_PLAYLISTS:
        if pl.genre_ids and pl.genre_ids[0] == canonical:
            if pl.playlist_id not in seen_ids and pl.title not in seen_titles:
                seen_ids.add(pl.playlist_id)
                seen_titles.add(pl.title)
                primary.append(pl)

    for pl in CURATED_MUSIC_PLAYLISTS:
        if len(pl.genre_ids) > 1 and canonical in pl.genre_ids[1:]:
            if pl.playlist_id not in seen_ids and pl.title not in seen_titles:
                seen_ids.add(pl.playlist_id)
                seen_titles.add(pl.title)
                secondary.append(pl)

    return primary + secondary


__all__ = [
    "CURATED_MUSIC_PLAYLISTS",
    "CURATED_PLAYLIST_BY_ID",
    "CuratedPlaylist",
    "GENRE_PLAYLIST_DISCOVERY_MAP",
    "MAX_TRACKS",
    "Playlist",
    "PlaylistCancelled",
    "PlaylistError",
    "fetch_playlist",
    "get_curated_playlist_by_id",
    "get_genre_discovery_seeds",
    "get_playlists_for_genre",
    "parse_ref",
]
