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


__all__ = [
    "GENRE_PLAYLIST_DISCOVERY_MAP",
    "MAX_TRACKS",
    "Playlist",
    "PlaylistCancelled",
    "PlaylistError",
    "fetch_playlist",
    "get_genre_discovery_seeds",
    "parse_ref",
]
