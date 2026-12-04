"""Persistent local storage for user-imported custom M3U live subscriptions."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time

from .live_catalog import LiveSource, PublicHTTPURLError, validate_public_http_url

MAX_CUSTOM_SOURCES = 64


@dataclass(frozen=True)
class CustomLiveSource:
    key: str
    name: str
    url: str
    added_at: float = 0.0

    def to_live_source(self) -> LiveSource:
        return LiveSource(
            key=self.key,
            name=self.name,
            region="自定义",
            description="用户保存的自定义公开 M3U 订阅源。",
            playlist_url=self.url,
            default_country="国际",
        )


def default_custom_sources_path() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    return (Path(base) if base else Path.home() / "AppData" / "Local") / "COZONE" / "live-custom-sources.json"


class LiveCustomSourceStore:
    """Thread-safe atomic JSON store for custom M3U subscriptions."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_custom_sources_path()
        self._lock = threading.RLock()
        self._items: dict[str, CustomLiveSource] = {}
        self._load()

    def _load(self) -> None:
        try:
            raw = self.path.read_text(encoding="utf-8-sig")
            data = json.loads(raw)
        except (OSError, ValueError, TypeError, UnicodeError):
            return
        rows = data.get("sources", []) if isinstance(data, dict) else []
        if not isinstance(rows, list):
            return
        for row in rows[:MAX_CUSTOM_SOURCES]:
            if not isinstance(row, dict):
                continue
            url = str(row.get("url") or "").strip()
            try:
                url = validate_public_http_url(url, resolve_dns=False)
            except PublicHTTPURLError:
                continue
            key = str(row.get("key") or "").strip() or self._make_key(url)
            name = " ".join(str(row.get("name") or "自定义源").split())[:48] or "自定义源"
            try:
                added_at = float(row.get("added_at") or 0.0)
            except (TypeError, ValueError):
                added_at = 0.0
            self._items[key] = CustomLiveSource(key=key, name=name, url=url, added_at=added_at)

    @staticmethod
    def _make_key(url: str) -> str:
        return "custom-" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:12]

    def _persist_locked(self) -> None:
        ordered = sorted(self._items.values(), key=lambda x: (x.added_at, x.key), reverse=True)[:MAX_CUSTOM_SOURCES]
        payload = {"version": 1, "sources": [asdict(item) for item in ordered]}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent,
                prefix=self.path.name + ".", suffix=".tmp", delete=False,
            ) as fh:
                tmp = Path(fh.name)
                json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        finally:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass

    def list_sources(self) -> list[CustomLiveSource]:
        with self._lock:
            return sorted(self._items.values(), key=lambda x: (x.added_at, x.key), reverse=True)

    def add_source(self, name: str, url: str) -> CustomLiveSource:
        clean_url = validate_public_http_url(url, resolve_dns=False)
        clean_name = " ".join(str(name or "").split())[:48]
        if not clean_name:
            clean_name = clean_url.rsplit("/", 1)[-1].split("?", 1)[0][:32] or "自定义 M3U"
        key = self._make_key(clean_url)
        item = CustomLiveSource(key=key, name=clean_name, url=clean_url, added_at=time.time())
        with self._lock:
            self._items[key] = item
            if len(self._items) > MAX_CUSTOM_SOURCES:
                ordered = sorted(self._items.values(), key=lambda x: x.added_at, reverse=True)[:MAX_CUSTOM_SOURCES]
                self._items = {x.key: x for x in ordered}
            self._persist_locked()
        return item

    def remove_source(self, key: str) -> bool:
        with self._lock:
            if key not in self._items:
                return False
            del self._items[key]
            self._persist_locked()
            return True
