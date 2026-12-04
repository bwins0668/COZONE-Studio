"""Bounded, offline HLS/DASH discovery; no media, keys or licenses are fetched.

Candidates describe observed playlist/representation addresses.  They are not a
transfer verdict.  In particular, a master playlist cannot establish whether its
children are live or encrypted; the download engine must validate them again.
"""
from __future__ import annotations

from dataclasses import replace
import io
import re
from urllib.parse import urljoin, urlsplit
import xml.etree.ElementTree as ET

from .media_discovery import DiscoveryResult, MediaCandidate, make_candidate, merge_candidates

MAX_MANIFEST_BYTES = 4 * 1024 * 1024
MAX_LINES = 20000
MAX_LINE_CHARS = 16384
MAX_XML_NODES = 20000
MAX_XML_DEPTH = 64
MAX_BASE_URLS = 16
MAX_REPRESENTATIONS = 2048
_HLS_MIMES = frozenset(('application/vnd.apple.mpegurl', 'application/x-mpegurl', 'audio/mpegurl',
                        'audio/x-mpegurl'))
_ATTR_NAME = re.compile(r'[A-Z0-9-]+\Z')
_FORBIDDEN_XML = re.compile(r'<!\s*(?:DOCTYPE|ENTITY)\b', re.I)
_XML_BASE = '{http://www.w3.org/XML/1998/namespace}base'
_DASH_NS = 'urn:mpeg:dash:schema:mpd:2011'


class _Limit(ValueError):
    pass


class _Output:
    def __init__(self, limit: int):
        self.limit = limit
        self.rows: list[MediaCandidate] = []
        self.indices: dict[str, int] = {}
        self.warnings: list[str] = []
        self.truncated = False

    def warn(self, message: str):
        if message not in self.warnings and len(self.warnings) < 16:
            self.warnings.append(message)

    def add(self, url: str, kind: str, source: str, evidence: str, **values):
        try:
            candidate = make_candidate(url, kind=kind, source_url=source,
                                       evidence=(evidence,), title=values.pop('title', ''))
            if candidate is None:
                self.warn('清单包含不支持的媒体地址，已忽略。')
                return
            self.add_candidate(replace(candidate, **values))
        except (TypeError, ValueError):
            self.warn('清单包含无效媒体元数据，已忽略。')

    def add_candidate(self, candidate: MediaCandidate):
        # Known identities must still absorb later protection/evidence at the
        # unique-output limit. Limiting raw observations first could lose DRM.
        previous = self.indices.get(candidate.key)
        if previous is not None:
            self.rows[previous] = merge_candidates((self.rows[previous], candidate), limit=1)[0]
        elif len(self.rows) >= self.limit:
            self.truncated = True
            self.warn('清单候选达到数量上限，其余条目未展开。')
        else:
            self.indices[candidate.key] = len(self.rows)
            self.rows.append(candidate)

    def result(self):
        return DiscoveryResult(candidates=merge_candidates(self.rows, limit=self.limit),
                               warnings=tuple(self.warnings), truncated=self.truncated)


def _text(body: str | bytes) -> str:
    if isinstance(body, bytes):
        if len(body) > MAX_MANIFEST_BYTES:
            raise _Limit('清单超过大小上限。')
        encoding = 'utf-16' if body.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8-sig'
        return body.decode(encoding, errors='strict')
    if not isinstance(body, str):
        raise ValueError('清单必须是文本或字节。')
    if len(body) > MAX_MANIFEST_BYTES or len(body.encode('utf-8')) > MAX_MANIFEST_BYTES:
        raise _Limit('清单超过大小上限。')
    return body.removeprefix('\ufeff')


def _uri(base: str, value: str) -> str:
    value = value.strip()
    if not value or len(value) > 8192 or any(ord(char) < 32 or ord(char) == 127 for char in value):
        return ''
    try:
        result = urljoin(base, value)
        candidate = make_candidate(result, kind='hls', source_url=base)
        return candidate.url if candidate else ''
    except (TypeError, ValueError):
        return ''


