"""Bridge connecting 聚合视频 (vhub) stream resolution to the standalone native player window.

Reuses :class:`JavdbPlayerWindow` (which wraps :class:`JavdbPlayerHost` ->
:class:`CinemaPlayerWidget` -> :class:`LocalCinemaProxy` -> QtMultimedia FFmpeg)
without introducing a second player implementation or importing QtWebEngine.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
import inspect
import logging
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from PySide6.QtCore import QObject, SIGNAL, Qt, QUrl, Signal
from PySide6.QtWidgets import QWidget

from ...core.cinema_models import CinemaItem
from ...core.cinema_subtitles import download_online_subtitle
from ...core.javdb_models import JavdbStreamCandidate
from ...core.vhub_missav import COVER_UA as DEFAULT_DESKTOP_UA
from ..qthreads import FnWorker, disconnect_all, release
from .javdb_player_window import JavdbPlayerWindow
from .player_tools import sanitize_storage_key
from .vhub_browser import should_block_vhub_request

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ...core.vhub_models import VhubStreamResult, VhubVideoItem

logger = logging.getLogger(__name__)

_MAX_VOD_ID_TITLE_LEN = 36
_ZH_SUBTITLE_RE = re.compile(r"zh|chi|chs|cht|中文|繁|简", re.IGNORECASE)


def _select_preferred_subtitle_index(tracks: Sequence[tuple[str, str, str]]) -> int:
    """Return index of preferred Chinese subtitle track, falling back to index 0."""
    if not tracks:
        return -1
    for idx, (lang, label, _url) in enumerate(tracks):
        if _ZH_SUBTITLE_RE.search(f"{lang} {label}"):
            return idx
    return 0


def _safe_disconnect(signal: Any, slot: Any = None) -> None:
    if signal is None:
        return
    try:
        if slot is None:
            signal.disconnect()
        else:
            signal.disconnect(slot)
    except (RuntimeError, TypeError):
        pass


def _clean_line(text: Any) -> str:
    return " ".join(str(text or "").split()).strip()


def _ci_header(headers: dict[str, str], name: str) -> str:
    want = name.lower()
    for key, value in headers.items():
        if key.lower() == want:
            return value
    return ""


def _item_identity(item: Any) -> tuple[str, str, str]:
    site_key = str(getattr(item, "site_key", "") or "").strip()
    video_id = str(getattr(item, "video_id", "") or "").strip()
    url = str(getattr(item, "url", "") or "").strip()
    if site_key or video_id or url:
        return (site_key, video_id, url)
    return ("_obj", str(id(item)), "")


def _normalize_stream_headers(stream: Any) -> dict[str, str]:
    raw = getattr(stream, "headers", None)
    out: dict[str, str] = {}
    if isinstance(raw, dict):
        items = raw.items()
    elif raw is not None:
        try:
            items = dict(raw).items()
        except Exception:  # noqa: BLE001
            items = ()
    else:
        items = ()

    for key, value in items:
        k = str(key or "").strip()
        v = str(value or "").strip()
        if k and v:
            out[k] = v

    if not _ci_header(out, "user-agent"):
        out["User-Agent"] = DEFAULT_DESKTOP_UA
    return out


def _build_candidates(
    item: Any,
    stream: Any,
    headers: dict[str, str],
) -> tuple[JavdbStreamCandidate, ...]:
    site_key = str(getattr(item, "site_key", "") or "").strip()
    referer = _ci_header(headers, "referer") or str(getattr(item, "url", "") or "").strip()

    raw_cands = getattr(stream, "candidates", None) or ()
    seen: set[str] = set()
    mapped: list[JavdbStreamCandidate] = []

    def _make_candidate(
        url: str,
        *,
        label: str,
        quality: str,
        is_hls: bool,
        index: int,
    ) -> JavdbStreamCandidate:
        mime = "application/vnd.apple.mpegurl" if is_hls else "video/mp4"
        clean_quality = quality or ("HLS" if is_hls else "MP4")
        if label:
            if site_key and site_key.lower() not in label.lower():
                clean_label = f"{site_key} · {label}"
            else:
                clean_label = label
        elif site_key:
            clean_label = f"{site_key} · 线路 {index + 1}"
        else:
            clean_label = f"线路 {index + 1}"
        return JavdbStreamCandidate(
            url=url,
            label=clean_label,
            kind="full",
            mime=mime,
            quality=clean_quality,
            referer=referer,
        )

    for cand in raw_cands:
        url = str(getattr(cand, "url", "") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        is_hls = bool(getattr(cand, "is_hls", ".m3u8" in url.lower()))
        label = _clean_line(getattr(cand, "label", ""))
        quality = _clean_line(getattr(cand, "quality", ""))
        mapped.append(
            _make_candidate(
                url,
                label=label,
                quality=quality,
                is_hls=is_hls,
                index=len(mapped),
            )
        )

    primary_url = str(getattr(stream, "url", "") or "").strip()
    if primary_url and primary_url not in seen:
        is_hls = bool(getattr(stream, "is_hls", ".m3u8" in primary_url.lower()))
        mapped.insert(
            0,
            _make_candidate(
                primary_url,
                label="主线路",
                quality="HLS" if is_hls else "MP4",
                is_hls=is_hls,
                index=0,
            ),
        )

    return tuple(mapped)


class VhubPlayerBridge(QObject):
    """Owns one lazily created :class:`JavdbPlayerWindow` for 聚合视频 playback."""

    resolve_item_requested = Signal(object)  # VhubVideoItem
    playback_started = Signal(object)        # VhubVideoItem
    player_closed = Signal()

    def __init__(
        self,
        host: QWidget | None = None,
        *,
        proxy_getter: Callable[[], str | None] | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._host = host
        self._custom_proxy_getter = proxy_getter
        self._window: JavdbPlayerWindow | None = None
        self._current_item: Any | None = None
        self._item_by_vod_id: dict[str, Any] = {}
        self._vod_id_by_identity: dict[tuple[str, str, str], str] = {}
        self._sub_worker: FnWorker | None = None
        self._subtitle_fetcher: Callable[..., Any] = download_online_subtitle
        self._play_gen = 0
        self._shut = False

    # ------------------------------------------------------------------ properties
    @property
    def player_window(self) -> JavdbPlayerWindow | None:
        return self._window

    @property
    def current_item(self) -> Any | None:
        return self._current_item

    # ------------------------------------------------------------------ public api
    def play_stream(
        self,
        item: "VhubVideoItem",
        stream: "VhubStreamResult",
        *,
        queue: Sequence["VhubVideoItem"] = (),
    ) -> bool:
        """Start native playback for ``item`` using resolved ``stream`` and optional ``queue``."""
        if self._shut or item is None or stream is None:
            return False

        headers = _normalize_stream_headers(stream)
        candidates = _build_candidates(item, stream, headers)
        if not candidates:
            return False

        self._play_gen += 1
        play_gen = self._play_gen
        self._cancel_subtitle_worker()

        window = self._ensure_window()
        cinema_item = self._to_cinema_item(item)
        if queue:
            self._populate_queue(window, cinema_item, queue)

        queue_len = len(getattr(window, "_queue", ()) or ()) if hasattr(window, "_queue") else len(queue)
        if queue_len <= 1 and hasattr(window, "set_panel_wanted"):
            try:
                window.set_panel_wanted(False)
            except Exception:  # noqa: BLE001
                pass

        def _headers_for(_url: str, _hdrs: dict[str, str] = headers) -> dict[str, str]:
            return dict(_hdrs)

        started = bool(
            window.play(
                cinema_item,
                candidates,
                index=0,
                is_preview=False,
                headers_for=_headers_for,
            )
        )
        if not started:
            return False

        self._current_item = item
        self._wire_subtitles(window, stream, play_gen)
        self.playback_started.emit(item)
        return True

    def stop_and_close(self) -> None:
        """Stop active playback and hide the player window without permanently shutting down the bridge."""
        self._play_gen += 1
        self._cancel_subtitle_worker()
        self._current_item = None
        win = self._window
        if win is None:
            return
        try:
            if hasattr(win, "stop_and_close"):
                win.stop_and_close()
                return
        except Exception:  # noqa: BLE001
            logger.debug("vhub player bridge stop_and_close ignored error", exc_info=True)
        self.stop()
        try:
            if hasattr(win, "hide"):
                win.hide()
        except Exception:  # noqa: BLE001
            pass

    def stop(self) -> None:
        """Stop active playback without destroying the standalone player window."""
        self._play_gen += 1
        self._cancel_subtitle_worker()
        self._current_item = None
        win = self._window
        if win is None:
            return
        try:
            host = getattr(win, "host", None)
            if host is not None and hasattr(host, "stop_playback"):
                host.stop_playback()
                return
            player = getattr(win, "player", None)
            if player is not None and hasattr(player, "stop_playback"):
                player.stop_playback()
        except Exception:  # noqa: BLE001
            logger.debug("vhub player bridge stop ignored error", exc_info=True)

    def shutdown(self) -> None:
        """Idempotently shut down and close the player window, releasing all references."""
        if self._shut and self._window is None and self._sub_worker is None:
            return
        self._shut = True
        self._play_gen += 1
        self._cancel_subtitle_worker()

        win = self._window
        self._window = None
        self._current_item = None
        self._item_by_vod_id.clear()
        self._vod_id_by_identity.clear()
        self._host = None

        if win is not None:
            _safe_disconnect(getattr(win, "resolve_requested", None), self._on_player_resolve_requested)
            _safe_disconnect(getattr(win, "closed", None), self._on_player_closed)
            try:
                if hasattr(win, "shutdown"):
                    win.shutdown()
                elif hasattr(win, "close"):
                    win.close()
            except Exception:  # noqa: BLE001
                logger.debug("vhub player bridge shutdown ignored error", exc_info=True)

    # ------------------------------------------------------------------ internals
    def _resolve_proxy(self) -> str | None:
        if callable(self._custom_proxy_getter):
            try:
                val = self._custom_proxy_getter()
                return str(val).strip() or None if val else None
            except Exception:  # noqa: BLE001
                return None

        host = self._host
        if host is None:
            return None
        try:
            settings = getattr(host, "s", None)
            if settings is None:
                return None
            proxy_for = getattr(settings, "proxy_for", None)
            if callable(proxy_for):
                val = proxy_for("sites")
                return str(val).strip() or None if val else None
            effective = getattr(settings, "effective_proxy", None)
            if callable(effective):
                val = effective()
                return str(val).strip() or None if val else None
        except Exception:  # noqa: BLE001
            return None
        return None

    def _ensure_window(self) -> JavdbPlayerWindow:
        if self._window is None:
            parent_win = self._host if isinstance(self._host, QWidget) else None
            win = JavdbPlayerWindow(self._resolve_proxy, parent_window=parent_win)
            win.resolve_requested.connect(self._on_player_resolve_requested)
            win.closed.connect(self._on_player_closed)
            self._window = win
        return self._window

    def _allocate_vod_id(self, item: Any) -> str:
        ident = _item_identity(item)
        existing = self._vod_id_by_identity.get(ident)
        if existing is not None:
            self._item_by_vod_id[existing] = item
            return existing

        code = _clean_line(getattr(item, "code", ""))
        title = _clean_line(getattr(item, "title", ""))
        video_id = _clean_line(getattr(item, "video_id", ""))
        base = code or title[:_MAX_VOD_ID_TITLE_LEN].strip() or video_id or "video"

        candidate = base
        if candidate in self._item_by_vod_id:
            suffix = video_id[:8]
            if suffix and f"{base} [{suffix}]" not in self._item_by_vod_id:
                candidate = f"{base} [{suffix}]"
            else:
                counter = 2
                while f"{base} #{counter}" in self._item_by_vod_id:
                    counter += 1
                candidate = f"{base} #{counter}"

        self._vod_id_by_identity[ident] = candidate
        self._item_by_vod_id[candidate] = item
        return candidate

    @staticmethod
    def _clean_cinema_key(item: Any, fallback_id: str = "") -> str:
        site_key = str(getattr(item, "site_key", "") or "").strip()
        video_id = _clean_line(getattr(item, "video_id", ""))
        detail_url = str(getattr(item, "url", "") or "").strip()
        if site_key and video_id:
            raw_key = f"{site_key}:{video_id}"
        elif site_key and detail_url:
            raw_key = f"{site_key}:{detail_url}"
        else:
            raw_key = video_id or detail_url or fallback_id
        return sanitize_storage_key(raw_key, fallback_prefix=site_key or "vhub")

    def _to_cinema_item(self, item: Any) -> CinemaItem:
        clean_id = self._allocate_vod_id(item)
        site_key = str(getattr(item, "site_key", "") or "").strip()
        video_id = _clean_line(getattr(item, "video_id", ""))
        code = _clean_line(getattr(item, "code", ""))
        badge = _clean_line(getattr(item, "badge", ""))
        clean_title = _clean_line(getattr(item, "title", "")) or code or video_id or clean_id
        clean_key = self._clean_cinema_key(item, fallback_id=clean_id)
        return CinemaItem(
            key=clean_key,
            vod_id=clean_id,
            title=clean_title,
            source_id=site_key,
            source_name=site_key,
            remarks=code or badge,
            poster_url=str(getattr(item, "cover_url", "") or "").strip(),
            detail_url=str(getattr(item, "url", "") or "").strip(),
        )

    def _populate_queue(
        self,
        window: JavdbPlayerWindow,
        current_cinema: CinemaItem,
        queue: Sequence[Any],
    ) -> None:
        mapped: list[CinemaItem] = []
        seen_ids: set[str] = set()
        for entry in queue:
            if entry is None:
                continue
            ci = self._to_cinema_item(entry)
            if ci.vod_id in seen_ids:
                continue
            seen_ids.add(ci.vod_id)
            mapped.append(ci)

        if current_cinema.vod_id not in seen_ids:
            mapped.insert(0, current_cinema)

        if hasattr(window, "_queue") and isinstance(window._queue, list):
            window._queue = list(mapped)
            try:
                window._queue_pos = next(
                    (idx for idx, ci in enumerate(mapped) if ci.vod_id == current_cinema.vod_id),
                    0,
                )
            except Exception:  # noqa: BLE001
                window._queue_pos = 0
            return

        enqueue = getattr(window, "enqueue", None)
        if callable(enqueue):
            for ci in mapped:
                if ci.vod_id != current_cinema.vod_id:
                    try:
                        enqueue(ci)
                    except Exception:  # noqa: BLE001
                        pass

    def _normalize_subtitles(self, stream: Any) -> list[tuple[str, str, str]]:
        raw_subs = tuple(getattr(stream, "subtitles", None) or ())
        tracks: list[tuple[str, str, str]] = []
        seen_urls: set[str] = set()
        for sub in raw_subs:
            sub_url = str(getattr(sub, "url", "") or "").strip()
            if not sub_url or sub_url in seen_urls:
                continue
            scheme = urlsplit(sub_url).scheme.lower()
            if scheme in ("http", "https") and should_block_vhub_request(sub_url):
                continue
            seen_urls.add(sub_url)
            sub_lang = _clean_line(getattr(sub, "lang", ""))
            sub_label = _clean_line(getattr(sub, "label", "") or sub_lang) or f"字幕 {len(tracks) + 1}"
            tracks.append((sub_lang, sub_label, sub_url))
        return tracks

    def _call_set_external_subtitles(
        self,
        set_ext: Callable[..., Any],
        tracks: Sequence[tuple[str, str, str]],
        pref_idx: int,
    ) -> None:
        try:
            params = inspect.signature(set_ext).parameters
        except (TypeError, ValueError):
            params = {}
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kwargs: dict[str, Any] = {}
        if has_varkw or "auto_select_index" in params:
            kwargs["auto_select_index"] = pref_idx
        if has_varkw or "fetcher" in params:
            kwargs["fetcher"] = self._subtitle_fetcher
        if has_varkw or "proxy" in params:
            kwargs["proxy"] = self._resolve_proxy()
        set_ext(list(tracks), **kwargs)

    def _wire_subtitles(self, window: JavdbPlayerWindow, stream: Any, play_gen: int) -> None:
        player = getattr(window, "player", None)
        if player is None:
            return

        tracks = self._normalize_subtitles(stream)
        set_ext = getattr(player, "set_external_subtitles", None)
        if not tracks:
            if callable(set_ext):
                try:
                    set_ext(())
                    return
                except Exception:  # noqa: BLE001
                    pass
            set_track = getattr(player, "set_subtitle_track", None)
            if callable(set_track):
                try:
                    set_track(None)
                except Exception:  # noqa: BLE001
                    pass
            return

        pref_idx = _select_preferred_subtitle_index(tracks)
        _pref_lang, pref_label, pref_url = tracks[pref_idx]

        if callable(set_ext):
            try:
                self._call_set_external_subtitles(set_ext, tracks, pref_idx)
                return
            except Exception:  # noqa: BLE001
                logger.debug("vhub set_external_subtitles failed; falling back to single track", exc_info=True)

        try:
            load_url = getattr(player, "load_subtitle_url", None)
            if callable(load_url):
                load_url(pref_url, pref_label)
                return

            parsed = urlsplit(pref_url)
            scheme = parsed.scheme.lower()
            if scheme in ("", "file") or (len(scheme) == 1 and ":" in pref_url):
                local_path = QUrl(pref_url).toLocalFile() if scheme == "file" else pref_url
                load_file = getattr(player, "load_subtitle_file", None)
                if callable(load_file) and local_path and Path(local_path).is_file():
                    load_file(local_path)
                return

            if scheme == "https" and not should_block_vhub_request(pref_url):
                set_track = getattr(player, "set_subtitle_track", None)
                if callable(set_track):
                    self._start_subtitle_download(window, pref_url, pref_label, play_gen)
        except Exception:  # noqa: BLE001
            logger.debug("vhub subtitle wiring skipped due to error", exc_info=True)

    _wire_first_subtitle = _wire_subtitles

    def _start_subtitle_download(
        self,
        window: JavdbPlayerWindow,
        sub_url: str,
        sub_label: str,
        play_gen: int,
    ) -> None:
        self._cancel_subtitle_worker()
        proxy = self._resolve_proxy()
        fetcher = self._subtitle_fetcher

        def _fetch(_stop) -> Any:
            return fetcher(sub_url, source_name=sub_label, proxy=proxy)

        worker = FnWorker(_fetch, abandon=True)
        self._sub_worker = worker
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda track, err, wk=worker, w=window, lbl=sub_label, gen=play_gen: self._on_subtitle_loaded(
                w, track, err, lbl, gen, worker=wk
            ),
            Qt.QueuedConnection,
        )
        worker.start()

    def _on_subtitle_loaded(
        self,
        window: JavdbPlayerWindow,
        track: Any,
        err: Any,
        label: str,
        play_gen: int,
        worker: FnWorker | None = None,
    ) -> None:
        wk = worker if worker is not None else self._sub_worker
        if wk is not None:
            if wk is self._sub_worker:
                self._sub_worker = None
            disconnect_all(wk.done)
            release(wk)
        if self._shut or play_gen != self._play_gen or self._window is not window:
            return
        if err or not track:
            return
        player = getattr(window, "player", None)
        set_track = getattr(player, "set_subtitle_track", None)
        if callable(set_track):
            try:
                set_track(track, label or getattr(track, "source_name", ""))
            except Exception:  # noqa: BLE001
                logger.debug("vhub subtitle mount skipped", exc_info=True)

    def _cancel_subtitle_worker(self) -> None:
        worker = self._sub_worker
        self._sub_worker = None
        if worker is None:
            return
        disconnect_all(worker.done)
        worker.cancel()
        release(worker)

    def _on_player_resolve_requested(self, cinema_item: object) -> None:
        if self._shut or cinema_item is None:
            return
        vod_id = str(getattr(cinema_item, "vod_id", "") or "").strip()
        vhub_item = self._item_by_vod_id.get(vod_id)
        if vhub_item is None:
            key = str(getattr(cinema_item, "key", "") or "").strip()
            detail_url = str(getattr(cinema_item, "detail_url", "") or "").strip()
            for candidate in self._item_by_vod_id.values():
                cand_site = str(getattr(candidate, "site_key", "") or "").strip()
                cand_vid = str(getattr(candidate, "video_id", "") or "").strip()
                cand_url = str(getattr(candidate, "url", "") or "").strip()
                if key and (
                    f"{cand_site}:{cand_vid}" == key
                    or self._clean_cinema_key(candidate) == key
                ):
                    vhub_item = candidate
                    break
                if detail_url and cand_url == detail_url:
                    vhub_item = candidate
                    break
        if vhub_item is not None:
            self.resolve_item_requested.emit(vhub_item)

    def _on_player_closed(self) -> None:
        self._play_gen += 1
        self._cancel_subtitle_worker()
        self._current_item = None
        if not self._shut:
            self.player_closed.emit()


__all__ = ["VhubPlayerBridge"]
