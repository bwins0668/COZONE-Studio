"""Renew only the two fixed anonymous music leases at actual worker start.

The queued TaskSpec is the user's approval snapshot. It is never changed here.
Stable catalogue/recording/format identity and all known quality facts are
rechecked before a newly resolved URL can be used for network transfer. This is
not a generic resolver: source stores, imported endpoints and accounts are not
consulted, and stable public providers incur no extra request.
"""

from __future__ import annotations

import math
import sys
import time

from .aggregation_models import CatalogItem, DownloadOption
from .audio_quality import AudioQuality
from .collection_admission import create_collection_spec
from .collection_intent import collection_from_spec
from .errors import EngineError, UnsupportedError
from .media_admission import candidate_from_spec
from .media_discovery import MediaCandidate
from .media_transport import MediaCancelled, MediaCleanupError, MediaTransportError

EXPIRING_MUSIC_PROVIDERS = frozenset(("bilibili_music", "netease_music"))
MAX_REFRESH_SECONDS = 60.0
MAX_REFRESH_OPTIONS = 256


def _now():
    return time.monotonic()


def _create_provider(provider_id):
    # A closed, lazy factory. Neither an imported source's identifier nor a
    # stored module/class/path can select executable code or credentials.
    if provider_id == "bilibili_music":
        from .bilibili_music_provider import BilibiliMusicProvider

        return BilibiliMusicProvider()
    if provider_id == "netease_music":
        from .netease_music_provider import NetEaseMusicProvider

        return NetEaseMusicProvider()
    raise UnsupportedError("该来源不使用临时音乐地址刷新")


def _timeout(value):
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= MAX_REFRESH_SECONDS:
        raise UnsupportedError("音乐地址重新解析时限无效")
    return float(value)


def _cancelled(cancel):
    if cancel is None:
        return False
    if not callable(cancel):
        raise UnsupportedError("音乐地址重新解析取消状态无效")
    value = cancel()
    if type(value) is not bool:
        raise UnsupportedError("音乐地址重新解析取消状态无效")
    return value


def _quality_matches(old, fresh):
    if old is None:
        return
    if fresh is None:
        raise UnsupportedError("来源未重新提供已选择的音质信息，未使用旧地址或降级音质")
    if not isinstance(fresh, AudioQuality):
        raise UnsupportedError("来源返回的音乐音质信息无效")
    previous = AudioQuality.from_dict(old)
    # A new API response is a source claim, not another local file probe. The
    # independent publication validator still verifies the downloaded bytes.
    for name in ("codec", "container", "sample_rate", "bit_depth", "channels", "lossless"):
        expected, actual = getattr(previous, name), getattr(fresh, name)
        if expected not in (None, "") and actual != expected:
            raise UnsupportedError("来源当前编码或音质与已选版本不符，请重新选择，未自动换曲或降级")
    if previous.bitrate is not None and (fresh.bitrate is None or fresh.bitrate < previous.bitrate):
        raise UnsupportedError("来源当前码率低于已选版本，请重新选择，未自动降级")