def _attrs(text: str) -> dict[str, str]:
    """Parse RFC 8216 attribute lists without splitting quoted commas."""
    result: dict[str, str] = {}
    start = 0
    quoted = False
    parts = []
    for index, char in enumerate(text):
        if char == '"':
            quoted = not quoted
        elif char == ',' and not quoted:
            parts.append(text[start:index])
            start = index + 1
    if quoted:
        raise ValueError('unclosed quoted attribute')
    parts.append(text[start:])
    if len(parts) > 48:
        raise ValueError('too many attributes')
    for part in parts:
        key, equals, value = part.partition('=')
        key, value = key.strip(), value.strip()
        if not equals or not _ATTR_NAME.fullmatch(key) or key in result or not value:
            raise ValueError('invalid or duplicate attribute')
        if value.startswith('"'):
            if not value.endswith('"') or '"' in value[1:-1]:
                raise ValueError('invalid quoted attribute')
            value = value[1:-1]
        elif '"' in value:
            raise ValueError('invalid attribute quote')
        result[key] = value
    return result


def _positive(value: str | None, maximum: int = 10**12) -> int | None:
    if not value or not value.isascii() or not value.isdecimal() or len(value) > 13:
        return None
    number = int(value)
    return number if 0 < number <= maximum else None


def _quality(attrs: dict[str, str]) -> dict:
    width = height = None
    resolution = attrs.get('RESOLUTION', '')
    if re.fullmatch(r'[0-9]{1,6}x[0-9]{1,6}', resolution):
        width, height = (_positive(part, 100000) for part in resolution.split('x'))
    bandwidth = _positive(attrs.get('AVERAGE-BANDWIDTH')) or _positive(attrs.get('BANDWIDTH'))
    return dict(width=width, height=height, bandwidth=bandwidth,
                quality=f'{height}p' if height else '', codecs=attrs.get('CODECS', '')[:256])


