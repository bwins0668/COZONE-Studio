"""收藏的 QQ音乐 / 网易云 歌单与专辑（本地持久化，支持增量下载）。

每个收藏记录保存来源/类型/ID、标题、作者、封面与一个可重新解析的规范引用
（``qq:ID`` / ``wy:ID`` / ``qqalbum:MID`` / ``wyalbum:ID``），以及已经下载过
的曲目 ID 集合。增量下载 = 当前歌单曲目减去已下载集合，因此重复收藏/同步
同一歌单时只补新增歌曲。存储走 ``core.durable`` 原子写并保留 .bak。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import json
import time

from . import durable

from .legacy_names import legacy_schema

SCHEMA = "cozone.music-playlist-favorites.v1"
STORE_FILENAME = "music_playlist_favorites.json"
MAX_FAVORITES = 200
MAX_DOWNLOADED_IDS = 5000


def canonical_ref(source, kind, identifier):
    prefix = {"wy": {"playlist": "wy:", "album": "wyalbum:"},
              "tx": {"playlist": "qq:", "album": "qqalbum:"}}[source][kind]
    return prefix + str(identifier)


@dataclass(frozen=True)
class Favorite:
    source: str
    kind: str
    playlist_id: str
    title: str
    creator: str = ""
    cover_url: str = ""
    ref: str = ""
    added_at: float = 0.0
    downloaded: tuple = ()

    @property
    def key(self):
        return f"{self.source}:{self.kind}:{self.playlist_id}"

    @property
    def kind_name(self):
        return "专辑" if self.kind == "album" else "歌单"

    def to_dict(self):
        return dict(source=self.source, kind=self.kind, playlist_id=self.playlist_id,
                    title=self.title, creator=self.creator, cover_url=self.cover_url,
                    ref=self.ref, added_at=self.added_at, downloaded=list(self.downloaded))

    @classmethod
    def from_dict(cls, value):
        return cls(source=str(value.get("source", "")), kind=str(value.get("kind", "")),
                   playlist_id=str(value.get("playlist_id", "")), title=str(value.get("title", "")),
                   creator=str(value.get("creator", "")), cover_url=str(value.get("cover_url", "")),
                   ref=str(value.get("ref", "")), added_at=float(value.get("added_at", 0) or 0),
                   downloaded=tuple(str(x) for x in value.get("downloaded", ())[:MAX_DOWNLOADED_IDS]))


def new_tracks(favorite, playlist):
    """增量：当前歌单里尚未下载过的曲目（保持歌单顺序）。"""
    done = set(favorite.downloaded) if favorite is not None else set()
    return tuple(item for item in playlist.tracks if item.item_id not in done)


class PlaylistFavorites:
    """应用目录下的收藏清单；构造与列表不触网。"""

    def __init__(self, root):
        from pathlib import Path

        self.root = Path(root)
        self.path = self.root / STORE_FILENAME
        self._items = None

    def _load(self):
        if self._items is not None:
            return self._items
        items = []
        try:
            result = durable.read_json(self.path, expect=dict)
            data = result.data
            if isinstance(data, dict) and data.get("schema") in (SCHEMA, legacy_schema(SCHEMA)):
                for row in data.get("favorites", [])[:MAX_FAVORITES]:
                    if isinstance(row, dict):
                        fav = Favorite.from_dict(row)
                        if fav.source in ("wy", "tx") and fav.kind in ("playlist", "album") and fav.playlist_id:
                            items.append(fav)
        except (OSError, ValueError, TypeError):
            items = []
        self._items = items
        return items

    def list(self):
        return tuple(self._load())

    def get(self, key):
        return next((f for f in self._load() if f.key == key), None)

    def _save(self):
        payload = dict(schema=SCHEMA, favorites=[f.to_dict() for f in self._items])
        durable.atomic_write_text(self.path, json.dumps(payload, ensure_ascii=False, indent=2), keep_bak=0)

    def add(self, playlist, *, ref=""):
        """收藏一个已解析歌单/专辑；同 key 覆盖元数据但保留已下载记录。"""
        items = self._load()
        key = f"{playlist.source}:{playlist.kind}:{playlist.playlist_id}"
        existing = next((f for f in items if f.key == key), None)
        fav = Favorite(source=playlist.source, kind=playlist.kind, playlist_id=playlist.playlist_id,
                       title=playlist.title, creator=playlist.creator, cover_url=playlist.cover_url,
                       ref=ref or canonical_ref(playlist.source, playlist.kind, playlist.playlist_id),
                       added_at=time.time(), downloaded=existing.downloaded if existing else ())
        self._items = [f for f in items if f.key != key] + [fav]
        self._items = self._items[-MAX_FAVORITES:]
        self._save()
        return fav

    def remove(self, key):
        items = self._load()
        self._items = [f for f in items if f.key != key]
        self._save()

    def mark_downloaded(self, key, ids):
        items = self._load()
        out = []
        for fav in items:
            if fav.key == key:
                merged = tuple(dict.fromkeys((*fav.downloaded, *(str(i) for i in ids))))[:MAX_DOWNLOADED_IDS]
                fav = replace(fav, downloaded=merged)
            out.append(fav)
        self._items = out
        self._save()


__all__ = ["Favorite", "PlaylistFavorites", "canonical_ref", "new_tracks", "SCHEMA", "STORE_FILENAME"]
