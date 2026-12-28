"""Save explicitly selected public files through the anonymous guarded transport."""
from __future__ import annotations

import os
from pathlib import Path
import re
import stat
import time
from urllib.parse import urlsplit, urlunsplit

from ..core.errors import (DiskFullError, EngineError, LocalError, NeedLoginError, PermanentError, RateLimitedError,
                           TransientError, UnsupportedError, local_kind)
from ..core.events import Emitter
from ..core.media_admission import candidate_filename, candidate_from_spec, mime_type
from ..core.media_discovery import MediaCandidate
from ..core.models import TaskSpec
from ..core.task_state import free_space
from .base import Engine, is_dry_run
from .bandwidth_runtime import MediaBudget, active_budget
from .netdisk import close_quietly

MAX_CAPTURE_BYTES = 64 * 1024 ** 3
_REP = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_HTML = re.compile(rb"(?is)^\s*(?:<!doctype\s+html\b|<html\b|<head\b|<body\b|<script\b)")
_SRT = re.compile(r"\d\d:\d\d:\d\d[,.]\d{3}\s*-->")
_LRC = re.compile(r"\[\d{1,3}:\d\d(?:[.:]\d{1,3})?\]")


def _integer(value, default=0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return default


def _reparse(path: Path):
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & _REP)


def prepare_output(spec: TaskSpec, candidate: MediaCandidate, *, create: bool = False,
                   content_type: str = "", extension: str = "") -> Path:
    """Plan under sites/media; optionally create safe parents, never the final file.

    The selected root may itself be an intentionally chosen junction. After
    resolving it, every child created by this pipeline must remain a real folder.
    create=False is pure path construction for dry-run and never stats the disk.
    """
    directory = os.fspath(spec.out_dir)
    if not isinstance(directory, str) or not os.path.isabs(directory) or "\x00" in directory:
        raise UnsupportedError("媒体保存目录无效，请重新选择绝对目录")
    from ..core.collection_intent import collection_from_spec, collection_identity

    try:
        collection = collection_from_spec(spec)
    except (TypeError, ValueError) as error:
        raise UnsupportedError(str(error)) from None
    parts = ("sites", "media")
    filename = candidate_filename(candidate, content_type=content_type, extension=extension)
    if collection is not None:
        from ..core.media_admission import _safe_segment

        # The only writable namespace is chosen by this enum; provider/item
        # fields can never add arbitrary paths. Existing non-collection names
        # remain byte-for-byte compatible.
        parts = (collection["kind"], _safe_segment(collection["provider_id"]))
        safe_suffix = Path(filename).suffix
        if extension and extension.lower() != safe_suffix:
            raise UnsupportedError("聚合保存扩展名无效")
        aliases = {"alac": "m4a", "aif": "aiff", "oga": "ogg"}
        declared = aliases.get(collection["format"], collection["format"])
        suffix = safe_suffix if extension or not declared else "." + declared
        if extension and declared and suffix != "." + declared:
            raise UnsupportedError("聚合保存格式与所选版本不一致")
        digest = collection_identity(collection).rsplit(":", 1)[1][:20]
        # A readable title first; the short digest keeps versions/tracks distinct.
        label = collection["title"]
        if suffix and label.lower().endswith(suffix.lower()) and len(label) > len(suffix):
            label = label[:-len(suffix)]
        filename = _safe_segment(label, limit=72) + "-" + digest[:8] + suffix
    root = Path(os.path.normpath(directory))
    if not create:
        return root.joinpath(*parts) / filename
    try:
        root.mkdir(parents=True, exist_ok=True)
        root = root.resolve(strict=True)
        folder = root
        for part in parts:
            folder = folder / part
            try:
                folder.mkdir()
            except FileExistsError:
                pass
            if _reparse(folder) or not folder.is_dir():
                raise UnsupportedError("媒体目录包含链接或重解析点，未写入文件")
        target = folder / filename
        if not target.parent.resolve(strict=True).is_relative_to(root):
            raise UnsupportedError("媒体保存路径超出选择的目录")
        if target.is_symlink() or (target.exists() and _reparse(target)):
            raise UnsupportedError("媒体目标是链接或重解析点，未写入文件")
        return target
    except OSError as error:
        raise LocalError("无法创建媒体保存目录，请检查路径与写入权限", local=local_kind(error) or "root") from None