def _hls(text: str, manifest_url: str, output: _Output):
    raw: list[tuple[str, dict[str, str], str]] = []
    pending = None
    master = media = end = encrypted = protected = invalid_key = False
    encryption_methods: set[str] = set()
    segments = 0
    first = True
    for number, raw_line in enumerate(io.StringIO(text), 1):
        if number > MAX_LINES or len(raw_line) > MAX_LINE_CHARS:
            raise _Limit('HLS 清单超过行数或单行长度上限。')
        line = raw_line.strip()
        if not line:
            continue
        if first:
            first = False
            if line != '#EXTM3U':
                output.warn('内容不是有效的 HLS 清单。')
                return
            continue
        if line.startswith('#EXT-X-KEY:') or line.startswith('#EXT-X-SESSION-KEY:'):
            try:
                attributes = _attrs(line.partition(':')[2])
                method = attributes.get('METHOD', '')
                if method != 'NONE':
                    encrypted = True
                    encryption_methods.add(method or '未知')
                    protected |= attributes.get('KEYFORMAT', 'identity') != 'identity'
                    invalid_key |= method not in ('AES-128', 'SAMPLE-AES', 'SAMPLE-AES-CTR')
            except ValueError:
                invalid_key = True
                output.warn('HLS 加密声明无效，不能确认可保存。')
        elif line.startswith('#EXT-X-STREAM-INF:'):
            master = True
            if pending is not None:
                output.warn('HLS 变体缺少地址，已忽略。')
            try:
                pending = _attrs(line.partition(':')[2])
            except ValueError:
                pending = None
                output.warn('HLS 变体属性无效，已忽略。')
        elif line.startswith('#EXT-X-MEDIA:') or line.startswith('#EXT-X-I-FRAME-STREAM-INF:'):
            master = True
            try:
                attributes = _attrs(line.partition(':')[2])
                tag = 'iframe' if line.startswith('#EXT-X-I-FRAME') else attributes.get('TYPE', '').lower()
                address = attributes.get('URI', '')
                if tag not in ('iframe', 'audio', 'video', 'subtitles', 'closed-captions'):
                    output.warn('HLS 媒体轨类型未知，已忽略。')
                    continue
                if tag == 'closed-captions':
                    if address:
                        output.warn('HLS 内嵌字幕声明不能包含独立地址，已忽略。')
                    continue
                if address:
                    if len(raw) < 512:
                        raw.append((address, attributes, tag))
                    else:
                        output.truncated = True
                elif tag == 'subtitles':
                    output.warn('HLS 字幕轨未给出地址，已忽略。')
                # AUDIO/VIDEO without URI may be muxed into a variant. No URL is invented.
            except ValueError:
                output.warn('HLS 音轨或字幕属性无效，已忽略。')
        elif line == '#EXT-X-ENDLIST':
            end = True
            media = True
        elif line.startswith(('#EXTINF:', '#EXT-X-TARGETDURATION:', '#EXT-X-MEDIA-SEQUENCE:',
                              '#EXT-X-PART:', '#EXT-X-PRELOAD-HINT:', '#EXT-X-MAP:')):
            media = True
        elif not line.startswith('#'):
            if pending is not None:
                if len(raw) < 512:
                    raw.append((line, pending, 'variant'))
                else:
                    output.truncated = True
                pending = None
            elif media:
                segments += 1
            else:
                output.warn('HLS 中未关联声明的地址已忽略。')
    if first:
        output.warn('HLS 清单为空。')
        return
    if pending is not None:
        output.warn('HLS 变体缺少地址，已忽略。')
    if master and media:
        output.warn('HLS 同时混用主清单和媒体清单声明，未展开。')
        output.add(manifest_url, 'hls', manifest_url, 'hls-invalid', title='HLS 清单',
                   mime='application/vnd.apple.mpegurl', requires_resolution=True,
                   note='主清单与媒体清单混用，需进一步核实。')
        return
    if not master and not media:
        output.warn('HLS 尚未给出媒体或变体声明。')
        output.add(manifest_url, 'hls', manifest_url, 'hls-empty', title='HLS 清单',
                   mime='application/vnd.apple.mpegurl', requires_resolution=True,
                   note='未观察到媒体条目。')
        return
    note = '主清单；子清单的直播和保护状态尚未核实。' if master else f'媒体清单；观察到 {segments} 个分片地址。'
    if encrypted:
        note += ' 加密方式：' + '、'.join(sorted(encryption_methods))[:100] + '；本次未获取密钥。'
    if protected:
        note += ' 存在非 identity KEYFORMAT 保护声明。'
    needs_resolution = encrypted or invalid_key or (not master and segments == 0)
    has_playable_entry = any(tag in ('variant', 'audio', 'video') and _uri(manifest_url, address)
                             for address, _, tag in raw)
    output.add(manifest_url, 'hls', manifest_url, 'hls-master' if master else 'hls-media',
               title='HLS 主清单' if master else 'HLS 媒体清单', mime='application/vnd.apple.mpegurl',
               drm=protected, live=not end if not master else False,
               requires_resolution=needs_resolution or (master and not has_playable_entry),
               note=note, quality='自动' if master else '')
    for address, attrs, tag in raw:
        resolved = _uri(manifest_url, address)
        if not resolved:
            output.warn('HLS 包含无效的媒体地址，已忽略。')
            continue
        quality = _quality(attrs)
        name = attrs.get('NAME', '')[:192]
        language = attrs.get('LANGUAGE', '')[:64]
        kind = 'hls'
        extension = urlsplit(resolved).path.lower().rsplit('.', 1)[-1]
        subtitle_mime = {'vtt': 'text/vtt', 'srt': 'application/x-subrip',
                         'ttml': 'application/ttml+xml', 'dfxp': 'application/ttml+xml'}.get(extension)
        if tag == 'subtitles' and subtitle_mime:
            kind = 'subtitle'
        row_note = note if protected or encrypted or invalid_key else '子资源保护与直播状态将在进一步解析时核实。'
        if tag == 'iframe':
            row_note = '仅关键帧预览清单，不是完整视频。'
        output.add(resolved, kind, manifest_url, 'hls-' + tag,
                   title=name or {'audio': 'HLS 音轨', 'subtitles': 'HLS 字幕',
                                  'iframe': 'HLS 关键帧预览'}.get(tag, 'HLS 变体'),
                   mime=subtitle_mime if kind == 'subtitle' else 'application/vnd.apple.mpegurl',
                   language=language, drm=protected, requires_resolution=needs_resolution or tag == 'iframe',
                   note=row_note, **quality)