def refresh_collection_candidate(spec, candidate, *, cancel=None, timeout=25) -> MediaCandidate:
    """Return a renewed candidate without editing the original TaskSpec.

    Only fixed Bilibili/NetEase music providers are eligible. ``detail`` is
    called by stable item identity, never by the old CDN URL; no new search,
    implicit quality choice, account lookup or SourceStore access is allowed.
    The engine calls this after dry-run/existing-file exits, before its probe.
    """
    try:
        intent = collection_from_spec(spec)
    except (TypeError, ValueError) as error:
        raise UnsupportedError(str(error)) from None
    if intent is None or intent["provider_id"] not in EXPIRING_MUSIC_PROVIDERS:
        return candidate
    if intent["kind"] != "music":
        raise UnsupportedError("临时音乐来源的任务类型不符")
    original = candidate_from_spec(spec)
    if not isinstance(candidate, MediaCandidate) or candidate != original:
        raise UnsupportedError("音乐地址与原选中任务不一致，未重新解析")
    if candidate.kind != "audio":
        raise UnsupportedError("临时音乐来源只能重新解析已选择的音频")

    deadline = _now() + _timeout(timeout)

    def check():
        if _cancelled(cancel):
            raise MediaCancelled("音乐地址重新解析已取消")
        if _now() >= deadline:
            raise MediaTransportError("音乐地址重新解析超时，请重试")

    def stopped():
        return _cancelled(cancel) or _now() >= deadline

    check()
    try:
        provider = _create_provider(intent["provider_id"])
    except ImportError:
        raise UnsupportedError("当前版本缺少该音乐来源的地址刷新能力，未使用旧地址") from None
    except (EngineError, MediaTransportError):
        raise
    except Exception:
        check()
        raise MediaTransportError("音乐来源未能开始重新解析，未使用旧地址") from None
    try:
        check()
        info = getattr(provider, "info", None)
        if getattr(info, "id", None) != intent["provider_id"] or getattr(info, "kind", None) != "music":
            raise UnsupportedError("音乐刷新来源身份无效")
        # Deliberately pass no CDN URL, account, source store, imported config or
        # previous preview flags to the provider's independent current checks.
        item = CatalogItem(
            intent["provider_id"],
            intent["item_id"],
            "music",
            intent["title"],
            source_url=intent["source_url"],
            evidence=("collection:worker_refresh",),
        )
        try:
            options = provider.detail(item, cancel=stopped, timeout=max(0.001, deadline - _now()), proxy=spec.proxy)
        except MediaCancelled:
            check()
            raise
        except (EngineError, MediaTransportError):
            raise
        except Exception:
            check()
            raise MediaTransportError("音乐地址重新解析失败，请重试或重新选择该版本；未使用旧地址") from None
        check()
        if not isinstance(options, (tuple, list)) or len(options) > MAX_REFRESH_OPTIONS:
            raise UnsupportedError("来源返回的音乐格式列表无效")
        if any(
            not isinstance(option, DownloadOption)
            or option.provider_id != intent["provider_id"]
            or option.item_id != intent["item_id"]
            for option in options
        ):
            raise UnsupportedError("来源返回了不同的音乐作品，未自动替换")
        matches = [option for option in options if option.option_id == intent["option_id"]]
        if len(matches) != 1:
            raise UnsupportedError("原选中音乐版本已不可用或身份重复，请重新选择；未自动换曲或换音质")
        fresh = matches[0]
        if fresh.recording_id != intent["recording_id"]:
            raise UnsupportedError("来源录音或分P与已选版本不符，未自动替换")
        if not fresh.downloadable or fresh.availability != "public" or fresh.drm or fresh.redacted:
            raise UnsupportedError("该音乐版本当前不是可匿名保存的完整资源，未使用试听或旧地址")
        if candidate.mime and fresh.mime != candidate.mime:
            raise UnsupportedError("来源当前媒体类型与已选版本不符，未自动替换")
        if fresh.source_url and intent["source_url"] and fresh.source_url != intent["source_url"]:
            raise UnsupportedError("来源当前作品页面与已选版本不符，未自动替换")
        _quality_matches(intent["quality"], fresh.quality)
        try:
            approved = create_collection_spec(
                item,
                fresh,
                spec.out_dir,
                selected=True,
                lossless_only=intent["lossless_only"],
                options=spec.options,
                ffmpeg=spec.ffmpeg,
                proxy=spec.proxy,
            )
            renewed = collection_from_spec(approved)
            # Reuse the canonical admission rules for MIME/format rather than
            # interpreting a provider's human-readable label as a new format.
            if renewed["format"] != intent["format"]:
                raise UnsupportedError("来源当前文件格式与已选版本不符，未自动替换")
            result = candidate_from_spec(approved)
        except (TypeError, ValueError) as error:
            raise UnsupportedError(str(error)) from None
        check()
    finally:
        pending_error = sys.exc_info()[1]
        # A provider owns any anonymous guest state it creates. Clear it on
        # success, refusal, timeout and cancellation before using a fresh URL.
        try:
            close = getattr(provider, "close", None)
            if callable(close):
                close()
        except Exception as error:
            # Retain real ownership and the non-retryable cleanup classification;
            # a generic transport failure would incorrectly enable a new job.
            ownership = getattr(error, "ownership", None)
            if ownership is None:
                ownership = {"provider_id": intent["provider_id"], "provider": provider}
            if getattr(pending_error, "cleanup_uncertain", False):
                ownership = {
                    "resolution": getattr(pending_error, "ownership", {}),
                    "resolution_error": pending_error,
                    "close": ownership,
                }
            raise MediaCleanupError("音乐来源会话清理未完成，未使用重新解析或旧地址", ownership=ownership) from None
    check()
    return result


__all__ = ["EXPIRING_MUSIC_PROVIDERS", "refresh_collection_candidate"]