def _text_prefix(prefix: bytes) -> str | None:
    try:
        if prefix.startswith((b"\xff\xfe", b"\xfe\xff")):
            text = prefix.decode("utf-16")
        else:
            text = prefix.decode("utf-8-sig")
    except UnicodeError:
        text = None
        # The bounded prefix may end inside a multi-byte character; Chinese
        # plain-text books are also commonly GB18030 rather than UTF-8.
        for encoding in ("utf-8-sig", "gb18030"):
            for trim in (1, 2, 3, 0):
                try:
                    text = prefix[:len(prefix) - trim].decode(encoding)
                    break
                except UnicodeError:
                    continue
            if text is not None:
                break
        if text is None:
            return None
    if any(ord(char) < 32 and char not in "\t\r\n" for char in text):
        return None
    return text


def _signature(candidate: MediaCandidate, prefix: bytes) -> tuple[str, str]:
    """Recognize a bounded prefix; does not pretend to fully decode a media file."""
    if prefix.startswith(b"\xff\xd8\xff"):
        return "image", ".jpg"
    if prefix.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image", ".png"
    if prefix.startswith((b"GIF87a", b"GIF89a")):
        return "image", ".gif"
    if prefix.startswith((b"II*\x00", b"MM\x00*")):
        return "image", ".tiff"
    if prefix.startswith(b"BM") and len(prefix) >= 18:
        return "image", ".bmp"
    if prefix.startswith(b"\x00\x00\x01\x00"):
        return "image", ".ico"
    if len(prefix) >= 12 and prefix[4:8] == b"ftyp":
        brands = prefix[8:64].lower()
        if b"avif" in brands or b"avis" in brands:
            return "image", ".avif"
        if any(brand in brands for brand in (b"heic", b"heix", b"mif1", b"heif")):
            return "image", ".heic"
        return ("audio", ".m4a") if candidate.kind == "audio" else ("video", ".mp4")
    if prefix.startswith(b"RIFF") and len(prefix) >= 12:
        if prefix[8:12] == b"WAVE":
            return "audio", ".wav"
        if prefix[8:12] == b"WEBP":
            return "image", ".webp"
        if prefix[8:12] == b"AVI ":
            return "video", ".avi"
    if prefix.startswith(b"\x1aE\xdf\xa3"):
        return ("audio", ".weba") if candidate.kind == "audio" else ("video", ".webm")
    if prefix.startswith(b"fLaC"):
        return "audio", ".flac"
    if prefix.startswith(b"ID3"):
        return "audio", ".mp3"
    if prefix.startswith(b"OggS"):
        if candidate.kind == "video":
            return "video", ".ogv"
        return "audio", ".opus" if b"OpusHead" in prefix else ".ogg"
    if prefix.startswith((b"#!AMR\n", b"#!AMR-WB\n")):
        return "audio", ".amr"
    if prefix.startswith(b"FORM") and prefix[8:12] in (b"AIFF", b"AIFC"):
        return "audio", ".aiff"
    if len(prefix) >= 2 and prefix[0] == 0xff and prefix[1] & 0xf6 == 0xf0:
        return "audio", ".aac"
    if len(prefix) >= 2 and prefix[0] == 0xff and prefix[1] & 0xe0 == 0xe0:
        return "audio", ".mp3"
    if prefix.startswith(b"FLV"):
        return "video", ".flv"
    if len(prefix) > 188 and prefix[0] == prefix[188] == 0x47:
        return "video", ".ts"
    if prefix.startswith(b"\x00\x00\x01\xba"):
        return "video", ".mpeg"
    if prefix.lstrip(b"\xef\xbb\xbf\t\r\n ").startswith(b"%PDF-"):
        return "document", ".pdf"
    if len(prefix) >= 68 and prefix[60:68] in (b"BOOKMOBI", b"TEXtREAd"):
        url_path = urlsplit(candidate.url).path.lower()
        extension = ".azw3" if url_path.endswith(".azw3") else ".mobi"
        return "document", extension
    if prefix.startswith(b"AT&TFORM") and prefix[12:16] in (b"DJVU", b"DJVM"):
        return "document", ".djvu"
    if prefix.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        return "document", ".zip"
    if prefix.startswith(b"Rar!\x1a\x07"):
        return "document", ".rar"
    if prefix.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "document", ".7z"
    text = _text_prefix(prefix)
    if text is None:
        return "", ""
    text = text.lstrip()
    if text.startswith("WEBVTT"):
        return "subtitle", ".vtt"
    if _SRT.search(text):
        return "subtitle", ".srt"
    if _LRC.search(text):
        return "subtitle", ".lrc"
    if text.startswith("[Script Info]"):
        return "subtitle", ".ass"
    if re.search(r"(?is)<(?:[a-z0-9_-]+:)?tt(?:\s|>)", text) and (
            "ttml" in text[:1024].lower() or mime_type(candidate.mime) == "application/ttml+xml"):
        return "subtitle", ".ttml"
    if re.search(r"(?is)^\s*(?:<\?xml[^>]*>\s*)?<svg(?:\s|>)", text):
        return "image", ".svg"
    if candidate.kind == "document" and text.startswith("{\\rtf"):
        return "document", ".rtf"
    if candidate.kind == "document" and text and not text.startswith(("<", "{", "[")):
        return "document", ".txt"
    return "", ""