def _local(tag: str) -> str:
    return tag.rsplit('}', 1)[-1]


def _children(element: ET.Element, name: str):
    return [child for child in element if child.tag in (name, '{' + _DASH_NS + '}' + name)]


def _xml(text: str) -> ET.Element:
    if _FORBIDDEN_XML.search(text):
        raise ValueError('XML DTD 和实体声明不受支持。')
    depth = count = 0
    parser = ET.iterparse(io.StringIO(text), events=('start', 'end'))
    for event, element in parser:
        if event == 'start':
            depth += 1
            count += 1
            if depth > MAX_XML_DEPTH or count > MAX_XML_NODES or len(element.attrib) > 48:
                raise _Limit('DASH 清单超过节点、深度或属性数量上限。')
        else:
            depth -= 1
    return parser.root


def _bases(parents: tuple[str, ...], element: ET.Element, output: _Output) -> tuple[str, ...]:
    xml_base = element.get(_XML_BASE, '')
    if xml_base:
        parents = tuple(value for parent in parents if (value := _uri(parent, xml_base)))
    declared = _children(element, 'BaseURL')
    if not declared:
        return parents
    result = []
    for parent in parents:
        for child in declared:
            value = _uri(parent, child.text or '')
            if value and value not in result:
                if len(result) >= MAX_BASE_URLS:
                    output.truncated = True
                    output.warn('DASH BaseURL 备选超过上限，其余地址未展开。')
                    return tuple(result)
                result.append(value)
    if not result:
        output.warn('DASH BaseURL 无有效的 HTTP(S) 地址。')
    return tuple(result)


def _kind(attributes: dict[str, str]) -> str:
    mime = attributes.get('mimeType', '').lower()
    content = attributes.get('contentType', '').lower()
    codecs = attributes.get('codecs', '').lower()
    if content == 'text' or mime.startswith('text/') or 'ttml' in mime or codecs.startswith(('stpp', 'wvtt')):
        return 'subtitle'
    if content == 'audio' or mime.startswith('audio/'):
        return 'audio'
    if content == 'video' or mime.startswith('video/'):
        return 'video'
    return 'unknown'


def _segmented(element: ET.Element) -> bool:
    return any(_children(element, name) for name in ('SegmentTemplate', 'SegmentList', 'SegmentBase'))


def _protected(element: ET.Element) -> bool:
    return bool(_children(element, 'ContentProtection'))


