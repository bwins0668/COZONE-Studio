"""Bounded, anonymous VOD streams; FFmpeg sees only owned local media bytes.

Supported: plain or AES-128 HLS VOD (TS, ADTS or one fMP4 init), and one static
DASH Period using SegmentList, finite SegmentTemplate or a complete BaseURL file.
AES-128 clear keys are fetched by the owned transport (exactly 16 bytes) and
decryption happens inside FFmpeg through a generated local playlist that
references only owned local files; SAMPLE-AES and non-identity KEYFORMAT (DRM)
are refused. The deliberately unsupported playlist features fail before segment
downloads. No remote playlist, URL, key or license is handed to FFmpeg.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from urllib.parse import urljoin, urlsplit, urlunsplit
import xml.etree.ElementTree as ET

from ..core.errors import (DiskFullError, EngineError, LocalError, RateLimitedError,
                           TransientError, UnsupportedError, local_kind)
from ..core.task_state import free_space
from .base import Engine, RateLimiter, is_dry_run, report_planned, size_cap

MAX_MANIFEST_BYTES = 4 * 1024 * 1024
MAX_SEGMENTS = 4096
MAX_NODES = 12000
MAX_DURATION = 86400.0
MAX_TOTAL_BYTES = 8 * 1024**3
MAX_SEGMENT_BYTES = 512 * 1024**2
MAX_INIT_BYTES = 16 * 1024**2
MAX_MANIFESTS = 8
MAX_KEYS = 64
_XML_BAD = re.compile(br"<!\s*(?:DOCTYPE|ENTITY)\b", re.I)
_DURATION = re.compile(r"P(?:(\d+(?:\.\d+)?)D)?(?:T(?:(\d+(?:\.\d+)?)H)?"
                       r"(?:(\d+(?:\.\d+)?)M)?(?:(\d+(?:\.\d+)?)S)?)?")
_TOKEN = re.compile(r"\$(RepresentationID|Bandwidth|Number|Time)(%0([1-9]\d?)d)?\$")


def _unsupported(message):
    raise UnsupportedError(message)


def _url(value, base=""):
    if not isinstance(value, str) or len(value) > 16384 or any(ord(c) < 32 for c in value):
        _unsupported("流媒体地址无效")
    value = urljoin(base, value.strip())
    try:
        parts = urlsplit(value)
        valid = parts.scheme in ("http", "https") and parts.hostname and not parts.username and not parts.password
        _ = parts.port
    except ValueError:
        valid = False
    if not valid or "\\" in value:
        _unsupported("流媒体仅接受不含登录信息的 HTTP(S) 地址")
    return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))


def _text(body):
    raw = body.encode("utf-8") if isinstance(body, str) else bytes(body)
    if len(raw) > MAX_MANIFEST_BYTES or b"\x00" in raw:
        _unsupported("流媒体清单超过大小限制或不是文本")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeError as error:
        raise UnsupportedError("流媒体清单不是 UTF-8 文本") from error


def _integer(value, *, low=0, high=2**53, label="清单数值"):
    if not isinstance(value, (str, int)) or not re.fullmatch(r"[0-9]{1,16}", str(value)):
        _unsupported(label + "无效")
    number = int(value)
    if not low <= number <= high:
        _unsupported(label + "超出范围")
    return number


def _option_int(value, default=0) -> int:
    """v0.44: a task option as a non-negative int (like media_direct._integer): junk / bool -> default, never
    raises.  (``_integer`` above is the strict manifest validator; a damaged spec option must not crash the run.)"""
    if isinstance(value, bool):
        return default
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return default


def _option_float(value, default=0.0) -> float:
    """v0.44: a task option as a finite float: junk / bool / NaN / infinity -> default, never raises."""
    if isinstance(value, bool):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return number if math.isfinite(number) else default


def _duration(value):
    value = str(value or "")
    match = _DURATION.fullmatch(value) if len(value) <= 128 else None
    if not match or not any(part is not None for part in match.groups()):
        _unsupported("静态 DASH 缺少可计算的时长")
    duration = sum(Decimal(part or "0") * scale
                   for part, scale in zip(match.groups(), (86400, 3600, 60, 1), strict=True))
    if not duration.is_finite() or not 0 < duration <= MAX_DURATION:
        _unsupported("静态 DASH 时长超出范围")
    return duration


def _attrs(text):
    # RFC 8216 attribute lists: a comma inside a quoted value is not a separator.
    parts, start, quoted = [], 0, False
    for offset, char in enumerate(text):
        if char == '"':
            quoted = not quoted
        elif char == "," and not quoted:
            parts.append(text[start:offset])
            start = offset + 1
    parts.append(text[start:])
    if quoted or len(parts) > 64:
        _unsupported("HLS 属性列表无效")
    result = {}
    for part in parts:
        key, separator, value = part.strip().partition("=")
        if not separator or not re.fullmatch(r"[A-Z0-9-]{1,64}", key) or key in result:
            _unsupported("HLS 属性列表无效")
        if value.startswith('"'):
            if not value.endswith('"') or len(value) < 2:
                _unsupported("HLS 属性值无效")
            value = value[1:-1]
        elif '"' in value:
            _unsupported("HLS 属性值无效")
        result[key] = value
    return result


@dataclass(frozen=True)
class KeySpec:
    """One AES-128 clear key: fetch address plus explicit IV (empty = sequence-derived)."""
    uri: str
    iv: bytes = b""


@dataclass(frozen=True)
class TrackPlan:
    kind: str
    segments: tuple[str, ...]
    init_url: str = ""
    keys: tuple = ()        # per-segment KeySpec|None; empty = unencrypted track
    sequence: int = 0       # first EXT-X-MEDIA-SEQUENCE number (IV derivation)
    durations: tuple = ()   # per-segment EXTINF seconds (encrypted local playlist)
    target: int = 0         # EXT-X-TARGETDURATION (encrypted local playlist)
    init_key: KeySpec | None = None  # KeySpec active when EXT-X-MAP appeared (None = unencrypted init)


@dataclass(frozen=True)
class StreamPlan:
    protocol: str
    tracks: tuple[TrackPlan, ...]
    duration: float = 0.0


def parse_hls_media(body, manifest_url):
    """Build a strict finite media-playlist plan without any network or files."""
    lines = [line.strip() for line in _text(body).splitlines() if line.strip()]
    if not lines or lines[0] != "#EXTM3U":
        _unsupported("不是 HLS 清单")
    segments, init_url, pending, ended, duration, target = [], "", None, False, 0.0, None
    keys, durations, current_key, init_key, sequence = [], [], None, None, 0
    longest_rounded = 0
    for line in lines[1:]:
        if len(line) > 16384:
            _unsupported("HLS 清单行超过限制")
        if line.startswith(("#EXT-X-STREAM-INF", "#EXT-X-MEDIA:")):
            _unsupported("需要先选择 HLS 变体，不能将主清单当作分片")
        if line.startswith(("#EXT-X-BYTERANGE", "#EXT-X-DISCONTINUITY", "#EXT-X-I-FRAMES-ONLY",
                            "#EXT-X-GAP", "#EXT-X-PART", "#EXT-X-SKIP", "#EXT-X-PRELOAD-HINT",
                            "#EXT-X-DEFINE", "#EXT-X-RENDITION-REPORT")):
            _unsupported("当前不支持这个 HLS 分片或低延迟特性")
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            if segments:
                _unsupported("HLS MEDIA-SEQUENCE 必须在分片之前")
            sequence = _integer(line.partition(":")[2], label="HLS 分片序号")
        elif line.startswith("#EXT-X-KEY:"):
            attrs = _attrs(line.partition(":")[2])
            method = attrs.get("METHOD", "")
            if method == "NONE":
                if attrs.get("URI"):
                    _unsupported("HLS 密钥声明无效")
                current_key = None
            elif method == "AES-128":
                if attrs.get("KEYFORMAT", "identity") != "identity":
                    _unsupported("这是受 DRM 保护的 HLS，不会请求许可证")
                if not attrs.get("URI"):
                    _unsupported("HLS AES-128 密钥缺少地址")
                iv = b""
                if "IV" in attrs:
                    if not re.fullmatch(r"0[xX][0-9a-fA-F]{32}", attrs["IV"]):
                        _unsupported("HLS 密钥 IV 无效")
                    iv = bytes.fromhex(attrs["IV"][2:])
                key_uri = _url(attrs["URI"], manifest_url)
                current_key = KeySpec(uri=key_uri, iv=iv)
            else:
                _unsupported("当前仅保存未加密或 AES-128 的 HLS；不会请求许可证")
        elif line.startswith("#EXT-X-MAP:"):
            attrs = _attrs(line.partition(":")[2])
            if "BYTERANGE" in attrs or not attrs.get("URI"):
                _unsupported("当前不支持带范围的 HLS 初始化片段")
            value = _url(attrs["URI"], manifest_url)
            if (init_url and (init_url != value or init_key != current_key)) or (segments and not init_url):
                _unsupported("当前不支持变化的 HLS 初始化片段")
            if not init_url:
                init_key = current_key
            init_url = value
        elif line.startswith("#EXT-X-TARGETDURATION:"):
            if target is not None:
                _unsupported("HLS TARGETDURATION 重复")
            target = _integer(line.partition(":")[2], high=86400, label="HLS 分片时长")
        elif line.startswith("#EXTINF:"):
            if pending is not None:
                _unsupported("HLS 分片缺少地址")
            try:
                pending = float(line.partition(":")[2].partition(",")[0])
            except ValueError as error:
                raise UnsupportedError("HLS 分片时长无效") from error
            if not math.isfinite(pending) or not 0 < pending <= MAX_DURATION:
                _unsupported("HLS 分片时长超出范围")
        elif line == "#EXT-X-ENDLIST":
            if pending is not None:
                _unsupported("HLS 分片缺少地址")
            ended = True
        elif not line.startswith("#"):
            if pending is None:
                _unsupported("HLS 分片顺序无效")
            segments.append(_url(line, manifest_url))
            keys.append(current_key)
            durations.append(pending)
            duration += pending
            longest_rounded = max(longest_rounded, math.floor(pending + 0.5))
            pending = None
            if len(segments) > MAX_SEGMENTS or duration > MAX_DURATION:
                _unsupported("HLS 分片数量或时长超过限制")
    if not ended:
        _unsupported("当前仅保存已结束的 HLS 点播流，不能保存直播")
    if not segments or pending is not None or target is None:
        _unsupported("HLS 点播清单不完整")
    if longest_rounded > target:
        _unsupported("HLS 分片时长超过 TARGETDURATION")
    encrypted = init_key is not None or any(key is not None for key in keys)
    track = TrackPlan("muxed", tuple(segments), init_url,
                      tuple(keys) if encrypted else (), sequence if encrypted else 0,
                      tuple(durations) if encrypted else (), target if encrypted else 0,
                      init_key if encrypted else None)
    return StreamPlan("hls", (track,), duration)


def _choose(entries, max_height):
    if not entries:
        _unsupported("清单中没有可保存的媒体轨")
    cap = max(0, int(max_height or 0))
    fitting = [entry for entry in entries if not cap or not entry[0] or entry[0] <= cap]
    if fitting:
        return max(fitting, key=lambda entry: (entry[0], entry[1]))
    return min(entries, key=lambda entry: (entry[0], -entry[1]))


def _hls_master(body, url, max_height):
    lines = [line.strip() for line in _text(body).splitlines() if line.strip()]
    variants, audios, pending = [], [], None
    for line in lines:
        if line.startswith("#EXTINF") or line.startswith("#EXT-X-KEY"):
            _unsupported("HLS 主清单混入了媒体分片")
        if line.startswith("#EXT-X-SESSION-KEY") or line.startswith("#EXT-X-DEFINE"):
            _unsupported("当前不支持加密或变量 HLS 主清单")
        if line.startswith("#EXT-X-MEDIA:"):
            attrs = _attrs(line.partition(":")[2])
            if attrs.get("TYPE") == "AUDIO":
                audios.append(attrs)
        elif line.startswith("#EXT-X-STREAM-INF:"):
            if pending is not None:
                _unsupported("HLS 变体缺少地址")
            pending = _attrs(line.partition(":")[2])
        elif line and not line.startswith("#"):
            if pending is None:
                _unsupported("HLS 主清单含未知地址")
            resolution = pending.get("RESOLUTION", "")
            if resolution and not re.fullmatch(r"[1-9]\d{0,4}x[1-9]\d{0,4}", resolution):
                _unsupported("HLS 变体分辨率无效")
            height = int(resolution.partition("x")[2]) if resolution else 0
            bandwidth = _integer(pending.get("AVERAGE-BANDWIDTH", pending.get("BANDWIDTH", "0")))
            variants.append((height, bandwidth, _url(line, url), pending.get("AUDIO", "")))
            pending = None
        if len(variants) + len(audios) > 512:
            _unsupported("HLS 变体数量超过限制")
    if pending is not None:
        _unsupported("HLS 变体缺少地址")
    _, _, selected, group = _choose(variants, max_height)
    audio_url = ""
    if group:
        group_items = [item for item in audios if item.get("GROUP-ID") == group]
        if not group_items:
            _unsupported("HLS 外置音轨组缺失")
        audio = next((item for item in group_items if item.get("DEFAULT") == "YES"), group_items[0])
        if audio.get("URI"):
            audio_url = _url(audio["URI"], url)
    return selected, audio_url


def _tag(element):
    return element.tag.rsplit("}", 1)[-1] if isinstance(element.tag, str) else ""


def _children(element, name):
    return [child for child in element if _tag(child) == name]


def _base_url(element, inherited):
    bases = _children(element, "BaseURL")
    if len(bases) > 1:
        _unsupported("当前不支持多地址 DASH BaseURL")
    return _url((bases[0].text or "").strip(), inherited) if bases else inherited


def _inherited(elements, tag):
    attrs, children, found = {}, {}, False
    for element in elements:
        matches = _children(element, tag)
        if len(matches) > 1:
            _unsupported("DASH 分片描述重复")
        if matches:
            found = True
            attrs.update(matches[0].attrib)
            for child in matches[0]:
                name = _tag(child)
                if name not in ("Initialization", "SegmentTimeline", "SegmentURL"):
                    continue
                if name == "SegmentURL":
                    children.setdefault(name, [])
                else:
                    children[name] = [child]
            local_urls = _children(matches[0], "SegmentURL")
            if local_urls:
                children["SegmentURL"] = local_urls
    return (attrs, children) if found else None


def _template(value, representation, bandwidth, number, timestamp):
    if not isinstance(value, str) or len(value) > 16384:
        _unsupported("DASH 地址模板无效")
    protected = value.replace("$$", "\x00")
    def substitute(match):
        key, formatting, width = match.groups()
        chosen = {"RepresentationID": representation, "Bandwidth": bandwidth, "Number": number, "Time": timestamp}[key]
        if (chosen is None or chosen == "" or (key == "Bandwidth" and not chosen)
                or (formatting and key == "RepresentationID")):
            _unsupported("DASH 模板缺少可用的编号或标识")
        if width and int(width) > 12:
            _unsupported("DASH 编号宽度超过限制")
        return str(chosen).zfill(int(width)) if width else str(chosen)
    result = _TOKEN.sub(substitute, protected)
    if "$" in result:
        _unsupported("DASH 使用未支持的地址模板")
    return result.replace("\x00", "$")


def _dash_track(elements, base, kind, duration):
    representation = elements[-1]
    if any(_children(element, "SegmentBase") for element in elements):
        _unsupported("当前不支持 DASH SegmentBase 或索引范围")
    lists, template = _inherited(elements, "SegmentList"), _inherited(elements, "SegmentTemplate")
    if lists and template:
        _unsupported("DASH 同时包含多种分片描述")
    if lists:
        attrs, children = lists
        if any("range" in key.lower() for key in attrs):
            _unsupported("当前不支持 DASH 字节范围")
        init = children.get("Initialization", [])
        init_url = ""
        if init:
            if "range" in init[0].attrib or not init[0].get("sourceURL"):
                _unsupported("当前不支持 DASH 初始化范围")
            init_url = _url(init[0].get("sourceURL"), base)
        urls = children.get("SegmentURL", [])
        if not urls or len(urls) > MAX_SEGMENTS:
            _unsupported("DASH 分片数量无效")
        segments = []
        for segment in urls:
            if any("range" in key.lower() or key == "index" for key in segment.attrib):
                _unsupported("当前不支持 DASH 字节范围或索引")
            if not segment.get("media"):
                _unsupported("DASH 分片缺少地址")
            segments.append(_url(segment.get("media"), base))
        return TrackPlan(kind, tuple(segments), init_url)
    if template:
        attrs, children = template
        if any(key in attrs for key in ("index", "endNumber", "availabilityTimeOffset", "availabilityTimeComplete")):
            _unsupported("当前不支持这个 DASH 模板索引或可用性特性")
        timescale = _integer(attrs.get("timescale", "1"), low=1, high=10**9)
        start = _integer(attrs.get("startNumber", "1"), high=2**53)
        presentation_offset = _integer(attrs.get("presentationTimeOffset", "0"), high=2**53)
        media = attrs.get("media")
        if not media:
            _unsupported("DASH 模板缺少媒体地址")
        representation_id = representation.get("id", "")
        bandwidth = _integer(representation.get("bandwidth", "0"))
        if len(representation_id) > 256 or any(c in representation_id for c in ("/", "\\", "?", "#", "$")):
            _unsupported("DASH Representation 标识无效")
        timeline = children.get("SegmentTimeline", [])
        stamps = []
        if timeline:
            current = 0
            for item in timeline[0]:
                if _tag(item) != "S":
                    _unsupported("DASH 时间线包含未知节点")
                segment_duration = _integer(item.get("d", ""), low=1, high=int(MAX_DURATION) * timescale)
                repeat = _integer(item.get("r", "0"), high=MAX_SEGMENTS - 1)
                timestamp = _integer(item.get("t", str(current)))
                if stamps and timestamp != current:
                    _unsupported("当前不支持重叠、倒退或不连续的 DASH 时间线")
                if len(stamps) + repeat + 1 > MAX_SEGMENTS:
                    _unsupported("DASH 时间线分片数超过限制")
                stamps.extend(timestamp + index * segment_duration for index in range(repeat + 1))
                current = timestamp + (repeat + 1) * segment_duration
                if current > 2**53:
                    _unsupported("DASH 时间线超出范围")
            period_end = Decimal(presentation_offset) + duration * timescale
            if (not stamps or stamps[0] != presentation_offset
                    or not Decimal(stamps[-1]) < period_end <= Decimal(current)):
                _unsupported("DASH 时间线不对应声明的 Period 范围")
        else:
            if presentation_offset:
                _unsupported("无时间线的 DASH 模板暂不支持非零时间偏移")
            segment_duration = _integer(attrs.get("duration", ""), low=1, high=int(MAX_DURATION) * timescale)
            count = math.ceil(duration * timescale / segment_duration)
            if not 0 < count <= MAX_SEGMENTS:
                _unsupported("DASH 模板分片数超过限制")
            if "$Time" in media:
                _unsupported("DASH Time 模板需要明确的 SegmentTimeline")
            stamps = [None] * count
        if not stamps:
            _unsupported("DASH 时间线为空")
        segments = tuple(_url(_template(media, representation_id, bandwidth, start + index, stamp), base)
                         for index, stamp in enumerate(stamps))
        init_url = ""
        if attrs.get("initialization"):
            init_url = _url(_template(attrs["initialization"], representation_id, bandwidth, start, stamps[0]), base)
        return TrackPlan(kind, segments, init_url)
    if base.endswith("/"):
        _unsupported("DASH Representation 缺少媒体文件或分片")
    return TrackPlan(kind, (base,))


def parse_dash(body, manifest_url, *, max_height=0):
    """Parse the supported static MPD subset; never retrieve XLink, keys or URLs."""
    text = _text(body)
    if _XML_BAD.search(text.encode("utf-8")):
        _unsupported("DASH 不允许 DTD 或外部实体")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as error:
        raise UnsupportedError("DASH XML 无效") from error
    if _tag(root) != "MPD" or root.get("type", "static") != "static":
        _unsupported("当前仅保存静态 DASH 点播流")
    stack, count = [(root, 0)], 0
    while stack:
        element, depth = stack.pop()
        count += 1
        if count > MAX_NODES or depth > 32:
            _unsupported("DASH XML 超出节点或深度限制")
        if _tag(element) == "ContentProtection":
            _unsupported("DASH 含保护信息，不能保存受保护媒体")
        if any("xlink" in key.lower() for key in element.attrib):
            _unsupported("当前不解析 DASH 外部 XLink")
        stack.extend((child, depth + 1) for child in element)
    periods = _children(root, "Period")
    if len(periods) != 1:
        _unsupported("当前只支持单 Period 的静态 DASH")
    period = periods[0]
    duration = _duration(period.get("duration", root.get("mediaPresentationDuration")))
    if period.get("start") and period.get("start") not in ("PT0S", "PT0.0S", "P0D"):
        _unsupported("当前不支持非零起点的 DASH Period")
    root_base = _base_url(root, _url(manifest_url))
    period_base = _base_url(period, root_base)
    choices = {"video": [], "audio": []}
    for adaptation in _children(period, "AdaptationSet"):
        adaptation_base = _base_url(adaptation, period_base)
        for representation in _children(adaptation, "Representation"):
            mime = representation.get("mimeType", adaptation.get("mimeType", ""))
            kind = representation.get("contentType", adaptation.get("contentType", mime.partition("/")[0]))
            if kind not in choices:
                continue
            height = _integer(representation.get("height", adaptation.get("height", "0")), high=32768)
            bandwidth = _integer(representation.get("bandwidth", "0"))
            base = _base_url(representation, adaptation_base)
            elements = (root, period, adaptation, representation)
            choices[kind].append((height, bandwidth, elements, base))
            if sum(map(len, choices.values())) > 512:
                _unsupported("DASH Representation 数量超过限制")
    tracks = []
    for kind in ("video", "audio"):
        if choices[kind]:
            _, _, elements, base = _choose(choices[kind], max_height if kind == "video" else 0)
            if not _inherited(elements, "SegmentList") and not _inherited(elements, "SegmentTemplate"):
                if base == manifest_url or base == root_base == period_base:
                    _unsupported("DASH Representation 缺少媒体地址")
            tracks.append(_dash_track(elements, base, kind, duration))
    if not tracks:
        _unsupported("DASH 没有可保存的音视频轨")
    return StreamPlan("dash", tuple(tracks), float(duration))


def build_stream_plan(candidate, *, referer="", cancel=None, max_height=0, fetch=None, proxy=None, deadline=None):
    if getattr(candidate, "drm", False) or getattr(candidate, "live", False):
        _unsupported("当前仅保存公开、未保护的点播媒体")
    if getattr(candidate, "kind", "") not in ("hls", "dash"):
        _unsupported("这不是受支持的流媒体候选")
    if fetch is None:
        from ..core.media_transport import fetch_metadata
        fetch = fetch_metadata
    visited = set()
    def resolve(url, depth=0):
        _check_cancel(cancel)
        normalized = _url(url)
        if normalized in visited or len(visited) >= MAX_MANIFESTS or depth > 3:
            _unsupported("流媒体清单发生循环或层级过深")
        visited.add(normalized)
        remaining = (deadline - time.monotonic()) if deadline is not None else 25
        if remaining <= 0:
            raise TransientError("流媒体保存超过时间预算")
        response = fetch(normalized, referer=referer, cancel=cancel, max_bytes=MAX_MANIFEST_BYTES,
                         timeout=min(25, remaining), proxy=proxy)
        final_url, body = _url(response.url), response.body
        if candidate.kind == "dash":
            return parse_dash(body, final_url, max_height=max_height)
        text = _text(body)
        if "#EXT-X-STREAM-INF:" not in text:
            return parse_hls_media(text, final_url)
        selected, audio = _hls_master(text, final_url, max_height)
        plan = resolve(selected, depth + 1)
        if audio:
            audio_plan = resolve(audio, depth + 1)
            if len(plan.tracks) != 1 or len(audio_plan.tracks) != 1:
                _unsupported("HLS 音轨清单不明确")
            plan = replace(plan, tracks=(replace(plan.tracks[0], kind="video"),
                                         replace(audio_plan.tracks[0], kind="audio")))
        return plan
    return resolve(candidate.url)


def _check_cancel(cancel):
    if cancel is None:
        return
    stopped = cancel() if callable(cancel) else cancel.is_set()
    if stopped:
        from ..core.media_transport import MediaCancelled
        raise MediaCancelled("流媒体保存已取消")


def _verify_mp4(path, *, fragment=False, cancel=None):
    """Inspect actual ISO boxes, skipping mdat bytes rather than scanning payload text."""
    containers = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"mvex", b"moof", b"traf", b"wave"}
    visual = {b"avc1", b"avc3", b"hvc1", b"hev1", b"av01", b"vp09", b"mp4v"}
    audio = {b"mp4a", b"ac-3", b"ec-3", b"Opus", b"fLaC", b"alac"}
    state = {"boxes": 0, "moov": False, "moof": False, "duration": None}
    size = path.stat().st_size
    with path.open("rb") as source:
        def boxes(start, end, depth=0, expected=None):
            if depth > 20:
                _unsupported("MP4 结构层级超过限制")
            offset, found = start, 0
            while offset < end:
                source.seek(offset)
                header = source.read(8)
                if len(header) != 8:
                    _unsupported("MP4 结构不完整")
                length, kind, header_size = int.from_bytes(header[:4], "big"), header[4:], 8
                if length == 1:
                    raw_length = source.read(8)
                    if len(raw_length) != 8:
                        _unsupported("MP4 长度字段不完整")
                    length, header_size = int.from_bytes(raw_length, "big"), 16
                elif length == 0:
                    length = end - offset
                if length < header_size or length > end - offset:
                    _unsupported("MP4 结构长度无效")
                state["boxes"] += 1
                if state["boxes"] % 256 == 0:
                    _check_cancel(cancel)
                found += 1
                if state["boxes"] > 100000:
                    _unsupported("MP4 结构数量超过限制")
                if kind in (b"pssh", b"sinf", b"tenc", b"encv", b"enca", b"senc", b"saiz", b"saio", b"cmov"):
                    _unsupported("MP4 初始化或轨道含保护信息")
                if kind == b"sgpd":
                    source.seek(offset + header_size + 4)
                    if source.read(4) == b"seig":
                        _unsupported("MP4 包含加密 sample group")
                if kind == b"moov":
                    state["moov"] = True
                if kind == b"moof":
                    state["moof"] = True
                if kind == b"mvhd":
                    source.seek(offset + header_size)
                    version = source.read(1)
                    body_size = 32 if version == b"\x01" else 20
                    if version not in (b"\x00", b"\x01") or length < header_size + body_size:
                        _unsupported("MP4 时长字段无效")
                    source.seek(offset + header_size + (20 if version == b"\x01" else 12))
                    scale = int.from_bytes(source.read(4), "big")
                    ticks = int.from_bytes(source.read(8 if version == b"\x01" else 4), "big")
                    if not 0 < scale <= 10**9:
                        _unsupported("MP4 时间单位无效")
                    state["duration"] = ticks / scale
                if expected is not None:
                    if kind in visual:
                        child_start = offset + header_size + 78
                    elif kind in audio:
                        source.seek(offset + header_size + 8)
                        if source.read(2) != b"\x00\x00":
                            _unsupported("当前不支持这个 QuickTime 音频 sample entry")
                        child_start = offset + header_size + 28
                    else:
                        _unsupported("MP4 包含未支持的 sample entry")
                    if child_start > offset + length:
                        _unsupported("MP4 sample entry 不完整")
                    boxes(child_start, offset + length, depth + 1)
                elif kind in containers:
                    boxes(offset + header_size, offset + length, depth + 1)
                elif kind == b"stsd":
                    if length < header_size + 8:
                        _unsupported("MP4 SampleDescription 不完整")
                    source.seek(offset + header_size + 4)
                    entry_count = int.from_bytes(source.read(4), "big")
                    if not 0 < entry_count <= 1024:
                        _unsupported("MP4 SampleDescription 数量无效")
                    boxes(offset + header_size + 8, offset + length, depth + 1, entry_count)
                offset += length
            if expected is not None and expected != found:
                _unsupported("MP4 SampleDescription 数量不一致")
        boxes(0, size)
    if not (state["moof"] if fragment else state["moov"]):
        _unsupported("MP4 缺少完整的初始化或分片结构")
    return state["duration"]


def _verify_ts(path, *, cancel=None):
    size = path.stat().st_size
    if not size or size % 188:
        _unsupported("TS 分片长度或包对齐无效")
    payload_found, pes_found, continuity, packets = False, False, {}, 0
    with path.open("rb") as source:
        while packet := source.read(188):
            packets += 1
            if packets % 4096 == 0:
                _check_cancel(cancel)
            if len(packet) != 188 or packet[0] != 0x47 or packet[1] & 0x80 or packet[3] & 0xC0:
                _unsupported("TS 分片包含损坏或加密的包")
            pid = ((packet[1] & 0x1F) << 8) | packet[2]
            adaptation = (packet[3] >> 4) & 3
            if adaptation == 0:
                _unsupported("TS 分片包含保留的控制值")
            payload_start, discontinuity = 4, False
            if adaptation in (2, 3):
                length = packet[4]
                if length > (183 if adaptation == 2 else 182):
                    _unsupported("TS adaptation 长度无效")
                discontinuity = bool(length and packet[5] & 0x80)
                payload_start = 5 + length
            if adaptation in (1, 3) and pid != 0x1FFF:
                payload_found = True
                counter = packet[3] & 15
                previous = continuity.get(pid)
                if previous is not None and not discontinuity:
                    old_counter, old_packet = previous
                    if counter != (old_counter + 1) % 16 and not (counter == old_counter and packet == old_packet):
                        _unsupported("TS 分片包含不连续的包")
                continuity[pid] = (counter, packet)
                if packet[1] & 0x40 and packet[payload_start:payload_start + 3] == b"\x00\x00\x01":
                    stream_id = packet[payload_start + 3] if payload_start + 3 < 188 else 0
                    pes_found |= stream_id == 0xBD or 0xC0 <= stream_id <= 0xEF
    if not payload_found or not pes_found:
        _unsupported("TS 分片缺少可确认的音视频负载")


def _input_format(path, init=False, *, fragment=False, cancel=None):
    with path.open("rb") as stream:
        head = stream.read(4096)
    if init or fragment:
        _verify_mp4(path, fragment=fragment, cancel=cancel)
        return "mov"
    if len(head) >= 377 and head[0] == head[188] == head[376] == 0x47:
        _verify_ts(path, cancel=cancel)
        return "mpegts"
    if len(head) >= 8 and head[4:8] in (b"ftyp", b"moov", b"styp"):
        _verify_mp4(path, cancel=cancel)
        return "mov"
    if len(head) > 2 and head[0] == 0xFF and head[1] & 0xF6 == 0xF0:
        return "aac"
    _unsupported("分片不是可确认的 TS、MP4 或 ADTS 音视频")


def _mux(ffmpeg, inputs, tracks, output, cancel, *, timeout=300):
    if not ffmpeg or not Path(ffmpeg).is_file():
        _unsupported("缺少 FFmpeg，无法合并流媒体")
    command = [str(ffmpeg), "-hide_banner", "-nostdin", "-loglevel", "error", "-n"]
    if not any(media_format == "hls" for _, media_format in inputs):
        # Owned, pre-validated byte assemblies stay fatal on any warning. Encrypted HLS
        # instead goes through the hls demuxer, which flags continuity-counter resets at
        # mid-stream key changes as corrupt packets: -xerror would kill legitimate key
        # rotation. Dropped segments there are caught by the final duration check.
        command.append("-xerror")
    for path, media_format in inputs:
        if media_format == "hls":
            # Local AES-128 playlist: only owned local key/segment files, decrypted in-process.
            command += ["-protocol_whitelist", "file,pipe,crypto", "-allowed_extensions", "ALL",
                        "-err_detect", "explode", "-f", "hls"]
        else:
            command += ["-protocol_whitelist", "file,pipe", "-err_detect", "explode", "-f", media_format]
        if media_format == "mov":
            command += ["-enable_drefs", "0", "-use_absolute_path", "0"]
        command += ["-i", str(path)]
    for index, track in enumerate(tracks):
        if track.kind == "video":
            command += ["-map", f"{index}:v:0"]
        elif track.kind == "audio":
            command += ["-map", f"{index}:a:0"]
        else:
            command += ["-map", f"{index}:v:0?", "-map", f"{index}:a:0?"]
    command += ["-c", "copy", "-movflags", "+faststart", "-f", "mp4", str(output)]
    stderr_path = output.with_suffix(".stderr")
    deadline = time.monotonic() + timeout
    process = None
    with stderr_path.open("xb") as stderr:
        try:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stderr,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            while process.poll() is None:
                _check_cancel(cancel)
                if time.monotonic() >= deadline or stderr_path.stat().st_size > 1024**2:
                    raise TransientError("本地流媒体合并超时或错误输出超过限制")
                time.sleep(0.05)
            process.wait()
            if (process.returncode != 0 or stderr_path.stat().st_size
                    or not output.is_file() or output.stat().st_size == 0):
                raise TransientError("本地流媒体合并失败，未生成完成文件")
        finally:
            if process is not None:
                if process.poll() is None:
                    process.kill()
                process.wait()
                handle = getattr(process, "_handle", None)
                if handle is not None and hasattr(handle, "Close"):
                    handle.Close()


@dataclass(frozen=True)
class StreamDownloadResult:
    path: Path
    bytes_written: int
    segment_bytes: int
    segments: int
    protocol: str


def _local_hls_playlist(directory, index, track, key_files):
    """Generate a local AES-128 playlist of owned files; FFmpeg decrypts via the crypto protocol.

    Every line comes from validated plan data and generated file names -- no remote bytes
    enter this playlist and no remote URL is handed to FFmpeg. IVs are always written
    explicitly (explicit IV from the manifest, else the segment's media sequence number).
    """
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{track.target or 1}",
             f"#EXT-X-MEDIA-SEQUENCE:{track.sequence}"]
    start = 1 if track.init_url else 0
    previous, first = None, True
    if track.init_url:
        if track.init_key is None:
            # Unencrypted init section: emit EXT-X-MAP before any EXT-X-KEY tag.
            lines.append(f'#EXT-X-MAP:URI="seg{index}-0.bin"')
        else:
            init_iv = track.init_key.iv or track.sequence.to_bytes(16, "big")
            lines.append(f'#EXT-X-KEY:METHOD=AES-128,URI="{key_files[track.init_key]}",IV=0x{init_iv.hex()}')
            lines.append(f'#EXT-X-MAP:URI="seg{index}-0.bin"')
            previous, first = track.init_key, False
    for position, key in enumerate(track.keys):
        if first or key != previous or (key is not None and not key.iv):
            if key is None:
                lines.append("#EXT-X-KEY:METHOD=NONE")
            else:
                iv = key.iv or (track.sequence + position).to_bytes(16, "big")
                lines.append(f'#EXT-X-KEY:METHOD=AES-128,URI="{key_files[key]}",IV=0x{iv.hex()}')
            previous, first = key, False
        lines.append(f"#EXTINF:{track.durations[position]:.6f},")
        lines.append(f"seg{index}-{start + position}.bin")
    lines.append("#EXT-X-ENDLIST")
    path = directory / f"track{index}.m3u8"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def download_stream(candidate, target, *, referer="", cancel=None, on_progress=None, budget_hook=None,
                    ffmpeg=None, max_bytes=MAX_TOTAL_BYTES, max_height=0, timeout=3600,
                    fetch=None, downloader=None, proxy=None):
    """Save a complete supported VOD, atomically publishing only after local mux."""
    if type(max_bytes) is not int or not 0 < max_bytes <= 64 * 1024**3:
        _unsupported("流媒体大小预算无效")
    if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not 0 < timeout <= 86400:
        _unsupported("流媒体时间预算无效")
    _check_cancel(cancel)
    target = Path(target).absolute()
    if target.exists():
        raise FileExistsError(target)
    if target.suffix.lower() not in (".mp4", ".m4a"):
        _unsupported("流媒体完成文件必须保存为 MP4 或 M4A")
    if not ffmpeg or not Path(ffmpeg).is_file():
        _unsupported("缺少 FFmpeg，无法合并流媒体")
    if downloader is None:
        from ..core.media_transport import download_to
        downloader = download_to
    deadline = time.monotonic() + timeout
    plan = build_stream_plan(candidate, referer=referer, cancel=cancel, max_height=max_height, fetch=fetch,
                             proxy=proxy, deadline=deadline)
    total_segments = sum(len(track.segments) + bool(track.init_url) for track in plan.tracks)
    if not 0 < total_segments <= MAX_SEGMENTS * 2 + 2:
        _unsupported("流媒体总分片数量超过限制")
    target.parent.mkdir(parents=True, exist_ok=True)
    parent = target.parent.resolve()
    got, completed, inputs = 0, 0, []
    with tempfile.TemporaryDirectory(prefix=".ogstream-", dir=parent) as temporary:
        scratch = Path(temporary).resolve()
        if scratch.parent != parent:
            _unsupported("流媒体临时目录不在目标目录中")
        for index, track in enumerate(plan.tracks):
            encrypted = bool(track.keys) or track.init_key is not None
            key_files = {}
            if encrypted:
                # AES-128 clear keys travel through the owned transport like segments:
                # exactly 16 bytes each, deduplicated by URI+IV, never handed to FFmpeg remotely.
                unique_keys = ([track.init_key] if track.init_key is not None else []) + [
                    item for item in track.keys if item is not None]
                for key in dict.fromkeys(unique_keys):
                    _check_cancel(cancel)
                    if len(key_files) >= MAX_KEYS:
                        _unsupported("HLS 密钥数量超过限制")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TransientError("流媒体保存超过时间预算")
                    limit = min(max_bytes - got, 17)
                    if limit < 16:
                        _unsupported("流媒体超过总大小预算")
                    name = f"key{index}-{len(key_files)}.bin"
                    local_key = scratch / name
                    result = downloader(key.uri, local_key, referer=referer, cancel=cancel,
                                        budget_hook=budget_hook, max_bytes=limit,
                                        timeout=max(0.1, remaining), proxy=proxy)
                    written = local_key.stat().st_size
                    if written != 16 or int(result.bytes_written) != written:
                        _unsupported("HLS AES-128 密钥必须恰为 16 字节")
                    got += written
                    key_files[key] = name
            local_track = scratch / f"track{index}.bin"
            track_format = None
            assembled = None if encrypted else local_track.open("xb")
            try:
                urls = ((track.init_url,) if track.init_url else ()) + track.segments
                for offset, url in enumerate(urls):
                    _check_cancel(cancel)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TransientError("流媒体保存超过时间预算")
                    piece_limit = MAX_INIT_BYTES if track.init_url and offset == 0 else MAX_SEGMENT_BYTES
                    limit = min(max_bytes - got, piece_limit)
                    if limit <= 0:
                        _unsupported("流媒体超过总大小预算")
                    local_segment = scratch / f"seg{index}-{offset}.bin"
                    def progress(done, _total, base=got):
                        _check_cancel(cancel)
                        if on_progress is not None:
                            on_progress(base + done, None)
                    result = downloader(url, local_segment, referer=referer, cancel=cancel,
                                        on_progress=progress, budget_hook=budget_hook,
                                        max_bytes=limit, timeout=max(0.1, remaining), proxy=proxy)
                    written = local_segment.stat().st_size
                    if written == 0 or written > limit or int(result.bytes_written) != written:
                        _unsupported("流媒体分片为空或超过预算")
                    got += written
                    if encrypted:
                        # Keep ciphertext as-is; FFmpeg decrypts while reading the local playlist.
                        track_format = "hls"
                        completed += 1
                        continue
                    is_init = bool(track.init_url) and offset == 0
                    media_format = _input_format(local_segment, init=is_init,
                                                 fragment=bool(track.init_url) and not is_init, cancel=cancel)
                    if track_format is not None and track_format != media_format:
                        _unsupported("流媒体分片格式发生变化")
                    if not track.init_url and len(track.segments) > 1 and media_format == "mov":
                        _unsupported("多个 MP4 分片需要明确的初始化文件")
                    track_format = media_format
                    with local_segment.open("rb") as source:
                        while True:
                            _check_cancel(cancel)
                            block = source.read(256 * 1024)
                            if not block:
                                break
                            assembled.write(block)
                    local_segment.unlink()
                    completed += 1
                if assembled is not None:
                    assembled.flush()
                    os.fsync(assembled.fileno())
            finally:
                if assembled is not None:
                    assembled.close()
            if encrypted:
                inputs.append((_local_hls_playlist(scratch, index, track, key_files), "hls"))
            else:
                inputs.append((local_track, track_format))
        output = scratch / "complete.mp4"
        _check_cancel(cancel)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TransientError("流媒体保存超过时间预算")
        _mux(ffmpeg, inputs, plan.tracks, output, cancel, timeout=min(300, remaining))
        _check_cancel(cancel)
        observed_duration = _verify_mp4(output, cancel=cancel)
        tolerance = max(0.25, min(2.0, plan.duration * 0.01))
        if observed_duration is None or observed_duration <= 0 or abs(observed_duration - plan.duration) > tolerance:
            _unsupported("完成文件时长与清单不一致，未发布可能缺片的文件")
        written = output.stat().st_size
        if written > max_bytes:
            _unsupported("流媒体完成文件超过总大小预算")
        if on_progress is not None:
            on_progress(got, got)
        _check_cancel(cancel)
        if os.name == "nt":
            os.rename(output, target)  # Windows rename fails rather than overwriting an existing target.
        else:
            os.link(output, target)
            output.unlink()
        return StreamDownloadResult(target, written, got, completed, plan.protocol)


class MediaStreamsEngine(Engine):
    name = "sites"

    def run(self, spec, em):
        from ..core.media_admission import candidate_from_spec
        from .media_direct import prepare_output
        from .bandwidth_runtime import active_budget

        candidate = candidate_from_spec(spec, allow_streams=True)
        if candidate.kind not in ("hls", "dash"):
            _unsupported("这不是流媒体保存任务")
        control = getattr(em, "control", None)
        if control is not None:
            control.check()
        path = prepare_output(spec, candidate, create=False)
        em.add_total(1)
        if is_dry_run(spec):
            report_planned(em, path)
            return
        if path.is_file():
            if path.stat().st_size:
                em.file("skip", str(path), "已存在")
                return
            # v0.44: a 0-byte leftover of an interrupted save -- download_stream refuses an existing target
            # (FileExistsError) and Windows' final rename would fail over it: remove it and download again.
            path.unlink(missing_ok=True)
        path = prepare_output(spec, candidate, create=True)
        reserve = _option_int(getattr(spec.options, "min_free_mb", 0)) * 1024**2
        last_space_check = float("-inf")
        def cancel():
            nonlocal last_space_check
            if control is not None:
                control.check()
            now = time.monotonic()
            if reserve and now - last_space_check >= 1:
                last_space_check = now
                space = free_space(path.parent)
                if space is not None and space[0] < reserve:
                    raise DiskFullError("保存流媒体会低于保留空间，已停止下载")
            return False
        cancel()
        from ..core import media_transport

        budget = active_budget() or RateLimiter(_option_int(spec.options.speed_limit_kb) * 1024, control=control)
        maximum = size_cap(spec) or MAX_TOTAL_BYTES
        try:
            result = download_stream(candidate, path, referer=candidate.source_url, cancel=cancel,
                                     on_progress=lambda done, total: em.bytes(path.name, done, total),
                                     budget_hook=budget.throttle, ffmpeg=spec.ffmpeg,
                                     max_bytes=maximum, max_height=spec.options.max_height,
                                     timeout=max(3600, _option_float(spec.options.timeout)), proxy=spec.proxy)
        except media_transport.MediaCancelled:
            if control is not None:
                control.check()
            raise TransientError("流媒体下载已取消，未发布新文件") from None
        except media_transport.MediaCleanupError as error:
            failure = UnsupportedError("本次流媒体保存未能安全结束，已停止自动重试；请退出程序后重试")
            failure.cleanup_uncertain = True
            failure.ownership = error.ownership
            failure.cleanup_error = error
            raise failure from error
        except media_transport.MediaLocalError as error:
            raise LocalError("流媒体文件写入失败，请检查保存路径和磁盘空间", local=error.local) from None
        except FileExistsError:
            em.file("skip", str(path), "同名文件已存在，未覆盖")
            return
        except EngineError:
            raise
        except OSError as error:
            raise LocalError("流媒体文件写入失败，请检查保存路径和磁盘空间",
                             local=local_kind(error) or "root") from None
        except media_transport.MediaTransportError as error:
            message = str(error)
            if "超过大小上限" in message:
                em.file("skip", str(path), "超过所选文件大小上限")
                return
            if "HTTP 401" in message or "HTTP 403" in message:
                raise UnsupportedError("该流媒体拒绝匿名访问，当前不能保存；请重新确认页面权限") from None
            if "HTTP 404" in message or "HTTP 410" in message:
                raise UnsupportedError("流媒体资源已失效或不存在，请重新分析页面") from None
            if "429" in message:
                raise RateLimitedError("媒体网站暂时限制了请求，请稍后再试") from None
            raise TransientError("流媒体请求失败或被拒绝，未完成文件；请重新嗅探后重试") from None
        em.file("ok", str(result.path), "已保存流媒体")
        em.settled(result.path.parent)