def verified_extension(candidate: MediaCandidate, info) -> str:
    """Reject error documents before the worker receives permission to save bytes."""
    prefix = bytes(getattr(info, "prefix", b""))[:4096]
    content_type = mime_type(getattr(info, "content_type", ""))
    if not prefix or _HTML.match(prefix.lstrip(b"\xef\xbb\xbf")):
        raise UnsupportedError("服务器未返回可确认的媒体内容，未保存文件")
    if (content_type in ("text/html", "application/xhtml+xml", "application/json", "text/json")
            or content_type.endswith("+json")):
        raise UnsupportedError("服务器返回了网页或接口数据，不能作为媒体保存")
    if content_type in ("application/vnd.apple.mpegurl", "application/x-mpegurl", "application/dash+xml"):
        raise UnsupportedError("该地址返回流媒体清单，请重新解析清单后选择流媒体资源")
    kind, extension = _signature(candidate, prefix)
    if kind != candidate.kind:
        raise UnsupportedError("服务器响应与选择的媒体类型不一致或格式未确认，未保存文件")
    # ZIP is shared by EPUB and office files. Prefer their explicit declared
    # container extension instead of relabelling the same bytes as a plain ZIP.
    if extension == ".zip":
        try:
            declared = Path(candidate_filename(candidate, content_type=content_type)).suffix
            if declared in (".epub", ".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp"):
                extension = declared
        except UnsupportedError:
            pass
    return extension


def _referer(candidate: MediaCandidate) -> str:
    if not candidate.source_url:
        return ""
    source = urlsplit(candidate.source_url)
    # Page paths and queries can contain secrets; never forward them to a CDN.
    return urlunsplit((source.scheme, source.netloc, "/", "", ""))


class _OverSize(Exception):
    pass


def _response_extension(candidate, info, collection):
    extension = verified_extension(candidate, info)
    if collection is None:
        return extension
    expected = collection["format"]
    if collection["kind"] == "ebooks":
        # application/zip is common for actual EPUBs; only the bounded
        # full-file EPUB structural validator below may authorize publication.
        if expected == "epub" and extension == ".zip":
            return ".epub"
        if extension != "." + expected:
            raise UnsupportedError("实际电子书格式与所选版本不符，未保存文件")
    elif expected:
        aliases = {"alac": "m4a", "aif": "aiff", "oga": "ogg"}
        if aliases.get(expected, expected) != aliases.get(extension.lstrip("."), extension.lstrip(".")):
            raise UnsupportedError("实际音乐格式与所选版本不符，未保存文件")
    return extension


