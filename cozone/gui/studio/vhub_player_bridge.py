"""Bridge connecting 聚合视频 (vhub) stream resolution to the standalone native player window.

Reuses :class:`JavdbPlayerWindow` (which wraps :class:`JavdbPlayerHost` ->
:class:`CinemaPlayerWidget` -> :class:`LocalCinemaProxy` -> QtMultimedia FFmpeg)
without introducing a second player implementation or importing QtWebEngine.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Sequence
import importlib
import inspect
import logging
from pathlib import Path
import re
import threading
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from PySide6.QtCore import QObject, SIGNAL, Qt, QTimer, QUrl, Signal
from PySide6.QtWidgets import QWidget

from ...core.cinema_models import CinemaItem
from ...core.javdb_models import JavdbStreamCandidate
from ...core.vhub_missav import COVER_UA as DEFAULT_DESKTOP_UA
from ..qthreads import FnWorker, disconnect_all, release
from .player_tools import sanitize_storage_key
from .theme import studio_theme
from .vhub_browser import _is_valid_qobject, redact_log_text, redact_sensitive_url, should_block_vhub_request
from .widgets import _bind_theme_changed

try:
    from .section_kit import safe_disconnect as _safe_disconnect
except ImportError:  # fallback before canonical section_kit safe_disconnect is present
    from .vhub_browser import _safe_disconnect

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ...core.vhub_models import VhubStreamResult, VhubVideoItem
    from .javdb_player_window import JavdbPlayerWindow

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "JavdbPlayerWindow": (".javdb_player_window", "JavdbPlayerWindow"),
    "download_online_subtitle": ("...core.cinema_subtitles", "download_online_subtitle"),
}


def _resolve_lazy_export(name: str) -> Any:
    g = globals()
    if name in g and g[name] is not None:
        return g[name]
    mod_name, attr_name = _LAZY_EXPORTS[name]
    mod = importlib.import_module(mod_name, __package__)
    return getattr(mod, attr_name)


def _default_subtitle_fetcher(*args: Any, **kwargs: Any) -> Any:
    fn = _resolve_lazy_export("download_online_subtitle")
    return fn(*args, **kwargs)


def __getattr__(name: str) -> Any:
    if name in _LAZY_EXPORTS:
        return _resolve_lazy_export(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

logger = logging.getLogger(__name__)

_MAX_VOD_ID_TITLE_LEN = 36
_MAX_TRACKED_ITEMS = 512
_ZH_SUBTITLE_RE = re.compile(r"zh|chi|chs|cht|中文|繁|简", re.IGNORECASE)


def _select_preferred_subtitle_index(tracks: Sequence[tuple[str, str, str]]) -> int:
    """Return index of preferred Chinese subtitle track, falling back to index 0."""
    if not tracks:
        return -1
    for idx, (lang, label, _url) in enumerate(tracks):
        if _ZH_SUBTITLE_RE.search(f"{lang} {label}"):
            return idx
    return 0


def _clean_line(text: Any) -> str:
    return " ".join(str(text or "").split()).strip()


def _normalize_resume_position_ms(
    resume_position_ms: int | None = 0,
    resume_ms: int | None = 0,
) -> int:
    """Normalize optional playback resume timestamp in milliseconds (clamped >= 0)."""
    for raw in (resume_position_ms, resume_ms):
        if raw is None:
            continue
        try:
            val = int(raw)
        except (TypeError, ValueError):
            continue
        if val > 0:
            return val
    return 0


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
        if not url or url in seen or should_block_vhub_request(url):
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
    if primary_url and primary_url not in seen and not should_block_vhub_request(primary_url):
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

    resolve_item_requested = Signal(object)       # VhubVideoItem
    playback_started = Signal(object)             # VhubVideoItem
    player_closed = Signal()
    fast_maccms_fallback_requested = Signal(str)  # normalized code or title keyword

    def __init__(
        self,
        host: QWidget | None = None,
        *,
        proxy_getter: Callable[[], str | None] | None = None,
        parent: QObject | None = None,
        section_key: str = "",
        cover_fetcher_factory: Callable[[Any], Callable[[], bytes | None] | None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._host = host
        self._custom_proxy_getter = proxy_getter
        self._section_key: str = str(section_key or "").strip()
        self._cover_fetcher_factory = cover_fetcher_factory
        self._cache_ctx: dict[str, Any] | None = None
        self._window: JavdbPlayerWindow | None = None
        self._current_item: Any | None = None
        self._item_by_vod_id: OrderedDict[str, Any] = OrderedDict()
        self._vod_id_by_identity: OrderedDict[tuple[str, str, str], str] = OrderedDict()
        self._sub_worker: FnWorker | None = None
        self._resolve_worker: FnWorker | None = None
        self._pending_item: Any | None = None
        self._pending_cancels: list[Callable[[], None]] = []
        self._attached_gates: list[Any] = []
        self._subtitle_fetcher: Callable[..., Any] = _default_subtitle_fetcher
        self._play_gen = 0
        self._last_resume_position_ms = 0
        self._shut = False
        self._applied_theme_name = ""
        self._unbind_theme: Callable[[], None] | None = None

        self._resolve_timer = QTimer(self)
        self._resolve_timer.setSingleShot(True)
        self._resolve_timer.timeout.connect(self._on_resolve_timeout)

        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()

    # ------------------------------------------------------------------ properties
    @property
    def player_window(self) -> JavdbPlayerWindow | None:
        return self._window

    @property
    def current_item(self) -> Any | None:
        return self._current_item

    @property
    def playback_generation(self) -> int:
        return self._play_gen

    @property
    def last_resume_position_ms(self) -> int:
        return self._last_resume_position_ms

    @property
    def applied_theme_name(self) -> str:
        return self._applied_theme_name

    def current_position_ms(self) -> int:
        """Return the active player's current playback position in milliseconds (0 if idle)."""
        win = self._window
        if self._shut or win is None:
            return 0
        best = 0
        player = getattr(win, "player", None)
        for owner, attr in (
            (win, "current_position_ms"),
            (player, "current_position_ms"),
            (win, "_current_resume_pos_ms"),
        ):
            if owner is None:
                continue
            fn = getattr(owner, attr, None)
            if callable(fn):
                try:
                    val = int(fn() or 0)
                except (TypeError, ValueError, RuntimeError):
                    val = 0
                if val > best:
                    best = val
        if best <= 0 and player is not None:
            mp = getattr(player, "_mp", None)
            pos_fn = getattr(mp, "position", None)
            if callable(pos_fn):
                try:
                    best = max(best, int(pos_fn() or 0))
                except (TypeError, ValueError, RuntimeError):
                    pass
        if best <= 0:
            try:
                best = max(best, int(getattr(win, "_last_pos_ms", 0) or 0))
            except (TypeError, ValueError, RuntimeError):
                pass
        return max(0, best)

    # ------------------------------------------------------------------ theme
    def apply_theme(self) -> None:
        """Synchronize the standalone player window with the active Studio theme."""
        if self._shut:
            return
        self._applied_theme_name = studio_theme.name
        win = self._window
        if win is None:
            return
        fn = getattr(win, "apply_theme", None) or getattr(win, "_apply_theme", None)
        if callable(fn):
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                logger.debug("vhub player bridge theme sync skipped: %s", redact_log_text(str(exc)))

    # ------------------------------------------------------------------ cancellation & async resolution
    def begin_resolve_generation(
        self,
        item: Any = None,
        *,
        cancel_cb: Callable[[], None] | None = None,
    ) -> int:
        """Advance playback generation and cancel any stale resolvers/timers before a new selection."""
        if self._shut:
            return self._play_gen
        self.cancel_pending(bump_generation=True)
        self._pending_item = item
        if callable(cancel_cb):
            self._pending_cancels.append(cancel_cb)
        return self._play_gen

    def register_pending_cancellation(
        self,
        cancel_cb: Callable[[], None],
        *,
        gen: int | None = None,
    ) -> None:
        """Register ``cancel_cb`` for the active generation; runs immediately if stale or shut down."""
        if not callable(cancel_cb):
            return
        if self._shut or (gen is not None and gen != self._play_gen):
            try:
                cancel_cb()
            except Exception as exc:  # noqa: BLE001
                logger.debug("vhub player bridge stale cancel hook ignored: %s", redact_log_text(str(exc)))
            return
        self._pending_cancels.append(cancel_cb)

    def attach_gate_dialog(self, gate_dialog: Any) -> None:
        """Bind a verification gate dialog so closing/cancelling it immediately cancels pending resolvers."""
        self._attached_gates = [g for g in self._attached_gates if _is_valid_qobject(g)]
        if self._shut or gate_dialog is None or gate_dialog in self._attached_gates:
            return
        self._attached_gates.append(gate_dialog)
        cancelled_sig = getattr(gate_dialog, "cancelled", None)
        if cancelled_sig is not None and hasattr(cancelled_sig, "connect"):
            try:
                cancelled_sig.connect(self._on_gate_cancelled)
            except (RuntimeError, TypeError):
                pass
        reg_hook = getattr(gate_dialog, "register_cancel_hook", None)
        if callable(reg_hook):
            try:
                reg_hook(self._on_gate_cancelled)
            except Exception:  # noqa: BLE001
                pass

    def _on_gate_cancelled(self) -> None:
        if not self._shut:
            logger.debug("vhub verification gate closed; cancelling pending playback generation=%s", self._play_gen)
            self.cancel_pending(bump_generation=True)

    def cancel_pending(self, *, bump_generation: bool = True) -> int:
        """Immediately cancel any pending stream resolver, resolve timeout timer, subtitle fetch, and hooks."""
        if bump_generation:
            self._play_gen += 1
        try:
            self._resolve_timer.stop()
        except (RuntimeError, TypeError):
            pass
        self._cancel_resolve_worker()
        self._cancel_subtitle_worker()
        self._pending_item = None
        hooks = list(self._pending_cancels)
        self._pending_cancels.clear()
        for cb in hooks:
            try:
                cb()
            except Exception as exc:  # noqa: BLE001
                logger.debug("vhub player bridge cancel hook ignored: %s", redact_log_text(str(exc)))
        return self._play_gen

    def resolve_and_play_async(
        self,
        item: "VhubVideoItem",
        resolve_fn: Callable[[Callable[[], bool]], Any],
        *,
        queue: Sequence["VhubVideoItem"] = (),
        timeout_ms: int = 15_000,
        resume_position_ms: int = 0,
        resume_ms: int = 0,
        preserve_position: bool = False,
    ) -> int:
        """Resolve a stream off-thread bound to a strict playback generation token."""
        if self._shut or item is None or not callable(resolve_fn):
            return self._play_gen
        explicit_resume = _normalize_resume_position_ms(resume_position_ms, resume_ms)
        captured_resume = explicit_resume if explicit_resume > 0 else (
            self.current_position_ms() if preserve_position else 0
        )
        cancel_ev = threading.Event()
        gen = self.begin_resolve_generation(item, cancel_cb=cancel_ev.set)
        q_snapshot = tuple(queue or ())

        def _work(stop) -> Any:
            def _is_cancelled() -> bool:
                return bool(cancel_ev.is_set() or stop() or self._shut or gen != self._play_gen)

            if _is_cancelled():
                return None
            return resolve_fn(_is_cancelled)

        worker = FnWorker(_work, abandon=True)
        self._resolve_worker = worker
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda stream, err, wk=worker, it=item, q=q_snapshot, g=gen, rpos=captured_resume, keep=bool(
                preserve_position and explicit_resume <= 0
            ): self._on_resolve_finished(
                wk,
                it,
                stream,
                err,
                q,
                g,
                resume_position_ms=rpos,
                preserve_live_position=keep,
            ),
            Qt.QueuedConnection,
        )
        if timeout_ms > 0:
            self._resolve_timer.start(int(timeout_ms))
        worker.start()
        return gen

    def _on_resolve_timeout(self) -> None:
        if self._shut:
            return
        logger.debug("vhub stream resolve timed out for generation=%s", self._play_gen)
        self.cancel_pending(bump_generation=True)

    def _on_resolve_finished(
        self,
        worker: FnWorker,
        item: Any,
        stream: Any,
        err: Any,
        queue: Sequence[Any],
        play_gen: int,
        *,
        resume_position_ms: int = 0,
        preserve_live_position: bool = False,
    ) -> None:
        if worker is self._resolve_worker:
            self._resolve_worker = None
            try:
                self._resolve_timer.stop()
            except (RuntimeError, TypeError):
                pass
        disconnect_all(worker.done)
        release(worker)
        if self._shut or play_gen != self._play_gen:
            logger.debug(
                "vhub player bridge dropped stale resolved stream gen=%s active=%s url=%s",
                play_gen,
                self._play_gen,
                redact_sensitive_url(getattr(stream, "url", "")),
            )
            return
        if err is not None or stream is None:
            logger.debug(
                "vhub stream resolve failed gen=%s err=%s",
                play_gen,
                redact_log_text(str(err or "empty")),
            )
            return
        eff_resume = _normalize_resume_position_ms(resume_position_ms)
        if preserve_live_position:
            eff_resume = max(eff_resume, self.current_position_ms())
        if eff_resume > 0:
            self.play_stream(
                item,
                stream,
                queue=queue,
                expected_gen=play_gen,
                resume_position_ms=eff_resume,
            )
        else:
            self.play_stream(item, stream, queue=queue, expected_gen=play_gen)

    def _cancel_resolve_worker(self) -> None:
        worker = self._resolve_worker
        self._resolve_worker = None
        if worker is None:
            return
        disconnect_all(worker.done)
        worker.cancel()
        release(worker)

    def play_if_current(
        self,
        play_gen: int,
        item: "VhubVideoItem",
        stream: "VhubStreamResult",
        *,
        queue: Sequence["VhubVideoItem"] = (),
        resume_position_ms: int = 0,
        resume_ms: int = 0,
        preserve_position: bool = False,
    ) -> bool:
        """Start playback strictly if ``play_gen`` matches the current generation."""
        eff_resume = _normalize_resume_position_ms(resume_position_ms, resume_ms)
        if eff_resume <= 0 and preserve_position:
            eff_resume = self.current_position_ms()
        if eff_resume > 0:
            return self.play_stream(
                item,
                stream,
                queue=queue,
                expected_gen=play_gen,
                resume_position_ms=eff_resume,
            )
        return self.play_stream(item, stream, queue=queue, expected_gen=play_gen)

    def switch_source_stream(
        self,
        item: "VhubVideoItem",
        stream: "VhubStreamResult",
        *,
        queue: Sequence["VhubVideoItem"] = (),
        expected_gen: int | None = None,
        resume_position_ms: int | None = None,
    ) -> bool:
        """Switch playback to an alternate source, carrying over the active position by default."""
        if resume_position_ms is None:
            eff_resume = self.current_position_ms()
        else:
            eff_resume = _normalize_resume_position_ms(resume_position_ms)
        return self.play_stream(
            item,
            stream,
            queue=queue,
            expected_gen=expected_gen,
            resume_position_ms=eff_resume,
        )

    def switch_source_async(
        self,
        item: "VhubVideoItem",
        resolve_fn: Callable[[Callable[[], bool]], Any],
        *,
        queue: Sequence["VhubVideoItem"] = (),
        timeout_ms: int = 15_000,
        resume_position_ms: int | None = None,
    ) -> int:
        """Resolve an alternate source asynchronously and seek to the prior playback timestamp."""
        if resume_position_ms is None:
            return self.resolve_and_play_async(
                item,
                resolve_fn,
                queue=queue,
                timeout_ms=timeout_ms,
                preserve_position=True,
            )
        return self.resolve_and_play_async(
            item,
            resolve_fn,
            queue=queue,
            timeout_ms=timeout_ms,
            resume_position_ms=_normalize_resume_position_ms(resume_position_ms),
        )

    @staticmethod
    def _invoke_window_play(
        window: Any,
        cinema_item: CinemaItem,
        candidates: Sequence[JavdbStreamCandidate],
        *,
        headers_for: Callable[[str], dict[str, str]],
        resume_position_ms: int = 0,
    ) -> bool:
        play_fn = window.play
        eff_resume = max(0, int(resume_position_ms or 0))
        kwargs: dict[str, Any] = {
            "index": 0,
            "is_preview": False,
            "headers_for": headers_for,
        }
        try:
            params = inspect.signature(play_fn).parameters
        except (TypeError, ValueError):
            params = {}
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if "resume_ms" in params or (has_varkw and "resume_position_ms" not in params):
            kwargs["resume_ms"] = eff_resume
        elif "resume_position_ms" in params:
            kwargs["resume_position_ms"] = eff_resume
        return bool(play_fn(cinema_item, candidates, **kwargs))

    def request_fast_maccms_fallback(self, item: Any = None, *, keyword: str = "") -> str:
        """Cancel blocked web stream resolution and emit ``fast_maccms_fallback_requested`` with code/title."""
        if self._shut:
            return ""
        from ...core.vhub_models import extract_av_code

        target = item if item is not None else (self._pending_item or self._current_item)
        kw = _clean_line(keyword)
        if not kw and target is not None:
            raw_code = _clean_line(getattr(target, "code", ""))
            raw_title = _clean_line(getattr(target, "title", ""))
            raw_url = str(getattr(target, "url", "") or "").strip()
            kw = raw_code or extract_av_code(raw_title) or extract_av_code(raw_url) or raw_title
        self.cancel_pending(bump_generation=True)
        self.fast_maccms_fallback_requested.emit(kw)
        return kw

    # ------------------------------------------------------------------ public api
    def play_stream(
        self,
        item: "VhubVideoItem",
        stream: "VhubStreamResult",
        *,
        queue: Sequence["VhubVideoItem"] = (),
        expected_gen: int | None = None,
        resume_position_ms: int = 0,
        resume_ms: int = 0,
        preserve_position: bool = False,
    ) -> bool:
        """Start native playback for ``item`` using resolved ``stream`` and optional ``queue``."""
        if self._shut or item is None or stream is None:
            return False
        if expected_gen is not None and expected_gen != self._play_gen:
            logger.debug(
                "vhub player bridge ignored stale play_stream gen=%s current=%s url=%s",
                expected_gen,
                self._play_gen,
                redact_sensitive_url(getattr(stream, "url", "")),
            )
            return False

        headers = _normalize_stream_headers(stream)
        candidates = _build_candidates(item, stream, headers)
        if not candidates:
            return False

        eff_resume = _normalize_resume_position_ms(resume_position_ms, resume_ms)
        if eff_resume <= 0 and preserve_position:
            eff_resume = self.current_position_ms()

        play_gen = self.cancel_pending(bump_generation=True)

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

        started = self._invoke_window_play(
            window,
            cinema_item,
            candidates,
            headers_for=_headers_for,
            resume_position_ms=eff_resume,
        )
        if not started:
            logger.debug(
                "vhub player bridge failed to start stream url=%s",
                redact_sensitive_url(candidates[0].url),
            )
            return False

        self._current_item = item
        self._last_resume_position_ms = eff_resume
        logger.debug(
            "vhub player bridge started stream gen=%s resume_ms=%s url=%s",
            play_gen,
            eff_resume,
            redact_sensitive_url(candidates[0].url),
        )
        self._populate_stream_cache_context(window, item, stream, candidates[0].url, headers, cinema_item)
        self._wire_subtitles(window, stream, play_gen)
        self.playback_started.emit(item)
        return True

    def set_cache_options(
        self,
        *,
        section_key: str = "",
        cover_fetcher_factory: Callable[[Any], Callable[[], bytes | None] | None] | None = None,
    ) -> None:
        """Configure default portal section key and optional per-item cover fetcher factory."""
        if section_key:
            self._section_key = str(section_key).strip()
        if cover_fetcher_factory is not None:
            self._cover_fetcher_factory = cover_fetcher_factory

    def set_cache_context(
        self,
        *,
        section_key: str,
        source_key: str,
        item_id: str,
        title: str,
        stream_url: str,
        headers: dict[str, str] | None = None,
        cover_url: str = "",
        cover_fetcher: Callable[[], bytes | None] | None = None,
        is_preview: bool = False,
        is_local: bool = False,
    ) -> None:
        """Set or override the active player window's local-cache context."""
        clean_url = str(stream_url or "").strip()
        local_flag = bool(is_local) or clean_url.lower().startswith("file:")
        self._cache_ctx = {
            "section_key": str(section_key or "").strip() or self._section_key or "vhub",
            "source_key": str(source_key or "").strip(),
            "item_id": str(item_id or "").strip(),
            "title": str(title or "").strip(),
            "stream_url": clean_url,
            "headers": dict(headers or {}),
            "cover_url": str(cover_url or "").strip(),
            "cover_fetcher": cover_fetcher,
            "is_preview": bool(is_preview),
            "is_local": local_flag,
        }
        win = self._window
        if win is not None and hasattr(win, "set_cache_context"):
            win.set_cache_context(
                section_key=str(self._cache_ctx["section_key"]),
                source_key=str(self._cache_ctx["source_key"]),
                item_id=str(self._cache_ctx["item_id"]),
                title=str(self._cache_ctx["title"]),
                stream_url=clean_url,
                headers=dict(headers or {}),
                cover_url=str(self._cache_ctx["cover_url"]),
                cover_fetcher=cover_fetcher,
                is_preview=bool(is_preview),
                is_local=local_flag,
            )

    def _populate_stream_cache_context(
        self,
        window: JavdbPlayerWindow,
        item: Any,
        stream: Any,
        active_url: str,
        headers: dict[str, str],
        cinema_item: CinemaItem,
    ) -> None:
        site_key = str(getattr(item, "site_key", "") or "").strip()
        eff_section = self._section_key or ("p5vod" if site_key == "p5vod" else "vhub")
        eff_source = site_key or eff_section
        item_id = (
            str(getattr(item, "video_id", "") or "").strip()
            or str(getattr(item, "url", "") or "").strip()
            or cinema_item.vod_id
        )
        cover_url = str(getattr(item, "cover_url", "") or "").strip()
        cover_fetcher = None
        if callable(self._cover_fetcher_factory):
            try:
                cover_fetcher = self._cover_fetcher_factory(item)
            except Exception:  # noqa: BLE001
                cover_fetcher = None
        is_preview = bool(getattr(stream, "is_preview", False))
        self.set_cache_context(
            section_key=eff_section,
            source_key=eff_source,
            item_id=item_id,
            title=cinema_item.title,
            stream_url=active_url,
            headers=headers,
            cover_url=cover_url,
            cover_fetcher=cover_fetcher,
            is_preview=is_preview,
            is_local=active_url.lower().startswith("file:"),
        )

    def play_local_file(
        self,
        item: Any,
        local_path: str | Path,
        *,
        queue: Sequence[Any] = (),
        section_key: str = "",
        resume_position_ms: int = 0,
        resume_ms: int = 0,
        preserve_position: bool = False,
    ) -> bool:
        """Open a locally cached video file directly via ``file://`` with zero network traffic."""
        if self._shut or item is None:
            return False
        path_obj = Path(str(local_path or ""))
        if not path_obj.is_file():
            return False
        file_url = QUrl.fromLocalFile(str(path_obj.resolve())).toString()
        if not file_url:
            return False

        eff_resume = _normalize_resume_position_ms(resume_position_ms, resume_ms)
        if eff_resume <= 0 and preserve_position:
            eff_resume = self.current_position_ms()

        play_gen = self.cancel_pending(bump_generation=True)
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

        cand = JavdbStreamCandidate(
            url=file_url,
            label="本地缓存",
            kind="full",
            mime="video/mp4",
            quality="本地",
            referer="",
        )
        started = self._invoke_window_play(
            window,
            cinema_item,
            (cand,),
            headers_for=lambda _u: {},
            resume_position_ms=eff_resume,
        )
        if not started:
            logger.debug(
                "vhub player bridge failed to start local media url=%s",
                redact_sensitive_url(file_url),
            )
            return False

        self._current_item = item
        self._last_resume_position_ms = eff_resume
        logger.debug(
            "vhub player bridge started local media gen=%s resume_ms=%s url=%s",
            play_gen,
            eff_resume,
            redact_sensitive_url(file_url),
        )
        site_key = str(getattr(item, "site_key", "") or "").strip()
        eff_section = str(section_key or self._section_key or ("p5vod" if site_key == "p5vod" else "vhub")).strip()
        eff_source = site_key or eff_section
        item_id = (
            str(getattr(item, "video_id", "") or "").strip()
            or str(getattr(item, "url", "") or "").strip()
            or cinema_item.vod_id
        )
        self.set_cache_context(
            section_key=eff_section,
            source_key=eff_source,
            item_id=item_id,
            title=cinema_item.title,
            stream_url=file_url,
            headers={},
            cover_url=str(getattr(item, "cover_url", "") or "").strip(),
            is_preview=False,
            is_local=True,
        )
        self.playback_started.emit(item)
        return True

    def stop_and_close(self) -> None:
        """Stop active playback and hide the player window without permanently shutting down the bridge."""
        self.cancel_pending(bump_generation=True)
        self._current_item = None
        self._last_resume_position_ms = 0
        self._cache_ctx = None
        win = self._window
        if win is None:
            return
        try:
            if hasattr(win, "stop_and_close"):
                win.stop_and_close()
                return
        except Exception as exc:  # noqa: BLE001
            logger.debug("vhub player bridge stop_and_close ignored error: %s", redact_log_text(str(exc)))
        self.stop()
        try:
            if hasattr(win, "hide"):
                win.hide()
        except Exception:  # noqa: BLE001
            pass

    def stop(self) -> None:
        """Stop active playback without destroying the standalone player window."""
        self.cancel_pending(bump_generation=True)
        self._current_item = None
        self._last_resume_position_ms = 0
        self._cache_ctx = None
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
        except Exception as exc:  # noqa: BLE001
            logger.debug("vhub player bridge stop ignored error: %s", redact_log_text(str(exc)))

    def _stop_owned_timers(self) -> None:
        if _is_valid_qobject(self._resolve_timer):
            try:
                self._resolve_timer.stop()
            except (RuntimeError, TypeError):
                pass
        try:
            for timer in self.findChildren(QTimer):
                if _is_valid_qobject(timer) and timer.isActive():
                    try:
                        timer.stop()
                    except (RuntimeError, TypeError):
                        pass
        except (RuntimeError, TypeError):
            pass

    def shutdown(self) -> None:
        """Idempotently shut down timers, workers, and player window, releasing all references."""
        self._shut = True
        self._stop_owned_timers()
        unbind = getattr(self, "_unbind_theme", None)
        self._unbind_theme = None
        if callable(unbind):
            unbind()
        self.cancel_pending(bump_generation=True)
        self._stop_owned_timers()
        if _is_valid_qobject(self._resolve_timer):
            _safe_disconnect(getattr(self._resolve_timer, "timeout", None), self._on_resolve_timeout)
        gates = list(self._attached_gates)
        self._attached_gates.clear()
        for gate in gates:
            _safe_disconnect(getattr(gate, "cancelled", None), self._on_gate_cancelled)

        win = self._window
        self._window = None
        self._current_item = None
        self._last_resume_position_ms = 0
        self._cache_ctx = None
        self._cover_fetcher_factory = None
        self._custom_proxy_getter = None
        self._item_by_vod_id.clear()
        self._vod_id_by_identity.clear()
        self._host = None

        if win is not None:
            _safe_disconnect(getattr(win, "resolve_requested", None), self._on_player_resolve_requested)
            _safe_disconnect(getattr(win, "closed", None), self._on_player_closed)
            _safe_disconnect(getattr(win, "cache_requested", None), self._on_player_cache_requested)
            try:
                if hasattr(win, "shutdown"):
                    win.shutdown()
                elif hasattr(win, "close"):
                    win.close()
            except Exception as exc:  # noqa: BLE001
                logger.debug("vhub player bridge shutdown ignored error: %s", redact_log_text(str(exc)))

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
            win_cls = _resolve_lazy_export("JavdbPlayerWindow")
            win = win_cls(self._resolve_proxy, parent_window=parent_win)
            win.resolve_requested.connect(self._on_player_resolve_requested)
            win.closed.connect(self._on_player_closed)
            if hasattr(win, "cache_requested"):
                win.cache_requested.connect(self._on_player_cache_requested)
            self._window = win
            self.apply_theme()
        return self._window

    def _on_player_cache_requested(self) -> None:
        if self._shut:
            return
        win = self._window
        ctx = win.cache_context() if (win is not None and hasattr(win, "cache_context")) else None
        if ctx is None:
            ctx = dict(self._cache_ctx) if self._cache_ctx is not None else None
        if not ctx:
            if win is not None and hasattr(win, "set_cache_status_hint"):
                win.set_cache_status_hint("当前无可缓存的视频", level="info")
            return
        stream_url = str(ctx.get("stream_url") or "").strip()
        if bool(ctx.get("is_local")) or stream_url.lower().startswith("file:"):
            if win is not None and hasattr(win, "set_cache_status_hint"):
                win.set_cache_status_hint("当前已是本地缓存文件", level="info")
            return
        if not stream_url:
            if win is not None and hasattr(win, "set_cache_status_hint"):
                win.set_cache_status_hint("当前视频暂无可缓存地址", level="warn")
            return
        try:
            from ...core.db_cache_manager import shared_portal_cache_manager

            mgr = shared_portal_cache_manager()
            _task, outcome = mgr.enqueue_video(
                section_key=str(ctx.get("section_key") or self._section_key or "vhub"),
                source_key=str(ctx.get("source_key") or self._section_key or "vhub"),
                item_id=str(ctx.get("item_id") or ""),
                title=str(ctx.get("title") or "视频"),
                stream_url=stream_url,
                headers=dict(ctx.get("headers") or {}),
                cover_url=str(ctx.get("cover_url") or ""),
                cover_fetcher=ctx.get("cover_fetcher"),
                is_preview=bool(ctx.get("is_preview", False)),
            )
            if outcome == "already_cached":
                msg, lvl = "已缓存到本地", "ok"
            elif outcome == "already_queued":
                msg, lvl = "已在缓存队列", "info"
            else:
                msg, lvl = "已加入本地缓存", "ok"
        except Exception as exc:  # noqa: BLE001
            logger.debug("vhub player cache enqueue failed: %s", redact_log_text(str(exc)))
            msg, lvl = f"缓存失败：{redact_log_text(str(exc))}", "err"
        if win is not None and hasattr(win, "set_cache_status_hint"):
            win.set_cache_status_hint(msg, level=lvl)

    def _allocate_vod_id(self, item: Any) -> str:
        ident = _item_identity(item)
        existing = self._vod_id_by_identity.get(ident)
        if existing is not None:
            self._vod_id_by_identity.move_to_end(ident)
            self._item_by_vod_id[existing] = item
            self._item_by_vod_id.move_to_end(existing)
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
        self._vod_id_by_identity.move_to_end(ident)
        self._item_by_vod_id[candidate] = item
        self._item_by_vod_id.move_to_end(candidate)
        self._trim_tracked_items()
        return candidate

    def _trim_tracked_items(self) -> None:
        if len(self._item_by_vod_id) <= _MAX_TRACKED_ITEMS:
            return
        protected_ids: set[str] = set()
        if self._current_item is not None:
            cur_id = self._vod_id_by_identity.get(_item_identity(self._current_item))
            if cur_id:
                protected_ids.add(cur_id)
        if self._pending_item is not None:
            pend_id = self._vod_id_by_identity.get(_item_identity(self._pending_item))
            if pend_id:
                protected_ids.add(pend_id)
        win = self._window
        if win is not None and hasattr(win, "_queue"):
            for ci in getattr(win, "_queue", ()) or ():
                vid = str(getattr(ci, "vod_id", "") or "").strip()
                if vid:
                    protected_ids.add(vid)
        for old_ident, old_vod_id in list(self._vod_id_by_identity.items()):
            if len(self._item_by_vod_id) <= _MAX_TRACKED_ITEMS:
                break
            if old_vod_id in protected_ids:
                continue
            self._vod_id_by_identity.pop(old_ident, None)
            self._item_by_vod_id.pop(old_vod_id, None)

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
            except Exception as exc:  # noqa: BLE001
                logger.debug("vhub set_external_subtitles failed: %s", redact_log_text(str(exc)))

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
        except Exception as exc:  # noqa: BLE001
            logger.debug("vhub subtitle wiring skipped: %s", redact_log_text(str(exc)))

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

        def _fetch(stop) -> Any:
            if stop() or self._shut or play_gen != self._play_gen:
                return None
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
            if err:
                logger.debug("vhub subtitle fetch ignored error: %s", redact_log_text(str(err)))
            return
        player = getattr(window, "player", None)
        set_track = getattr(player, "set_subtitle_track", None)
        if callable(set_track):
            try:
                set_track(track, label or getattr(track, "source_name", ""))
            except Exception as exc:  # noqa: BLE001
                logger.debug("vhub subtitle mount skipped: %s", redact_log_text(str(exc)))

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
        self.cancel_pending(bump_generation=True)
        self._current_item = None
        self._last_resume_position_ms = 0
        self._cache_ctx = None
        if not self._shut:
            self.player_closed.emit()


__all__ = ["VhubPlayerBridge", "redact_sensitive_url", "redact_log_text"]