def _dash(text: str, manifest_url: str, output: _Output):
    root = _xml(text)
    if root.tag not in ('MPD', '{' + _DASH_NS + '}MPD'):
        output.warn('XML 根节点不是 DASH MPD。')
        return
    live = root.get('type', 'static') == 'dynamic'
    unknown_type = root.get('type', 'static') not in ('static', 'dynamic')
    base = _bases((manifest_url,), root, output)
    descriptions: list[str] = []
    direct = _Output(512)
    count = 0
    any_protected = any(node.tag in ('ContentProtection', '{' + _DASH_NS + '}ContentProtection')
                        for node in root.iter())
    segmented_count = 0
    periods = _children(root, 'Period')
    for period in periods:
        period_base = _bases(base, period, output)
        period_protected = _protected(root) or _protected(period)
        period_segmented = _segmented(root) or _segmented(period)
        for adaptation in _children(period, 'AdaptationSet'):
            adaptation_base = _bases(period_base, adaptation, output)
            adaptation_protected = period_protected or _protected(adaptation)
            adaptation_segmented = period_segmented or _segmented(adaptation)
            for representation in _children(adaptation, 'Representation'):
                count += 1
                if count > MAX_REPRESENTATIONS:
                    output.truncated = True
                    output.warn('DASH 表示数量超过上限，其余表示未展开。')
                    break
                attrs = {**root.attrib, **period.attrib, **adaptation.attrib, **representation.attrib}
                kind = _kind(attrs)
                bandwidth = _positive(attrs.get('bandwidth'))
                width, height = _positive(attrs.get('width'), 100000), _positive(attrs.get('height'), 100000)
                language = attrs.get('lang', '')[:64]
                quality = f'{height}p' if height else (f'{bandwidth // 1000} kbps' if bandwidth else '')
                protected = adaptation_protected or _protected(representation)
                any_protected |= protected
                segmented = adaptation_segmented or _segmented(representation)
                segmented_count += segmented
                if len(descriptions) < 12:
                    label = '/'.join(value for value in (kind, quality, language) if value)
                    if label and label not in descriptions:
                        descriptions.append(label)
                addresses = _bases(adaptation_base, representation, output)
                # A directory, original MPD, or a segmented representation is not a complete media file.
                if segmented or kind == 'unknown':
                    continue
                for address in addresses:
                    path = urlsplit(address).path
                    if address == manifest_url or not path or path.endswith('/') or '$' in path:
                        continue
                    direct.add(address, kind, manifest_url, 'dash-baseurl', drm=protected, live=live,
                               requires_resolution=unknown_type, note='MPD 明确给出的非分段媒体地址。',
                               title=attrs.get('id', '')[:192] or 'DASH 媒体表示',
                               mime=attrs.get('mimeType', '')[:128], language=language, quality=quality,
                               bandwidth=bandwidth, width=width, height=height, codecs=attrs.get('codecs', '')[:256])
    observed_count = min(count, MAX_REPRESENTATIONS)
    note = f'MPD 观察到 {observed_count} 个表示；'
    if descriptions:
        note += '，'.join(descriptions)[:500] + '。'
    if segmented_count:
        note += ' 含分段表示，未把模板或分片伪装成完整文件。'
    if any_protected:
        note += ' 存在 ContentProtection 保护声明，未访问密钥或许可服务。'
    if not count:
        output.warn('DASH 未给出可解析的 Representation。')
    if unknown_type:
        output.warn('DASH type 声明未知，需进一步核实。')
    output.add(manifest_url, 'dash', manifest_url, 'dash-mpd', title='DASH 清单',
               mime='application/dash+xml', quality='自动', drm=any_protected, live=live,
               requires_resolution=not count or unknown_type, note=note[:768])
    output.truncated |= direct.truncated
    for warning in direct.warnings:
        output.warn(warning)
    for candidate in direct.rows:
        output.add_candidate(candidate)


def discover_manifest(body: str | bytes, manifest_url: str, content_type: str = '', *,
                      limit: int = 512) -> DiscoveryResult:
    """Return bounded observed media addresses; never access a network or settings.

    A relative reference follows URL resolution rules.  Query credentials are not
    copied from a parent manifest onto a different child path or CDN.
    """
    if type(limit) is not int or not 1 <= limit <= 512:
        raise ValueError('清单候选数量必须在 1 到 512 之间。')
    output = _Output(limit)
    if not isinstance(manifest_url, str) or make_candidate(manifest_url, kind='hls') is None:
        output.warn('清单地址必须是有效的 HTTP(S) 地址。')
        return output.result()
    if not isinstance(content_type, str):
        raise ValueError('清单内容类型必须是文本。')
    try:
        text = _text(body)
        if '\x00' in text:
            raise ValueError('清单含有无效控制字符。')
        stripped = text.lstrip()
        mime = content_type.partition(';')[0].strip().lower()
        if stripped.startswith('#EXTM3U') or mime in _HLS_MIMES:
            if isinstance(body, bytes) and body.startswith((b'\xff\xfe', b'\xfe\xff')):
                output.warn('HLS 必须使用 UTF-8 编码，未展开。')
                return output.result()
            _hls(stripped, manifest_url, output)
        elif stripped.startswith('<') or mime == 'application/dash+xml':
            _dash(text, manifest_url, output)
        else:
            output.warn('未识别为 HLS 或 DASH 清单。')
    except _Limit as error:
        output = _Output(limit)
        output.truncated = True
        output.warn(str(error))
    except (UnicodeError, ET.ParseError, ValueError):
        output = _Output(limit)
        output.warn('清单编码、XML 或属性格式无效，未展开。')
    return output.result()