class MediaDirectEngine(Engine):
    name = "captured-media"

    def _run_browser_takeover(self, spec: TaskSpec, em: Emitter, takeover: dict) -> None:
        """Authenticated, multi-chunk HTTP Range download for explicit browser-takeover links."""
        from dataclasses import replace as _replace
        import requests as _requests
        from .base import MediaDownloader, safe_name

        url = str(takeover.get("url") or spec.url or "").strip()
        if not url.startswith(("http://", "https://")):
            raise UnsupportedError("浏览器接管链接无效")
        fname = str(takeover.get("filename") or "").strip()
        if not fname:
            fname = os.path.basename(urlsplit(url).path) or "browser_download.bin"
        safe_fname = safe_name(fname, max_len=140)
        root = Path(os.path.normpath(os.fspath(spec.out_dir)))
        subdir = "media"
        if bool(takeover.get("auto_categorize", False)):
            from ..core.post_process import categorize_takeover_subdir

            subdir = categorize_takeover_subdir(safe_fname)
        target = root / "sites" / subdir / safe_fname
        em.add_total(1)
        if is_dry_run(spec):
            em.file("ok", str(target), "dry-run", dry_run=True)
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        headers = {}
        raw_headers = takeover.get("headers")
        if isinstance(raw_headers, dict):
            for k, v in raw_headers.items():
                if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip():
                    headers[k.strip()] = v.strip()
        tok = str(takeover.get("takeover_token") or "").strip()
        if tok:
            from ..core.takeover_store import load_takeover_secrets

            for k, v in load_takeover_secrets(tok).items():
                headers.setdefault(k, v)
        sess = _requests.Session()
        dl = None
        try:
            sess.trust_env = False
            if spec.proxy:
                sess.proxies = {"http": spec.proxy, "https": spec.proxy}
            want_chunks = min(4, max(1, int(getattr(spec.options, "chunks", 4) or 4)))
            opts = getattr(spec, "options", None)
            dl_spec = _replace(spec, options=_replace(opts, chunks=want_chunks)) if opts is not None else spec
            size_hint = _integer(takeover.get("total_bytes")) or None
            dl = MediaDownloader(dl_spec, em, session=sess)
            dl.add(url, target, headers=headers or None, size=size_hint)
            dl.wait()
        finally:
            close_quietly(dl)
            close_quietly(sess)
        if em.fail:
            raise TransientError("浏览器接管下载未完成，请重试或重新触发网页下载")

    def run(self, spec: TaskSpec, em: Emitter) -> None:
        media_cfg = getattr(getattr(spec, "options", None), "media", None)
        if isinstance(media_cfg, dict) and isinstance(media_cfg.get("browser_takeover"), dict):
            self._run_browser_takeover(spec, em, media_cfg["browser_takeover"])
            return
        candidate = candidate_from_spec(spec)
        from ..core.collection_intent import collection_from_spec

        collection = collection_from_spec(spec)
        em.control.check()
        maximum_mb = _integer(getattr(spec.options, "max_file_mb", 0))
        maximum = min(MAX_CAPTURE_BYTES, maximum_mb * 1024 ** 2) if maximum_mb else MAX_CAPTURE_BYTES
        size_limit_message = "超过所选文件大小上限"
        if collection is not None and collection["kind"] == "ebooks":
            from ..core.ebook_validation import ebook_file_size_limit

            maximum = min(maximum, ebook_file_size_limit(collection["format"]))
            size_limit_message = "超过所选文件大小或电子书格式验证上限"
        em.add_total(1)
        if candidate.size_bytes is not None and candidate.size_bytes > maximum:
            em.file("skip", "", size_limit_message)
            return
        if is_dry_run(spec):
            # No metadata probe, stat, mkdir or network in a dry run.
            try:
                planned = prepare_output(spec, candidate)
            except UnsupportedError:
                if collection is None:
                    planned = Path(spec.out_dir) / "sites" / "media" / "待确认媒体格式"
                else:
                    from ..core.media_admission import _safe_segment

                    planned = Path(spec.out_dir) / collection["kind"] / _safe_segment(
                        collection["provider_id"]) / "待确认媒体格式"
            em.file("ok", str(planned), "dry-run", dry_run=True)
            return
        from ..core import media_transport

        target = None
        try:
            # Existing regular files are never re-probed or overwritten. A later
            # publish race is independently rejected by the transport.
            try:
                planned = prepare_output(spec, candidate)
            except UnsupportedError:
                planned = None
            if planned is not None and planned.exists():
                target = prepare_output(spec, candidate, create=True)
                if not target.is_file():
                    raise UnsupportedError("媒体目标不是普通文件，未覆盖")
                em.file("skip", str(target), "同名文件已存在，未覆盖")
                return
            if collection is not None:
                from ..core.collection_refresh import refresh_collection_candidate

                candidate = refresh_collection_candidate(spec, candidate, cancel=lambda: em.control.stopped)
            request_url = candidate.url.partition("#")[0]
            # Public collection files may be generated before their first
            # response byte. Ordinary capture keeps its contract 3s idle budget
            # (test_v0281_collection_idle_timeout); widening it is a trade-off
            # recommendation in docs/v044-audit-and-plan.md, not a silent change.
            request_options = {"io_timeout": 10.0} if collection is not None else {}
            zlib_policy = None
            if collection is not None and collection["provider_id"] == "zlibrary":
                from ..core import zlib_account

                account = zlib_account.active_account()
                if account is None or not account.logged_in:
                    raise NeedLoginError("Z-Library 未登录；请在电子书页「Z-Library 账号」登录后重试")
                try:
                    zlib_policy = account.file_policy(request_url)
                except ValueError as error:
                    raise UnsupportedError(str(error)) from None
            info = media_transport.probe_media(request_url, referer=_referer(candidate),
                cancel=lambda: em.control.stopped, proxy=spec.proxy, timeout=25,
                zlib_session=zlib_policy, **request_options)
            if zlib_policy is not None and mime_type(info.content_type) in ("text/html", "application/xhtml+xml"):
                raise NeedLoginError("Z-Library 登录已失效或要求人工验证，请重新登录后重试")
            extension = _response_extension(candidate, info, collection)
            if info.total_bytes is not None and info.total_bytes > maximum:
                raise _OverSize()
            target = prepare_output(spec, candidate, create=True, extension=extension)
            if target.exists():
                if not target.is_file():
                    raise UnsupportedError("媒体目标不是普通文件，未覆盖")
                em.file("skip", str(target), "同名文件已存在，未覆盖")
                return
            reserve = _integer(getattr(spec.options, "min_free_mb", 0)) * 1024 ** 2
            last_space_check = float("-inf")
            available_space = None
            space_debt = 0

            def check_space(need=0, *, force=False, charge=False):
                nonlocal last_space_check, available_space, space_debt
                now = time.monotonic()
                if reserve and (force or now - last_space_check >= 1):
                    last_space_check = now
                    space = free_space(target.parent)
                    if space is not None:
                        available_space, space_debt = space[0], 0
                if reserve and available_space is not None and available_space - space_debt - need < reserve:
                    raise DiskFullError("保存媒体会低于保留空间，已停止下载")
                if charge:
                    space_debt += need

            def response_check(info):
                if _response_extension(candidate, info, collection) != extension:
                    raise UnsupportedError("媒体响应格式发生变化，请重新分析后再保存")
                total = getattr(info, "total_bytes", None)
                if total is not None and total > maximum:
                    raise _OverSize()
                check_space(total or 0, force=True)

            budget = active_budget()
            local_budget = None
            if budget is None:
                rate = _integer(getattr(spec.options, "speed_limit_kb", 0)) * 1024
                if rate:
                    local_budget = budget = MediaBudget(rate, em)

            def pace(size):
                em.control.check()
                if budget is not None:
                    budget.throttle(size)
                # Credit is consumed for this grant before the child may write;
                # cached disk space must not be spent again by the next chunk.
                check_space(size, charge=True)

            observed_quality = None

            def before_publish(path):
                nonlocal observed_quality
                from ..core.collection_validation import (MAX_DECODE_METADATA_BYTES, MAX_STDERR_BYTES,
                                                           validate_collection_file)

                try:
                    if collection["kind"] == "music" and (collection["lossless_only"] or (
                            collection["quality"] is not None and collection["quality"].get("lossless") is True)):
                        check_space(MAX_DECODE_METADATA_BYTES + MAX_STDERR_BYTES, force=True)
                    observed_quality = validate_collection_file(path, collection, ffmpeg=spec.ffmpeg,
                        cancel=lambda: em.control.stopped)
                except BaseException as error:
                    # Unconfirmed cleanup owns this exact staging file. It
                    # must reach download_to's finally unchanged; replacing it
                    # with StopRequested would discard ownership and unlink a
                    # file that a decoder may still be reading.
                    if getattr(error, "cleanup_uncertain", False) or not isinstance(error, Exception):
                        raise
                    em.control.check()
                    raise
                else:
                    em.control.check()

            try:
                extra = {"before_publish": before_publish, **request_options} if collection is not None else {}
                result = media_transport.download_to(request_url, target, referer=_referer(candidate),
                    cancel=lambda: em.control.stopped,
                    on_progress=lambda done, total: em.bytes(target.name, done, total),
                    budget_hook=pace, response_check=response_check, max_bytes=maximum, timeout=3600,
                    proxy=spec.proxy, zlib_session=zlib_policy, **extra)
            finally:
                if local_budget is not None:
                    local_budget.close()
            em.control.check()
            em.bytes(target.name, result.bytes_written, result.total_bytes)
            message = ""
            if observed_quality is not None and observed_quality.verified:
                from ..core.audio_quality import quality_text

                message = quality_text(observed_quality) + "；文件参数已核验，母带来源未知"
            em.file("ok", str(target), message)
        except _OverSize:
            em.file("skip", str(target or ""), size_limit_message)
        except media_transport.MediaCancelled:
            em.control.check()
            raise TransientError("媒体下载已取消，未发布新文件") from None
        except media_transport.MediaCleanupError as error:
            failure = UnsupportedError("本次媒体保存未能安全结束，已停止自动重试；请退出程序后重试")
            # Keep the existing non-retryable UI classification without
            # dropping retained process/handle/staging ownership to callers.
            failure.cleanup_uncertain = True
            failure.ownership = error.ownership
            failure.cleanup_error = error
            raise failure from error
        except media_transport.MediaLocalError as error:
            raise LocalError("媒体文件写入失败，请检查保存路径和磁盘空间", local=error.local) from None
        except FileExistsError:
            em.file("skip", str(target or ""), "同名文件已存在，未覆盖")
        except EngineError:
            raise
        except OSError as error:
            raise LocalError("媒体文件写入失败，请检查保存路径和磁盘空间",
                             local=local_kind(error) or "root") from None
        except media_transport.MediaTransportError as error:
            # Raw URL and signed query are deliberately not interpolated in logs.
            from ..core.zlib_account import ZlibAccountError

            if isinstance(error, ZlibAccountError):
                raise NeedLoginError(str(error)) from None
            message = str(error)
            if "超过大小上限" in message:
                em.file("skip", str(target or ""), size_limit_message)
                return
            if "HTTP 401" in message or "HTTP 403" in message:
                if collection is not None and collection["provider_id"] == "zlibrary":
                    raise NeedLoginError("Z-Library 拒绝访问，登录已失效；请重新登录后重试") from None
                raise UnsupportedError("该资源拒绝匿名访问，当前不能保存；请重新确认页面权限") from None
            if "HTTP 404" in message or "HTTP 410" in message:
                raise PermanentError("媒体资源已失效或不存在，请重新分析页面") from None
            if "429" in message:
                raise RateLimitedError("媒体网站暂时限制了请求，请稍后再试") from None
            raise TransientError("媒体请求失败或被拒绝，未完成文件；请重新嗅探后重试") from None


__all__ = ["MediaDirectEngine", "MAX_CAPTURE_BYTES", "prepare_output", "verified_extension"]
