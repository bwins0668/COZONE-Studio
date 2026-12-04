"""Bounded OPDS metadata, with acquisition permissions kept separate from links.

This module reads metadata only. It never opens a book, follows a login flow or
loads a user profile. Network calls are injected, or use the existing anonymous,
DNS-pinned metadata transport. Pagination always needs a new explicit call.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
from html import unescape
from html.parser import HTMLParser
import ipaddress
import json
import math
import re
import threading
import time
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit
import xml.etree.ElementTree as ET

from .aggregation_models import CatalogItem, DownloadOption, ProviderInfo, SearchPage
from .media_discovery import MediaCandidate
from .media_transport import MediaCancelled, fetch_metadata

MAX_METADATA_BYTES = 4 * 1024 * 1024
MAX_NODES = 20000
MAX_DEPTH = 32
MAX_ENTRIES = 500
MAX_LINKS = 64
MAX_OPTIONS = 64
MAX_URL = 2048
MAX_TEXT = 4096
MAX_CACHE = 256
ATOM = 'http://www.w3.org/2005/Atom'
DC = 'http://purl.org/dc/terms/'
DC11 = 'http://purl.org/dc/elements/1.1/'
OPDS = 'http://opds-spec.org/2010/catalog'
XML_BASE = '{http://www.w3.org/XML/1998/namespace}base'
ACQUISITION = 'http://opds-spec.org/acquisition'
_AUTH_MIMES = frozenset(('application/opds-authentication+json', 'application/vnd.opds.authentication.v1.0+json'))
_DRM_MIMES = frozenset(('application/vnd.adobe.adept+xml', 'application/vnd.readium.lcp.license.v1.0+json'))
_METADATA_MIMES = frozenset(('application/atom+xml', 'application/opds+json',
                            'application/opds-publication+json', 'application/xml', 'text/xml'))
_HTML_MIMES = frozenset(('text/html', 'application/xhtml+xml'))
_FORMATS = {
    'application/epub+zip': 'EPUB', 'application/pdf': 'PDF',
    'application/x-mobipocket-ebook': 'MOBI', 'application/vnd.amazon.ebook': 'AZW',
    'application/x-fictionbook+xml': 'FB2', 'image/vnd.djvu': 'DJVU', 'image/x-djvu': 'DJVU',
    'application/rtf': 'RTF', 'text/rtf': 'RTF', 'text/plain': 'TXT',
}
_EXTENSIONS = {'epub': 'EPUB', 'pdf': 'PDF', 'mobi': 'MOBI', 'azw': 'AZW', 'azw3': 'AZW3',
               'fb2': 'FB2', 'djvu': 'DJVU', 'djv': 'DJVU', 'rtf': 'RTF', 'txt': 'TXT'}
_VOLATILE_QUERY = frozenset(('token', 'access_token', 'sig', 'signature', 'expires', 'expiry',
                              'policy', 'key-pair-id', 'awsaccesskeyid'))
_ID = re.compile(r'^[a-z][a-z0-9_.-]{0,63}$')
_CONTROL = re.compile(r'[\x00-\x20\x7f]')


class OpdsError(ValueError):
    """Malformed, unsupported or disallowed OPDS metadata."""


class OpdsAuthorizationRequired(OpdsError):
    """Metadata indicates an authorization interaction, not a book payload."""


class _PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def _text(value, limit=MAX_TEXT):
    if not isinstance(value, str):
        return ''
    value = value[:limit * 2]
    parser = _PlainText()
    try:
        parser.feed(value)
        value = ''.join(parser.parts)
    except (ValueError, RecursionError):
        value = unescape(re.sub(r'<[^>]*>', '', value))
    value = re.sub(r'\s+', ' ', ''.join(char for char in value if ord(char) >= 32 or char in '\n\t')).strip()
    return value.encode('utf-8', errors='ignore')[:limit].decode('utf-8', errors='ignore')


def validate_opds_url(url, base=''):
    """Validate inert URL syntax; this is never permission to contact its host."""
    if not isinstance(url, str) or not url or len(url) > MAX_URL or _CONTROL.search(url) or '\\' in url:
        raise OpdsError('OPDS地址无效')
    try:
        url.encode('utf-8')
        result = urljoin(base, url)
        parsed = urlsplit(result)
        host = parsed.hostname or ''
        port = parsed.port
        if (parsed.scheme not in ('http', 'https') or not host or parsed.username is not None
                or parsed.password is not None or (port is not None and not 1 <= port <= 65535)):
            raise ValueError
        host.encode('idna')
        if urlsplit(base).scheme == 'https' and parsed.scheme != 'https':
            raise ValueError
        parse_qsl(parsed.query, keep_blank_values=True, max_num_fields=64)
        result = urlunsplit((parsed.scheme, parsed.netloc, parsed.path or '/', parsed.query, ''))
        if len(result) > MAX_URL:
            raise ValueError
        # Match the same inert syntax contract used by ProviderInfo.homepage;
        # this object performs no DNS lookup or private-address authorization.
        MediaCandidate(result, 'unknown')
        return result
    except (UnicodeError, ValueError):
        raise OpdsError('OPDS仅接受无凭据的HTTP(S)地址，且不降级HTTPS') from None


def _url(value, base):
    try:
        return validate_opds_url(value, base)
    except OpdsError:
        return ''


def _mime(value):
    return value.partition(';')[0].strip().lower() if isinstance(value, str) else ''


def _integer(value):
    if type(value) is int:
        return value if 0 <= value <= 2**63 - 1 else None
    if isinstance(value, str) and re.fullmatch(r'[0-9]{1,19}', value):
        number = int(value)
        return number if number <= 2**63 - 1 else None
    return None


def _relations(value):
    if isinstance(value, str):
        return tuple(value.split()[:16])
    if isinstance(value, list):
        return tuple(row for row in value[:16] if isinstance(row, str) and len(row) <= 256)
    return ()


def _stable_url(url):
    parsed = urlsplit(url)
    query = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True, max_num_fields=64)
             if key.lower() not in _VOLATILE_QUERY and not key.lower().startswith('x-amz-')]
    return urlunsplit((parsed.scheme, parsed.netloc.lower(), parsed.path, urlencode(sorted(query)), ''))


def _digest(*values):
    raw = json.dumps(values, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()[:32]


def _format(mime, url):
    path = urlsplit(url).path.lower()
    if path.endswith('.kepub.epub'):
        return 'KEPUB'
    extension = path.rsplit('.', 1)[-1] if '.' in path.rsplit('/', 1)[-1] else ''
    if extension in _EXTENSIONS:
        return _EXTENSIONS[extension]
    return _FORMATS.get(mime, '')


def _check(cancel):
    if cancel is not None and cancel():
        raise MediaCancelled('OPDS操作已取消')


class _BoundedTreeBuilder(ET.TreeBuilder):
    def __init__(self):
        super().__init__()
        self.depth = self.nodes = self.characters = 0

    def doctype(self, name, pubid, system):
        raise OpdsError('OPDS不接受DTD或实体声明')

    def start(self, tag, attrs):
        self.depth += 1
        self.nodes += 1
        if (self.depth > MAX_DEPTH or self.nodes > MAX_NODES or len(attrs) > 64
                or len(tag) > 512 or any(len(key) > 512 or len(value) > 32768 for key, value in attrs.items())):
            raise OpdsError('OPDS XML超出解析预算')
        return super().start(tag, attrs)

    def end(self, tag):
        result = super().end(tag)
        self.depth -= 1
        return result

    def data(self, data):
        self.characters += len(data)
        if self.characters > MAX_METADATA_BYTES:
            raise OpdsError('OPDS XML文本超出解析预算')
        return super().data(data)


def _body(body):
    if isinstance(body, str):
        raw = body.encode('utf-8')
    elif isinstance(body, bytes):
        raw = body
    else:
        raise OpdsError('OPDS响应不是文本或字节')
    if not raw or len(raw) > MAX_METADATA_BYTES:
        raise OpdsError('OPDS响应为空或超过大小限制')
    return raw


def _json(raw):
    def reject_constant(value):
        raise OpdsError('OPDS JSON包含无效数值')
    try:
        result = json.loads(raw.decode('utf-8-sig'), parse_constant=reject_constant)
    except (UnicodeError, ValueError, RecursionError) as error:
        raise OpdsError('OPDS JSON无效') from error
    stack = [(result, 0)]
    nodes = 0
    while stack:
        value, depth = stack.pop()
        nodes += 1
        if nodes > MAX_NODES or depth > MAX_DEPTH:
            raise OpdsError('OPDS JSON超出解析预算')
        if isinstance(value, dict):
            if len(value) > 1024 or len(value) > MAX_NODES - nodes - len(stack):
                raise OpdsError('OPDS JSON对象过大')
            stack.extend((item, depth + 1) for item in value.values())
            if any(len(key) > MAX_TEXT for key in value):
                raise OpdsError('OPDS JSON字段过长')
        elif isinstance(value, list):
            if len(value) > MAX_NODES - nodes - len(stack):
                raise OpdsError('OPDS JSON数组超出解析预算')
            stack.extend((item, depth + 1) for item in value)
        elif isinstance(value, str) and len(value) > 32768:
            raise OpdsError('OPDS JSON文本过长')
        elif isinstance(value, float) and not math.isfinite(value):
            raise OpdsError('OPDS JSON包含无效数值')
    return result


def _element_text(element, tag):
    node = element.find(tag)
    return _text(''.join(node.itertext())) if node is not None else ''


def _base(element, base):
    value = element.get(XML_BASE)
    return validate_opds_url(value, base) if value else base


def _xml_link(element, base):
    properties = {}
    indirect = []
    for child in element:
        local = child.tag.rpartition('}')[2]
        if local == 'indirectAcquisition':
            for count, node in enumerate(child.iter()):
                if count >= 64:
                    break
                if node.tag.rpartition('}')[2] == 'indirectAcquisition':
                    indirect.append({'type': node.get('type', '')})
        elif local in ('authenticate', 'authentication', 'encryption', 'drm'):
            properties[local] = True
        elif local == 'availability':
            properties['availability'] = child.get('status', '')
        elif local == 'price':
            properties['price'] = True
    if indirect:
        properties['indirectAcquisition'] = indirect
    try:
        link_base = _base(element, base)
    except OpdsError:
        link_base = ''
    return {'href': _url(element.get('href', ''), link_base) if link_base else '',
            'rel': element.get('rel', 'alternate'), 'type': element.get('type', ''),
            'title': element.get('title', ''), 'length': element.get('length'), 'properties': properties}


def _json_links(value, base):
    if not isinstance(value, list):
        return []
    result = []
    for row in value[:MAX_LINKS]:
        if not isinstance(row, dict):
            continue
        result.append({**row, 'href': _url(row.get('href', ''), base)})
    return result


def _names(value):
    if isinstance(value, (str, dict)):
        value = [value]
    if not isinstance(value, list):
        return ()
    result = []
    for row in value[:32]:
        raw = row.get('name', '') if isinstance(row, dict) else row
        if isinstance(raw, dict):
            raw = next((v for v in raw.values() if isinstance(v, str) and v.strip()), '')
        text = _text(raw, 256)
        if text and text not in result:
            result.append(text)
    return tuple(result)


def _localized_text(value, limit=MAX_TEXT):
    if isinstance(value, dict):
        value = next((v for v in value.values() if isinstance(v, str) and v.strip()), '')
    return _text(value, limit)


def _language(value):
    if isinstance(value, list):
        return ', '.join(_text(row, 40) for row in value[:8] if isinstance(row, str))[:256]
    return _text(value, 256)


def _indirect(properties):
    value = properties.get('indirectAcquisition')
    if not value:
        return False, False
    stack = list(value if isinstance(value, list) else [value])
    protected = False
    inspected = 0
    while stack and inspected < 128:
        row = stack.pop()
        inspected += 1
        if not isinstance(row, dict):
            continue
        if _mime(row.get('type')) in _DRM_MIMES:
            protected = True
        child = row.get('child', row.get('children', []))
        if isinstance(child, list):
            stack.extend(child[:32])
        elif isinstance(child, dict):
            stack.append(child)
    return True, protected


def _option(link, provider_id, item_id, source_url, license_text, public_acquisition):
    relations = _relations(link.get('rel'))
    normalized = tuple(rel.rstrip('/') for rel in relations)
    recognized = any(rel == ACQUISITION or rel.startswith(ACQUISITION + '/')
                     or rel in ('download', 'preview', 'enclosure', 'sample', 'borrow', 'buy', 'subscribe')
                     for rel in normalized)
    if not recognized:
        return None
    url = link.get('href', '')
    mime = _mime(link.get('type'))
    label = _text(link.get('title', ''), 256)
    properties = link.get('properties') if isinstance(link.get('properties'), dict) else {}
    indirect, indirect_drm = _indirect(properties)
    drm = bool(mime in _DRM_MIMES or indirect_drm or properties.get('encryption') or properties.get('drm'))
    preview = any(rel in ('preview', 'sample', ACQUISITION + '/sample') for rel in normalized)
    interaction = any(rel in (ACQUISITION + '/borrow', ACQUISITION + '/buy', ACQUISITION + '/subscribe',
                              'borrow', 'buy', 'subscribe') for rel in normalized)
    requires_auth = bool(properties.get('authenticate') or properties.get('authentication'))
    price = bool(properties.get('price'))
    state = properties.get('availability', '')
    if isinstance(state, dict):
        state = state.get('state', '')
    path = urlsplit(url).path.lower() if url else ''
    login = bool(re.search(r'/(?:login|signin|sign-in|authenticate|authentication|register)(?:/|\.|$)', path))
    format_name = _format(mime, url)
    if drm:
        availability, note = 'protected', '来源声明受保护资源或DRM许可证，不能作为直接书籍保存'
    elif interaction or requires_auth or price or login or mime in _AUTH_MIMES:
        availability, note = 'needs_auth', '该条目需要来源授权、借阅、购买或订阅流程'
    elif state in ('unavailable', 'reserved'):
        availability, note = 'unavailable', '来源当前标记该资源不可获取'
    elif indirect:
        availability, note = 'unavailable', '来源提供间接获取入口，尚不是实际书籍文件'
    elif (not url or not format_name or mime in _HTML_MIMES or mime in _METADATA_MIMES
          or path.endswith(('.html', '.htm'))):
        availability, note = 'unavailable', '未提供可识别的直接书籍文件地址'
    elif preview:
        availability, note = 'preview', '来源仅提供预览或样本，不是完整书籍'
    elif any(rel in (ACQUISITION + '/open-access', 'download', 'enclosure') for rel in normalized):
        availability, note = 'public', '来源声明直接获取；实际文件仍需传输与格式验证'
    elif public_acquisition and ACQUISITION in normalized:
        availability, note = 'public', '按明确公开来源策略解释获取链接；实际文件尚未验证'
    else:
        availability, note = 'unavailable', '来源未声明开放获取，访问条件尚未确认'
    size_bytes = _integer(link.get('length'))
    if size_bytes is None and isinstance(properties.get('numberOfBytes'), (int, str)):
        size_bytes = _integer(properties.get('numberOfBytes'))
    stable_url = _stable_url(url) if url else ''
    return DownloadOption(provider_id=provider_id, item_id=item_id,
                          option_id='opds-' + _digest(item_id, stable_url, mime, normalized, label),
                          title=label or format_name or '来源获取入口',
                          url=url if availability in ('public', 'preview') else '', format=format_name, mime=mime,
                          size_bytes=size_bytes, availability=availability, source_url=source_url,
                          license=license_text, drm=drm,
                          evidence=('opds-acquisition-metadata', _text('relation:' + ','.join(normalized), 512)),
                          note=note)


@dataclass(frozen=True)
class _Parsed:
    page: SearchPage
    options: dict
    search_links: tuple
    all_items: tuple = ()
    budget_truncated: bool = False
    authorization_required: bool = False


def _item(provider_id, title, identifier, creators, language, year, description, license_text, links, page_url,
          public_acquisition, isbn=''):
    title = _text(title, 512)
    if not title:
        return None, ()
    source_url = ''
    for relation in ('self', 'alternate'):
        source_url = next((link['href'] for link in links
                           if relation in _relations(link.get('rel')) and link['href']), '')
        if source_url:
            break
    source_url = source_url or page_url
    identifier = _text(identifier, 512)
    if not identifier:
        identifier = 'generated-' + _digest(title, creators, language, year, _stable_url(source_url))
    options = []
    seen = set()
    for link in links:
        row = _option(link, provider_id, identifier, source_url, license_text, public_acquisition)
        if row is not None and row.option_id not in seen:
            options.append(row)
            seen.add(row.option_id)
    artwork = next((link['href'] for link in links if link['href'] and
                    any(rel in ('http://opds-spec.org/image', 'http://opds-spec.org/image/thumbnail', 'cover')
                        for rel in _relations(link.get('rel')))), '')
    formats = tuple(dict.fromkeys(row.format for row in options if row.format))
    item = CatalogItem(provider_id=provider_id, item_id=identifier, kind='ebooks', title=title,
                       creators=creators, year=year, language=_text(language, 128), isbn=isbn, source_url=source_url,
                       description=description, license=license_text, artwork_url=artwork, formats=formats,
                       evidence=('opds-metadata',))
    return item, tuple(options[:MAX_OPTIONS])


def _parse(body, page_url, provider_id, limit, public_acquisition):
    page_url = validate_opds_url(page_url)
    if not isinstance(provider_id, str) or not _ID.fullmatch(provider_id):
        raise OpdsError('OPDS来源ID无效')
    if type(limit) is not int or not 1 <= limit <= 50 or type(public_acquisition) is not bool:
        raise OpdsError('OPDS解析条数或来源策略无效')
    raw = _body(body)
    items, options, warnings, feed_links = [], {}, [], []
    entries = []
    stripped = raw.lstrip(b'\xef\xbb\xbf \r\n\t')
    if stripped.startswith((b'{', b'[')):
        document = _json(raw)
        if not isinstance(document, dict):
            raise OpdsError('OPDS JSON根节点必须是对象')
        if 'authentication' in document and 'publications' not in document and 'readingOrder' not in document:
            return _Parsed(SearchPage(provider_id=provider_id, warnings=('来源返回认证说明，未尝试登录',)), {}, (),
                           authorization_required=True)
        feed_links = _json_links(document.get('links'), page_url)
        if isinstance(document.get('publications'), list):
            entries.extend(document['publications'][:MAX_ENTRIES + 1])
        if isinstance(document.get('groups'), list):
            for group in document['groups'][:32]:
                if isinstance(group, dict) and isinstance(group.get('publications'), list):
                    entries.extend(group['publications'][:MAX_ENTRIES + 1])
                    if len(entries) > MAX_ENTRIES:
                        break
        if (not entries and not any(key in document for key in ('navigation', 'groups', 'publications', 'catalogs'))
                and isinstance(document.get('metadata'), dict) and 'title' in document['metadata']):
            entries = [document]
        if not entries and not any(key in document for key in ('navigation', 'publications', 'groups', 'catalogs')):
            raise OpdsError('JSON响应不是OPDS书目或出版物')
        for row in entries[:MAX_ENTRIES]:
            if not isinstance(row, dict) or not isinstance(row.get('metadata'), dict):
                continue
            metadata = row['metadata']
            links = _json_links(row.get('links'), page_url)
            for img in _json_links(row.get('images'), page_url):
                if img.get('href'):
                    img_link = dict(img)
                    if not img_link.get('rel'):
                        img_link['rel'] = 'cover'
                    links.append(img_link)
            language = _language(metadata.get('language', ''))
            published = _text(metadata.get('published', metadata.get('issued', metadata.get('modified', ''))), 64)
            identifier = metadata.get('identifier', '')
            isbn = _text(metadata.get('isbn', ''), 64)
            if isinstance(identifier, str) and identifier.lower().startswith('urn:isbn:'):
                isbn = identifier[9:][:64]
            item, choices = _item(provider_id, _localized_text(metadata.get('title', ''), 512), identifier,
                                  _names(metadata.get('author', metadata.get('authors', []))), language,
                                  published[:4] if re.match(r'^\d{4}(?:-|$)', published) else '',
                                  _localized_text(metadata.get('description', metadata.get('subtitle', ''))),
                                  _localized_text(metadata.get('rights', metadata.get('license', '')), 1024),
                                  links, page_url, public_acquisition, isbn)
            if item is not None and item.item_id not in options:
                items.append(item)
                options[item.item_id] = choices
    else:
        try:
            root = ET.fromstring(raw, parser=ET.XMLParser(target=_BoundedTreeBuilder()))
        except (ET.ParseError, ValueError, RecursionError) as error:
            raise OpdsError('OPDS XML无效或包含不允许的声明') from error
        if root.tag not in ('{' + ATOM + '}feed', '{' + ATOM + '}entry'):
            raise OpdsError('XML响应不是Atom OPDS书目')
        feed_base = _base(root, page_url)
        feed_links = [_xml_link(row, feed_base) for row in root.findall('{' + ATOM + '}link')[:MAX_LINKS]]
        feed_rights = _element_text(root, '{' + ATOM + '}rights')
        entries = [root] if root.tag.endswith('}entry') else root.findall('{' + ATOM + '}entry')
        for row in entries[:MAX_ENTRIES]:
            try:
                entry_base = feed_base if row is root else _base(row, feed_base)
            except OpdsError:
                warnings.append('忽略了不安全的OPDS条目基地址')
                continue
            links = [_xml_link(link, entry_base) for link in row.findall('{' + ATOM + '}link')[:MAX_LINKS]]
            creators = tuple(dict.fromkeys(_element_text(author, '{' + ATOM + '}name')[:256]
                                          for author in row.findall('{' + ATOM + '}author')[:32]
                                          if _element_text(author, '{' + ATOM + '}name')))
            language = _element_text(row, '{' + DC + '}language') or _element_text(row, '{' + DC11 + '}language')
            issued = (_element_text(row, '{' + DC + '}issued') or _element_text(row, '{' + ATOM + '}published'))
            identifier = _element_text(row, '{' + ATOM + '}id')
            isbn = identifier[9:][:64] if identifier.lower().startswith('urn:isbn:') else ''
            item, choices = _item(provider_id, _element_text(row, '{' + ATOM + '}title'), identifier, creators,
                                  language[:256], issued[:4] if re.match(r'^\d{4}(?:-|$)', issued) else '',
                                  (_element_text(row, '{' + ATOM + '}summary')
                                   or _element_text(row, '{' + ATOM + '}content')),
                                  _element_text(row, '{' + ATOM + '}rights') or feed_rights,
                                  links, page_url, public_acquisition, isbn)
            if item is not None and item.item_id not in options:
                items.append(item)
                options[item.item_id] = choices
    truncated = len(entries) > MAX_ENTRIES or len(items) > limit
    if truncated:
        warnings.append('OPDS结果超过本次显示上限；未自动遍历后续页面')
    next_url = next((link['href'] for link in feed_links if 'next' in _relations(link.get('rel')) and link['href']), '')
    searches = tuple(link for link in feed_links if 'search' in _relations(link.get('rel')))
    page = SearchPage(provider_id=provider_id, items=tuple(items[:limit]), next_cursor=next_url,
                      warnings=tuple(dict.fromkeys(warnings))[:16], truncated=truncated)
    return _Parsed(page, options, searches, tuple(items), len(entries) > MAX_ENTRIES)


def parse_opds(body, page_url, *, provider_id='opds', limit=25, public_acquisition=False):
    """Parse one page. No network or subsequent-page traversal is performed."""
    return _parse(body, page_url, provider_id, limit, public_acquisition).page


def parse_opds2_json(body, page_url, *, provider_id='opds', limit=25, public_acquisition=False):
    """Parse one OPDS 2.0 JSON feed page (application/opds+json)."""
    raw = _body(body)
    stripped = raw.lstrip(b'\xef\xbb\xbf \r\n\t')
    if not stripped.startswith((b'{', b'[')):
        raise OpdsError('响应不是 OPDS 2.0 JSON 文档')
    return _parse(raw, page_url, provider_id, limit, public_acquisition).page


def validate_opds_source(body, page_url, *, provider_id='opds', limit=1, public_acquisition=False):
    """Import-preview validation; an authentication document is not a ready feed."""
    parsed = _parse(body, page_url, provider_id, limit, public_acquisition)
    if parsed.authorization_required:
        raise OpdsAuthorizationRequired('来源只返回认证说明，不能作为已就绪的公开OPDS目录')
    return parsed.page


def parse_opds_options(body, page_url, *, provider_id='opds', item_id='', limit=32, public_acquisition=False):
    """Get options for one publication; a multi-entry feed needs its exact ID."""
    if type(limit) is not int or not 1 <= limit <= MAX_OPTIONS or not isinstance(item_id, str):
        raise OpdsError('OPDS选项范围无效')
    parsed = _parse(body, page_url, provider_id, 50, public_acquisition)
    if item_id:
        return parsed.options.get(item_id, ())[:limit]
    if len(parsed.options) == 1:
        return next(iter(parsed.options.values()))[:limit]
    return ()


parse_opds_details = parse_opds_options


def _template(template, query):
    if not isinstance(template, str) or len(template) > MAX_URL or not template:
        raise OpdsError('OPDS搜索模板无效')
    if not any(value in template for value in ('{?query}', '{&query}', '{query}', '{searchTerms}')):
        raise OpdsError('OPDS搜索模板没有受支持的查询占位符')
    encoded = quote(query, safe='')
    result = template.replace('{?query}', '?query=' + encoded).replace('{&query}', '&query=' + encoded)
    for placeholder in ('{query}', '{searchTerms}'):
        result = result.replace(placeholder, encoded)
    # Defined optional OpenSearch pagination parameters stay within the first page.
    for placeholder, value in (('{count?}', '25'), ('{count}', '25'), ('{startIndex?}', '1'),
                               ('{startIndex}', '1'), ('{startPage?}', '1'), ('{startPage}', '1')):
        result = result.replace(placeholder, value)
    if '{' in result or '}' in result or result == template:
        raise OpdsError('OPDS搜索模板没有受支持的查询占位符')
    return result


def validate_opds_source_config(raw):
    """Canonical inert source settings, shared by import preview and runtime.

    Literal local addresses are valid URL data. Only the guarded transport can
    authorize an actual request; no configuration field grants private access.
    Contact stays within the existing ASCII User-Agent contract and is not an
    arbitrary header or a claim that the contact's owner has been verified.
    """
    allowed = frozenset(('feed_url', 'contact', 'search_template', 'public_acquisition'))
    if not isinstance(raw, Mapping) or len(raw) > len(allowed) or set(raw) - allowed:
        raise OpdsError('OPDS来源配置包含无效字段')
    feed_value = raw.get('feed_url', '')
    feed_url = validate_opds_url(feed_value)
    if urlsplit(feed_value).fragment:
        raise OpdsError('OPDS目录地址不能包含页面片段')
    contact = raw.get('contact', '')
    if (not isinstance(contact, str) or len(contact) > 256
            or any(ord(char) < 33 or ord(char) > 126 for char in contact)):
        raise OpdsError('OPDS客户端联系地址需为256字符以内的ASCII邮箱或公开网页')
    if contact.startswith(('http://', 'https://')):
        contact_url = validate_opds_url(contact)
        if urlsplit(contact).fragment:
            raise OpdsError('OPDS联系网页不能包含页面片段')
        contact = contact_url
        if len(contact) > 256:
            raise OpdsError('OPDS客户端联系地址规范化后超过256字符')
        host = (urlsplit(contact).hostname or '').rstrip('.').lower()
        # This preserves the contact's public-identification rule. It does not
        # grant or deny a network request to feed_url.
        if host in ('localhost', 'localhost.localdomain') or host.endswith(('.localhost', '.local', '.internal')):
            raise OpdsError('请提供真实的联系邮箱或公开网页')
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            if '.' not in host:
                raise OpdsError('请提供真实的联系邮箱或公开网页') from None
        else:
            if not address.is_global:
                raise OpdsError('请提供真实的联系邮箱或公开网页')
    elif contact and not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[^@\s<>:/]+\.[^@\s<>:/]+", contact):
        raise OpdsError('请提供真实的联系邮箱或公开网页')
    search_template = raw.get('search_template', '')
    if not isinstance(search_template, str) or len(search_template) > MAX_URL:
        raise OpdsError('OPDS搜索模板必须为有界文本')
    if search_template:
        try:
            if urlsplit(search_template).fragment:
                raise OpdsError('OPDS搜索模板不能把查询放在页面片段中')
            # A query-only URI template must keep the current feed path when
            # resolving it; a raw "{" would otherwise look like a new path.
            marker = '__opds_query_placeholder__'
            while marker in search_template or marker in feed_url:
                marker += '_'
            protected = search_template.replace('{?query}', '?' + marker)
            search_template = urljoin(feed_url, protected).replace('?' + marker, '{?query}')
        except ValueError as error:
            raise OpdsError('OPDS搜索模板地址无效') from error
        validate_opds_url(_template(search_template, 'opds-validation'), feed_url)
    public_acquisition = raw.get('public_acquisition', False)
    if type(public_acquisition) is not bool:
        raise OpdsError('OPDS公开来源策略无效')
    return dict(feed_url=feed_url, contact=contact, search_template=search_template,
                public_acquisition=public_acquisition)


class OpdsProvider:
    """One explicit page per search/cursor; bounded cache contains metadata only."""

    def __init__(self, fetch=None, *, feed_url, name='OPDS', provider_id='opds', contact='',
                 search_template='', public_acquisition=False):
        config = validate_opds_source_config(dict(feed_url=feed_url, contact=contact,
                                                  search_template=search_template,
                                                  public_acquisition=public_acquisition))
        if not isinstance(provider_id, str) or not _ID.fullmatch(provider_id):
            raise OpdsError('OPDS来源ID无效')
        self.feed_url = config['feed_url']
        self.contact = config['contact']
        self.search_template = config['search_template']
        self.public_acquisition = config['public_acquisition']
        self.info = ProviderInfo(id=provider_id, name=_text(name, 128) or 'OPDS', kind='ebooks',
                                 homepage=self.feed_url,
                                 description='按来源公开的OPDS元数据逐页检索；需要授权的条目不会当作书籍文件')
        self._fetch = fetch or fetch_metadata
        self._lock = threading.RLock()
        self._generation = 0
        self._cache = OrderedDict()
        self._cursors = OrderedDict()

    def _read(self, url, *, deadline, cancel, proxy):
        _check(cancel)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise OpdsError('OPDS元数据操作超时')
        url = validate_opds_url(url, self.feed_url)
        host = (urlsplit(url).hostname or '').lower()
        if (host == 'gutenberg.org' or host.endswith('.gutenberg.org')) and not self.contact:
            raise OpdsError('该来源要求真实客户端联系地址，请先在来源配置中填写')
        kwargs = dict(cancel=cancel, timeout=remaining, max_bytes=MAX_METADATA_BYTES, proxy=proxy)
        if self.contact:
            kwargs['user_agent'] = 'COZONE/0.28.0 (+' + self.contact + ')'
        try:
            response = self._fetch(url, **kwargs)
        except TypeError as error:
            if self.contact and 'user_agent' in str(error):
                raise OpdsError('传输层不支持来源要求的客户端联系标识，未发送匿名替代请求') from error
            raise
        _check(cancel)
        if time.monotonic() > deadline:
            raise OpdsError('OPDS元数据操作超时')
        if getattr(response, 'status', None) in (401, 403):
            raise OpdsAuthorizationRequired('该OPDS来源需要授权；未尝试登录')
        final_url = validate_opds_url(response.url, url)
        raw = _body(response.body)
        content_type = _mime(response.content_type)
        if content_type in _AUTH_MIMES:
            raise OpdsAuthorizationRequired('该来源返回OPDS认证说明；未尝试登录')
        return final_url, raw

    @staticmethod
    def _deadline(timeout):
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or not 0 < timeout <= 120):
            raise OpdsError('OPDS超时范围无效')
        return time.monotonic() + timeout

    def _search_url(self, links, query, base, *, deadline, cancel, proxy):
        for link in links:
            href = link.get('href', '')
            mime = _mime(link.get('type'))
            if not href:
                continue
            if '{' in href:
                try:
                    return validate_opds_url(_template(href, query), base)
                except OpdsError:
                    continue
            if mime == 'application/opensearchdescription+xml':
                osd_url, raw = self._read(href, deadline=deadline, cancel=cancel, proxy=proxy)
                try:
                    root = ET.fromstring(raw, parser=ET.XMLParser(target=_BoundedTreeBuilder()))
                except (ValueError, ET.ParseError, RecursionError) as error:
                    raise OpdsError('OPDS搜索说明无效') from error
                if root.tag not in ('{http://a9.com/-/spec/opensearch/1.1/}OpenSearchDescription',
                                    '{http://a9.com/-/spec/opensearch/1.0/}OpenSearchDescription'):
                    raise OpdsError('来源未返回OpenSearch说明')
                for row in list(root)[:64]:
                    if row.tag.rpartition('}')[2] != 'Url' or _mime(row.get('type')) not in _METADATA_MIMES:
                        continue
                    try:
                        return validate_opds_url(_template(row.get('template', ''), query), osd_url)
                    except OpdsError:
                        continue
        return ''

    def search(self, query, *, cursor='', limit=25, cancel=None, timeout=25, proxy=None):
        if not isinstance(query, str) or len(query) > 512 or any(ord(char) < 32 for char in query):
            raise OpdsError('OPDS搜索词无效')
        if not isinstance(cursor, str) or type(limit) is not int or not 1 <= limit <= 50:
            raise OpdsError('OPDS分页范围无效')
        query = query.strip()
        deadline = self._deadline(timeout)
        with self._lock:
            cursor_state = self._cursors.get(cursor)
            if cursor and (cursor_state is None or cursor_state[0] != query):
                raise OpdsError('分页地址不是来源本轮提供的下一页')
            self._generation += 1
            generation = self._generation
        url = cursor or (validate_opds_url(_template(self.search_template, query), self.feed_url)
                         if query and self.search_template else self.feed_url)
        final_url, raw = self._read(url, deadline=deadline, cancel=cancel, proxy=proxy)
        parsed = _parse(raw, final_url, self.info.id, limit, self.public_acquisition)
        filtered = bool(cursor_state[1]) if cursor else False
        if query and not cursor and not self.search_template:
            search_url = self._search_url(parsed.search_links, query, final_url,
                                           deadline=deadline, cancel=cancel, proxy=proxy)
            if search_url:
                final_url, raw = self._read(search_url, deadline=deadline, cancel=cancel, proxy=proxy)
                parsed = _parse(raw, final_url, self.info.id, limit, self.public_acquisition)
            else:
                filtered = True
        if query and filtered:
            words = query.casefold().split()
            matches = tuple(item for item in parsed.all_items if all(
                word in ' '.join((item.title, *item.creators, item.isbn, item.language)).casefold() for word in words))
        else:
            matches = parsed.all_items
        truncated = parsed.budget_truncated or len(matches) > limit
        warnings = tuple(row for row in parsed.page.warnings if not row.startswith('OPDS结果超过本次显示上限'))
        if truncated:
            warnings += ('OPDS结果超过本次显示上限；未自动遍历后续页面',)
        if filtered:
            warnings += ('来源未提供可直接查询的接口；仅筛选当前页，未声称全库搜索',)
        page = SearchPage(provider_id=self.info.id, items=matches[:limit], next_cursor=parsed.page.next_cursor,
                          warnings=warnings, truncated=truncated)
        _check(cancel)
        with self._lock:
            if generation != self._generation:
                raise MediaCancelled('OPDS旧搜索已取消')
            for item in page.items:
                self._cache[item.item_id] = (item.source_url, parsed.options[item.item_id])
                self._cache.move_to_end(item.item_id)
            while len(self._cache) > MAX_CACHE:
                self._cache.popitem(last=False)
            if page.next_cursor:
                self._cursors[page.next_cursor] = (query, filtered)
                self._cursors.move_to_end(page.next_cursor)
                while len(self._cursors) > 64:
                    self._cursors.popitem(last=False)
        return page

    def detail(self, item, *, cancel=None, timeout=25, proxy=None):
        if (not isinstance(item, CatalogItem) or item.kind != 'ebooks' or item.provider_id != self.info.id
                or item.redacted):
            raise OpdsError('书目与OPDS来源不匹配')
        _check(cancel)
        with self._lock:
            cached = self._cache.get(item.item_id)
            if cached is not None:
                if cached[0] != item.source_url:
                    raise OpdsError('书目地址与当前来源快照不一致，请重新搜索')
                return cached[1]
        deadline = self._deadline(timeout)
        final_url, raw = self._read(item.source_url, deadline=deadline, cancel=cancel, proxy=proxy)
        result = parse_opds_options(raw, final_url, provider_id=self.info.id, item_id=item.item_id,
                                    public_acquisition=self.public_acquisition)
        _check(cancel)
        return result
