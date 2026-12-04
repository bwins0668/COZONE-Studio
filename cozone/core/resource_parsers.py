"""Bounded, offline parsing of resource search responses; never runs scripts."""
from __future__ import annotations

import html
from html.parser import HTMLParser
import json
import math
import re
import time
from urllib.parse import quote, urljoin, urlsplit
import xml.etree.ElementTree as ET

from .resource_models import MAX_DOWNLOAD_MAGNET, MAX_PER_SOURCE, ResourceHit, ResourceSource, SearchPage
from .torrent_meta import btih_hex, merge_magnet_endpoints, parse_magnet

_MAX_TEXT = 4 * 1024 * 1024
_MAX_NODES = 40000
_MAX_TOKENS = 120000
_MAX_DEPTH = 256
_MAX_PENDING = 32768
_FEED_CHARS = 8192
_MAX_PARSE_SECONDS = 5.0
_HASH = re.compile(r'^[0-9a-fA-F]{40}$')
_SIZE = re.compile(r'(?<![\w.])(\d+(?:\.\d+)?)\s*(bytes?|[KMGTPE](?:i?B))(?!\w)', re.I)
_DATE = re.compile(r'(?<!\d)(?:19|20)\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?(?!\d)')
_HASH_LABEL = re.compile(
    r'(?:info[ -]?hash|hash|哈希|信息哈希)\s*[:：]\s*([a-fA-F0-9]{40}|[A-Za-z2-7]{32})(?![a-zA-Z0-9])',
    re.I,
)
_MAGNET_TEXT = re.compile(r'magnet:\?[^\s<>"\'`\u3000\uff0c\u3002\uff1b\uff09\u3011]+', re.I)
_URL_HASH_SEG = re.compile(r'^([0-9a-fA-F]{40})(?:\.html?)?$', re.I)
_HARD_CHALLENGE_VALUE = re.compile(r'captcha|recaptcha|hcaptcha|turnstile|cloudflare|challenge', re.I)
_SOFT_LOGIN_VALUE = re.compile(r'login|signin|登录|验证', re.I)
_CHALLENGE_VALUE = re.compile(r'captcha|recaptcha|hcaptcha|turnstile|cloudflare|challenge|login|signin|登录|验证', re.I)
_BOILERPLATE_TAGS = frozenset(('script', 'style', 'template', 'noscript', 'nav', 'header', 'aside', 'footer'))
_MAGNET_ATTRS = ('data-clipboard-text', 'data-magnet', 'data-url', 'data-link', 'data-href')
_EXCLUDED = re.compile(r'(?:^|[\s_-])(?:ad|ads|advert|advertisement|sponsor|navigation|nav|footer|related|recommend|广告|推荐)(?:$|[\s_-])', re.I)
_VOID = frozenset(('area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'))
_HEADINGS = ('h1', 'h2', 'h3', 'h4', 'h5', 'h6')
_P_BLOCKS = frozenset(('address', 'article', 'aside', 'blockquote', 'div', 'dl', 'fieldset', 'footer', 'form',
                       'header', 'hgroup', 'hr', 'main', 'menu', 'nav', 'ol', 'p', 'pre', 'section', 'table', 'ul',
                       *_HEADINGS))


class _ParseLimit(ValueError):
    pass


class _Control:
    """Cooperative checks plus an aggregate ceiling for the page's two HTML passes.

    The first pass detects challenges anywhere in the document. The second pass
    collects the source's result fragments. Both share one deadline/cancellation
    control; each pass also has its own whole-document budget, never one per row.
    These checks do not claim to interrupt a single stdlib lexical/JSON operation.
    """
    def __init__(self, stop=None, deadline=None):
        now = time.monotonic()
        if deadline is not None and (isinstance(deadline, bool) or not isinstance(deadline, (int, float))
                                     or not math.isfinite(deadline)):
            raise ValueError('解析时限无效')
        self.stop = stop
        self.deadline = min(float(deadline), now + _MAX_PARSE_SECONDS) if deadline is not None else now + _MAX_PARSE_SECONDS
        self.characters = self.nodes = self.tokens = 0
        self.check()

    def check(self):
        if self.stop is not None and (self.stop() if callable(self.stop) else self.stop.is_set()):
            from .resource_transport import ResourceCancelled
            raise ResourceCancelled('资源解析已取消')
        if time.monotonic() >= self.deadline:
            from .resource_transport import ResourceFetchError
            raise ResourceFetchError('资源解析超过总时限')


class _Budget:
    def __init__(self, control):
        self.control = control
        self.characters = self.nodes = self.tokens = self.data = 0

    def reserve_text(self, text):
        self.control.check()
        self.characters += len(text)
        self.control.characters += len(text)
        if self.characters > _MAX_TEXT or self.control.characters > 2 * _MAX_TEXT:
            raise _ParseLimit('HTML/JSON累计文本超过上限')

    def token(self, *, node=False):
        self.control.check()
        self.tokens += 1
        self.control.tokens += 1
        if self.tokens > _MAX_TOKENS or self.control.tokens > 2 * _MAX_TOKENS:
            raise _ParseLimit('HTML/JSON累计token超过上限')
        if node:
            self.nodes += 1
            self.control.nodes += 1
            if self.nodes > _MAX_NODES or self.control.nodes > 2 * _MAX_NODES:
                raise _ParseLimit('HTML/JSON累计节点超过上限')

    def text_data(self, value):
        self.data += len(value)
        if self.data > _MAX_TEXT:
            raise _ParseLimit('HTML累计正文超过上限')


def _json_structure(text, budget):
    """Bound containers/tokens before json.loads can allocate an oversized tree."""
    quoted = escaped = primitive = False
    depth = 0
    for index, char in enumerate(text):
        if not index % 1024:
            budget.control.check()
        if quoted:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == '"':
                quoted = False
            continue
        if char == '"':
            primitive = False
            quoted = True
            budget.token(node=True)
        elif char in '[{':
            primitive = False
            budget.token(node=True)
            depth += 1
            if depth > _MAX_DEPTH:
                raise _ParseLimit('JSON嵌套超过上限')
        elif char in ']}':
            primitive = False
            budget.token()
            depth -= 1
        elif char in ',:':
            primitive = False
            budget.token()
        elif char.isspace():
            primitive = False
        elif not primitive:
            # Include scalar values, not just their surrounding containers.
            # json.loads remains responsible for validating their spelling.
            primitive = True
            budget.token(node=True)
    budget.control.check()


def _magnet(value: object, *, hash_field: bool = False) -> str:
    if not isinstance(value, str):
        return ''
    value = html.unescape(value).strip()
    if hash_field:
        hex_hash = btih_hex(value)
        if hex_hash:
            return 'magnet:?xt=urn:btih:' + hex_hash if hex_hash != '0' * 40 else ''
    if value.lower().startswith('magnet:?') and len(value) <= 65536:
        try:
            if parse_magnet(value).ident:
                return value
        except (ValueError, TypeError):
            pass
    return ''


def _extract_magnets(value: object) -> list[str]:
    if not isinstance(value, str) or 'magnet:?' not in value.lower():
        return []
    unescaped = html.unescape(value)
    stripped = unescaped.strip()
    if (stripped.lower().startswith('magnet:?') and '\n' not in stripped and '\r' not in stripped
            and stripped.lower().count('magnet:?') == 1):
        direct = _magnet(stripped)
        if direct:
            return [direct]
    found = []
    for match in _MAGNET_TEXT.finditer(unescaped):
        candidate = _magnet(match.group(0).rstrip('.,;'))
        if candidate:
            found.append(candidate)
    return found


def _url_infohash_magnet(urls) -> str:
    for raw in urls:
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            parts = urlsplit(html.unescape(raw.strip()))
        except ValueError:
            continue
        if parts.scheme and parts.scheme.lower() not in ('http', 'https'):
            continue
        for segment in parts.path.split('/'):
            match = _URL_HASH_SEG.fullmatch(segment)
            if match:
                magnet = _magnet(match.group(1), hash_field=True)
                if magnet:
                    return magnet
    return ''


def _url(base: str, value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        return ''
    joined = urljoin(base, html.unescape(value.strip()))
    try:
        parts = urlsplit(joined)
        if parts.scheme.lower() in ('http', 'https') and parts.hostname and not parts.username and not parts.password:
            return joined
    except ValueError:
        pass
    return ''


def _size(value: object) -> tuple[int | None, str]:
    if isinstance(value, bool) or value is None:
        return None, ''
    if isinstance(value, int):
        return (value, str(value)) if 0 <= value <= 2**63 - 1 else (None, str(value))
    if not isinstance(value, str):
        return None, ''
    raw = value.strip()[:128]
    if raw.isdecimal() and len(raw) <= 19:
        number = int(raw)
        return (number if number <= 2**63 - 1 else None), raw
    match = _SIZE.search(raw)
    if not match:
        return None, raw
    units = match.group(2).upper()
    power = 'KMGTPE'.find(units[0]) + 1 if units[0] in 'KMGTPE' else 0
    number = float(match.group(1)) * (1024 ** power)
    return (int(number) if number <= 2**63 - 1 else None), match.group(0)


def _path(obj: object, path: str):
    if not path or len(path) > 1024:
        return None
    parts = path.split('.')
    if len(parts) > 32 or any(not p or len(p) > 128 for p in parts):
        return None
    for part in parts:
        if isinstance(obj, dict):
            obj = obj.get(part)
        elif isinstance(obj, list) and part.isdecimal() and len(part) < 8:
            index = int(part)
            obj = obj[index] if index < len(obj) else None
        else:
            return None
    return obj


def _json_page(source: ResourceSource, text: str, page: int, url: str, control: _Control) -> SearchPage:
    mapping = source.api
    if mapping is None:
        return SearchPage(source.id, page=page, error='API字段映射未知')
    try:
        budget = _Budget(control)
        budget.reserve_text(text)
        _json_structure(text, budget)
        root = json.loads(text)
        control.check()
    except _ParseLimit as exc:
        return SearchPage(source.id, page=page, error='JSON解析资源超限：' + str(exc))
    except (ValueError, RecursionError):
        return SearchPage(source.id, page=page, error='JSON无效或嵌套过深')
    if mapping.code_field:
        code = _path(root, mapping.code_field)
        if code is None:
            return SearchPage(source.id, page=page, error='API状态字段缺失')
        if str(code) != mapping.success_value:
            return SearchPage(source.id, page=page, error='API返回非成功状态')
    # The explicit [] mapping names a top-level JSON array. Other field paths
    # retain their existing bounded dictionary/list traversal semantics.
    rows = root if mapping.list_path == '[]' else _path(root, mapping.list_path)
    if not isinstance(rows, list):
        return SearchPage(source.id, page=page, error='API列表路径缺失或非数组')
    warnings = []
    hits = []
    for item in rows[:MAX_PER_SOURCE]:
        control.check()
        if not isinstance(item, dict):
            warnings.append('部分API条目不是对象')
            continue
        title = _path(item, mapping.title_field)
        if not isinstance(title, (str, int)) or isinstance(title, bool) or not str(title).strip():
            warnings.append('部分API条目缺少标题')
            continue
        raw_hash = _path(item, mapping.hash_field)
        if isinstance(raw_hash, str) and raw_hash.strip() == '0' * 40:
            # Public APIs use this sentinel for an empty result; it is not an
            # authenticated torrent identity or a downloadable search hit.
            continue
        magnet = _magnet(raw_hash, hash_field=True)
        size, raw_size = _size(_path(item, mapping.size_field))
        date = _path(item, mapping.date_field)
        ident = _path(item, mapping.id_field) if mapping.id_field else None
        detail = ''
        if ident is not None and isinstance(ident, (str, int)) and not isinstance(ident, bool) and mapping.detail_url_template:
            detail = _url(url, mapping.detail_url_template.replace('{id}', quote(str(ident), safe='')))
        if not magnet:
            warnings.append('部分API条目缺少有效hash')
        hits.append(ResourceHit(source.id, str(title).strip()[:16384], magnet, detail, size,
                                str(date)[:16384] if isinstance(date, (str, int)) and not isinstance(date, bool) else '',
                                source.name, raw_size, (source.name,)))
    if len(rows) > MAX_PER_SOURCE:
        warnings.append('API条目超出限制，结果不完整')
    raw_total = _path(root, mapping.total_field) if mapping.total_field else None
    total = None
    if type(raw_total) is int and 0 <= raw_total <= 2**63-1:
        total = raw_total
    elif isinstance(raw_total, str) and raw_total.isdecimal() and len(raw_total) <= 19 and int(raw_total) <= 2**63-1:
        total = int(raw_total)
    if total is None:
        warnings.append('总数及是否有下一页未知')
    control.check()
    return SearchPage(source.id, tuple(hits), page, total is not None and page * mapping.page_size < total,
                      total, warnings=tuple(dict.fromkeys(warnings)))


class _Fragment(HTMLParser):
    def __init__(self, budget, *, collect=True, division=''):
        super().__init__(convert_charrefs=True)
        self.budget = budget
        self.collect = collect
        self.division = division
        self.divisions = []
        self.absolute_offset = 0
        self.hidden = 0
        self.boilerplate = 0
        self.stack = []
        self.open_tags = {}
        self.excluded_roots = []
        self.texts = []
        self.anchors = []
        self.anchor = None
        self.hashes = []
        self.magnets = []
        self.canonical_urls = []
        self.heading = []
        self.in_heading = 0
        self.blocked = False
        self.soft_blocked = False
        self.adjacent_data = False

    def updatepos(self, i, j):
        # HTMLParser invokes callbacks before advancing each original token.
        # Track source characters, never the length of unescaped callback data.
        self.absolute_offset += j - i
        return super().updatepos(i, j)

    def _last_open(self, tags):
        return max((self.open_tags[tag][-1] for tag in tags if tag in self.open_tags), default=-1)

    def _close_index(self, index):
        _, self.hidden, self.in_heading, self.anchor, _, self.boilerplate = self.stack[index]
        # Each opened entry is removed once, including malformed ancestor
        # closures. Missing end tags perform only a dictionary lookup.
        while len(self.stack) > index:
            entry = self.stack.pop()
            closed = entry[0]
            if entry[4]:
                self.excluded_roots.pop()
            opened = self.open_tags[closed]
            opened.pop()
            if not opened:
                del self.open_tags[closed]

    def _implicit_close(self, tag):
        # Common valid omitted end tags must not turn a flat list/table into
        # 1000 nested nodes. Scope boundaries keep nested lists/tables intact.
        targets = boundaries = ()
        if tag == 'li':
            targets, boundaries = ('li',), ('ul', 'ol', 'menu')
        elif tag in ('dt', 'dd'):
            targets, boundaries = ('dt', 'dd'), ('dl',)
        elif tag == 'tr':
            targets, boundaries = ('tr',), ('table', 'thead', 'tbody', 'tfoot')
        elif tag in ('td', 'th'):
            targets, boundaries = ('td', 'th'), ('tr', 'table')
        elif tag == 'option':
            targets, boundaries = ('option',), ('select', 'datalist', 'optgroup')
        elif tag in _HEADINGS:
            targets, boundaries = _HEADINGS, ('table', 'td', 'th', 'template')
        if targets:
            index = self._last_open(targets)
            if (index > self._last_open(boundaries)
                    and (not self.excluded_roots or index >= self.excluded_roots[-1])):
                self._close_index(index)
        if tag in _P_BLOCKS:
            index = self._last_open(('p',))
            if (index > self._last_open(('table', 'td', 'th', 'template'))
                    and (not self.excluded_roots or index >= self.excluded_roots[-1])):
                self._close_index(index)

    def feed_bounded(self, text):
        self.budget.reserve_text(text)
        for offset in range(0, len(text), _FEED_CHARS):
            self.budget.control.check()
            self.feed(text[offset:offset + _FEED_CHARS])
            # HTMLParser retains incomplete tokens across feed calls. Only an
            # ignored script/style body may discard its old prefix: keeping a
            # bounded suffix still permits its closing tag across chunk edges.
            if len(self.rawdata) > _MAX_PENDING:
                if self.cdata_elem in ('script', 'style'):
                    discarded = len(self.rawdata) - _MAX_PENDING
                    self.updatepos(0, discarded)
                    self.rawdata = self.rawdata[discarded:]
                else:
                    raise _ParseLimit('HTML未完成token超过上限')
        self.budget.control.check()
        self.close()
        self.budget.control.check()

    def handle_starttag(self, tag, attrs):
        self.adjacent_data = False
        self.budget.token(node=True)
        if len(self.get_starttag_text() or '') > _MAX_PENDING:
            raise _ParseLimit('HTML标签超过上限')
        tag = tag.lower()
        self._implicit_close(tag)
        attrs = dict(attrs)
        excluded = tag in ('script', 'style', 'template', 'noscript', 'nav', 'aside', 'footer') or any(
            _EXCLUDED.search(attrs.get(key) or '') for key in ('class', 'id', 'role'))
        is_boilerplate = tag in _BOILERPLATE_TAGS
        if (not self.hidden and not excluded and not self.boilerplate and not is_boilerplate
                and tag in ('input', 'form', 'iframe', 'div')):
            if any(_HARD_CHALLENGE_VALUE.search(attrs.get(key) or '')
                   for key in ('id', 'class', 'name', 'src', 'action')):
                self.blocked = True
            elif ((tag == 'input' and (attrs.get('type') or '').lower() == 'password')
                  or any(_SOFT_LOGIN_VALUE.search(attrs.get(key) or '')
                         for key in ('id', 'class', 'name', 'src', 'action'))):
                self.soft_blocked = True
        if tag not in _VOID:
            if len(self.stack) >= _MAX_DEPTH:
                raise _ParseLimit('HTML嵌套超过上限')
            self.open_tags.setdefault(tag, []).append(len(self.stack))
            if excluded:
                self.excluded_roots.append(len(self.stack))
            self.stack.append((tag, self.hidden, self.in_heading, self.anchor, bool(excluded), self.boilerplate))
            self.hidden += bool(excluded)
            self.boilerplate += bool(is_boilerplate)
        # Catalog divisions are literal original start-tag prefixes, including
        # partial prefixes such as '<li' or '<article class="'. A raw split can
        # detach a fake marker from its script/nav/related parent. Only a real
        # visible start tag may start a result; retain its original spelling.
        if (self.division and not self.hidden and not excluded
                and len(self.divisions) < MAX_PER_SOURCE + 1
                and (self.get_starttag_text() or '').startswith(self.division)):
            self.divisions.append(self.absolute_offset)
        if not self.collect or self.hidden or excluded:
            return
        for key in ('data-hash', 'data-infohash', 'data-info-hash'):
            if key in attrs:
                self.hashes.append(attrs[key] or '')
        for key in _MAGNET_ATTRS:
            val = attrs.get(key)
            if val and 'magnet:?' in val.lower():
                self.magnets.append(val)
        if tag == 'input':
            val = attrs.get('value')
            if val and 'magnet:?' in val.lower():
                self.magnets.append(val)
        if tag == 'link' and 'canonical' in (attrs.get('rel') or '').lower().split():
            href = attrs.get('href')
            if href:
                self.canonical_urls.append(href)
        if tag in ('h1', 'h2', 'h3', 'title'):
            self.in_heading += 1
        if tag == 'a':
            self.anchor = [attrs.get('href', '') or '', [], attrs.get('title', '') or '']
            self.anchors.append(self.anchor)

    def handle_endtag(self, tag):
        self.adjacent_data = False
        self.budget.token()
        tag = tag.lower()
        indices = self.open_tags.get(tag)
        if not indices:
            return
        index = indices[-1]
        self._close_index(index)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag.lower() not in _VOID:
            self.handle_endtag(tag)

    def handle_data(self, data):
        self.budget.token()
        self.budget.text_data(data)
        if self.collect and not self.hidden:
            # feed chunk boundaries are not HTML text boundaries. Share each
            # contiguous run between content/heading/anchor lists so joining
            # chunks preserves words without repeated string concatenation.
            if self.adjacent_data:
                self.texts[-1].append(data)
                return
            run = [data]
            self.texts.append(run)
            if self.in_heading:
                self.heading.append(run)
            if self.anchor is not None:
                self.anchor[1].append(run)
            self.adjacent_data = True

    def handle_comment(self, data):
        self.adjacent_data = False
        self.budget.token()

    def handle_decl(self, decl):
        self.adjacent_data = False
        self.budget.token()

    def handle_pi(self, data):
        self.adjacent_data = False
        self.budget.token()

    def unknown_decl(self, data):
        self.adjacent_data = False
        self.budget.token()


def _normalized(runs):
    return ' '.join(' '.join(''.join(run) for run in runs).split())


def _fragment_hit(source: ResourceSource, fragment: str, base: str, *, budget, detail: bool = False, parsed=None):
    if parsed is None:
        parsed = _Fragment(budget)
        parsed.feed_bounded(fragment)
    budget.control.check()
    content = _normalized(parsed.texts)
    anchors = [(href, _normalized(parts) or title) for href, parts, title in parsed.anchors]
    magnet = next((m for href, _ in anchors if (m := _magnet(href))), '')
    if not magnet:
        magnet = next((m for raw in parsed.magnets for m in _extract_magnets(raw)), '')
    if not magnet:
        magnet = next((m for h in parsed.hashes if (m := _magnet(h, hash_field=True))), '')
    if not magnet:
        magnet = next((m for m in _extract_magnets(content)), '')
    if not magnet:
        match = _HASH_LABEL.search(content)
        magnet = _magnet(match.group(1), hash_field=True) if match else ''
    links = [(link, label) for href, label in anchors if (link := _url(base, href))]
    heading = _normalized(parsed.heading)
    candidates = [(link, label) for link, label in links if label and label.lower() not in ('download', '磁力链接', '下载', '详情', 'detail')]
    title = (heading if detail and heading else (candidates[0][1] if candidates else heading)).strip()
    if not title:
        return None
    detail_url = (base if detail and _url('', base) else (candidates[0][0] if candidates else (links[0][0] if links else '')))
    size, raw_size = _size(content)
    date = _DATE.search(content)
    return ResourceHit(source.id, title[:16384], magnet, detail_url, size,
                       date.group(0) if date else '', source.name, raw_size, (source.name,))


_TORRENT_HASH_URL = re.compile(r'/([0-9a-fA-F]{40})\.torrent(?:[?#]|$)', re.I)
_XML_DANGEROUS = re.compile(r'<!(?:DOCTYPE|ENTITY)\b', re.I)


def _xml_local_tag(tag: str) -> str:
    if not isinstance(tag, str):
        return ''
    return tag.rsplit('}', 1)[-1].lower() if '}' in tag else tag.lower()


def _parse_int_size(val: str) -> int | None:
    s = (val or '').strip()
    if s.isdigit():
        n = int(s)
        if 0 <= n <= 2**63 - 1:
            return n
    return None


def _xml_rss_page(source: ResourceSource, text: str, page: int, url: str, control: _Control) -> SearchPage:
    """Bounded parser for Torznab XML (Prowlarr/Jackett) and standard BT/Anime RSS (Mikan/DMHY/AcgnX)."""
    control.check()
    if _XML_DANGEROUS.search(text[:4096]):
        return SearchPage(source.id, page=page, error='XML包含不安全的DOCTYPE/ENTITY声明，已拒绝解析')
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return SearchPage(source.id, page=page, error='XML/RSS响应无效或损坏')

    base = url or source.search_url
    hits: list[ResourceHit] = []
    warnings: list[str] = []
    node_count = 0

    for elem in root.iter():
        node_count += 1
        if node_count > _MAX_NODES:
            return SearchPage(source.id, page=page, error='XML节点数量超过上限')
        if not node_count % 256:
            control.check()
        if _xml_local_tag(elem.tag) != 'item':
            continue
        if len(hits) >= MAX_PER_SOURCE:
            warnings.append('结果超出条目限制')
            break

        title = ''
        link = ''
        guid = ''
        pub_date = ''
        desc = ''
        enclosure_url = ''
        size_bytes: int | None = None
        raw_size = ''
        magnet = ''
        infohash = ''
        seeders = ''

        for child in elem:
            ctag = _xml_local_tag(child.tag)
            ctext = (child.text or '').strip()
            if ctag == 'title' and not title:
                title = html.unescape(ctext)
            elif ctag == 'link' and not link:
                link = ctext
            elif ctag == 'guid' and not guid:
                guid = ctext
            elif ctag in ('pubdate', 'updated', 'published') and not pub_date:
                pub_date = ctext
            elif ctag == 'description' and not desc:
                desc = html.unescape(ctext)
            elif ctag == 'size' and size_bytes is None:
                size_bytes = _parse_int_size(ctext)
                if size_bytes is None and ctext:
                    size_bytes, raw_size = _size(ctext)
            elif ctag == 'enclosure':
                eurl = (child.attrib.get('url') or '').strip()
                if eurl and not enclosure_url:
                    enclosure_url = eurl
                elen = (child.attrib.get('length') or '').strip()
                if elen and size_bytes is None:
                    size_bytes = _parse_int_size(elen)
            elif ctag == 'attr':
                aname = (child.attrib.get('name') or '').strip().lower()
                aval = (child.attrib.get('value') or '').strip()
                if aname == 'magneturl' and aval and not magnet:
                    magnet = _magnet(aval)
                elif aname == 'infohash' and aval and not infohash:
                    infohash = aval
                elif aname == 'size' and aval and size_bytes is None:
                    size_bytes = _parse_int_size(aval)
                elif aname == 'seeders' and aval and not seeders:
                    seeders = aval

        if not title:
            continue

        # Resolve magnet priority: torznab magneturl -> enclosure magnet -> link/guid magnet -> infohash -> torrent URL hash -> desc
        for cand in (magnet, enclosure_url, link, guid):
            if cand:
                m = _magnet(cand)
                if m:
                    magnet = m
                    break
        if not magnet and infohash:
            magnet = _magnet(infohash, hash_field=True)
        if not magnet:
            for cand_u in (enclosure_url, link, guid):
                hm = _TORRENT_HASH_URL.search(cand_u or '')
                if hm:
                    magnet = _magnet(hm.group(1), hash_field=True)
                    break
        if not magnet and desc:
            found_m = _extract_magnets(desc)
            if found_m:
                magnet = found_m[0]

        detail_url = ''
        for cand_d in (link, guid, enclosure_url):
            if cand_d and cand_d.startswith(('http://', 'https://')):
                detail_url = _url(base, cand_d)
                if detail_url:
                    break

        if size_bytes is None and desc:
            size_bytes, raw_size = _size(desc)
        if seeders and not raw_size:
            raw_size = f'S:{seeders}'
        date_m = _DATE.search(pub_date)
        date_out = date_m.group(0) if date_m else pub_date[:32]

        hits.append(
            ResourceHit(
                source.id,
                title[:16384],
                magnet,
                detail_url,
                size_bytes,
                date_out,
                source.name,
                raw_size,
                (source.name,),
            )
        )

    control.check()
    if any(not h.magnet for h in hits):
        warnings.append('部分 RSS/Torznab 结果不含直接磁链或 infohash')
    return SearchPage(source.id, tuple(hits), page, has_more=False, warnings=tuple(dict.fromkeys(warnings)))


def parse_page(source: ResourceSource, text: str, page: int = 1, url: str = '', *, stop=None, deadline=None) -> SearchPage:
    control = _Control(stop, deadline)
    if type(page) is not int or page < 1:
        raise ValueError('invalid page')
    if not isinstance(text, str) or len(text) > _MAX_TEXT:
        return SearchPage(source.id, page=page, error='响应过大或不是文本')
    if source.is_api:
        return _json_page(source, text, page, url, control)
    stripped = text.lstrip('\ufeff \t\r\n')
    if source.division in ('__torznab__', '__rss__') or stripped.startswith(('<?xml', '<rss', '<feed')):
        return _xml_rss_page(source, text, page, url, control)
    try:
        guard = _Fragment(_Budget(control), collect=False, division=source.division)
        guard.feed_bounded(text)
    except _ParseLimit as exc:
        return SearchPage(source.id, page=page, error='HTML解析资源超限：' + str(exc))
    except (ValueError, RecursionError):
        return SearchPage(source.id, page=page, error='HTML无效或损坏')
    if guard.blocked:
        return SearchPage(source.id, page=page, error='页面需要登录或人机验证，结果未知')
    warnings = []
    if source.browser_required:
        warnings.append('浏览器源：仅解析已取得HTML，未验证HTTP兼容')
    if not source.division:
        if guard.soft_blocked:
            return SearchPage(source.id, page=page, error='页面需要登录或人机验证，结果未知')
        return SearchPage(source.id, page=page, warnings=tuple(warnings + ['结果分割规则未知']))
    starts = guard.divisions
    control.check()
    if not starts:
        if guard.soft_blocked:
            return SearchPage(source.id, page=page, error='页面需要登录或人机验证，结果未知')
        return SearchPage(source.id, page=page, warnings=tuple(warnings + ['未匹配结果分割规则；页面结构或结果未知']))
    hits = []
    budget = _Budget(control)
    for index, start in enumerate(starts[:MAX_PER_SOURCE]):
        control.check()
        end = starts[index + 1] if index + 1 < len(starts) else len(text)
        try:
            hit = _fragment_hit(source, text[start:end], url or source.search_url, budget=budget)
        except _ParseLimit as exc:
            return SearchPage(source.id, page=page, error='HTML解析资源超限：' + str(exc))
        except (ValueError, RecursionError):
            warnings.append('部分HTML节点超限或损坏')
            continue
        if hit:
            hits.append(hit)
        else:
            warnings.append('部分结果缺少标题')
    if not hits and guard.soft_blocked:
        return SearchPage(source.id, page=page, error='页面需要登录或人机验证，结果未知')
    if len(starts) > MAX_PER_SOURCE:
        warnings.append('结果超出条目限制')
    marker = source.next_page
    has_more = False
    if marker and marker != '只有一页':
        has_more = marker in text or html.unescape(marker) in html.unescape(text)
        if not has_more:
            warnings.append('未找到下一页标记；分页状态未知')
    elif not marker:
        warnings.append('分页规则未知')
    if any(not hit.magnet for hit in hits):
        warnings.append('部分结果需要解析详情或缺少有效hash')
    control.check()
    return SearchPage(source.id, tuple(hits), page, has_more, warnings=tuple(dict.fromkeys(warnings)))


def parse_detail(source: ResourceSource, text: str, url: str = '', *, stop=None, deadline=None) -> tuple[ResourceHit, ...]:
    """Return distinct evidenced magnets, not an implicit download selection.

    Navigation, advertising and related sections are ignored. Metadata common
    to a multi-magnet page cannot safely be attributed to any one candidate.
    """
    control = _Control(stop, deadline)
    if not isinstance(text, str) or len(text) > _MAX_TEXT:
        return ()
    if source.is_api:
        return _json_page(source, text, 1, url, control).hits
    try:
        budget = _Budget(control)
        parsed = _Fragment(budget)
        parsed.feed_bounded(text)
        if parsed.blocked:
            return ()
        base = _fragment_hit(source, text, url or source.search_url, budget=budget, detail=True, parsed=parsed)
    except _ParseLimit as exc:
        from .resource_transport import ResourceFetchError
        raise ResourceFetchError('详情解析资源超限：' + str(exc)) from exc
    except (ValueError, RecursionError):
        return ()
    if not base:
        return ()
    candidates = []
    for href, parts, title in parsed.anchors:
        control.check()
        magnet = _magnet(href)
        if magnet:
            label = _normalized(parts) or title.strip()
            if label.lower() in ('磁力链接', '磁力', '下载', 'download', 'magnet', '详情', 'detail'):
                label = ''
            candidates.append((magnet, label))
    for raw in parsed.magnets:
        control.check()
        for magnet in _extract_magnets(raw):
            candidates.append((magnet, ''))
    for value in parsed.hashes:
        control.check()
        magnet = _magnet(value, hash_field=True)
        if magnet:
            candidates.append((magnet, ''))
    content = _normalized(parsed.texts)
    for magnet in _extract_magnets(content):
        control.check()
        candidates.append((magnet, ''))
    for match in _HASH_LABEL.finditer(content):
        control.check()
        candidates.append((_magnet(match.group(1), hash_field=True), ''))
    unique = {}
    for magnet, label in candidates:
        control.check()
        if magnet:
            ident = parse_magnet(magnet).ident
            if ident not in unique:
                unique[ident] = (magnet, label)
            else:
                previous, previous_label = unique[ident]
                unique[ident] = (merge_magnet_endpoints(previous, magnet, max_length=MAX_DOWNLOAD_MAGNET),
                                 previous_label or label)
        if len(unique) >= MAX_PER_SOURCE:
            break
    if not unique:
        if parsed.soft_blocked:
            return ()
        url_magnet = _url_infohash_magnet((*parsed.canonical_urls, url))
        if url_magnet:
            unique[parse_magnet(url_magnet).ident] = (url_magnet, '')
    if not unique:
        # Preserve a title-only detail as non-downloadable; no hash is invented.
        return (base,)
    multi = len(unique) > 1
    control.check()
    return tuple(ResourceHit(source.id, (label or base.title)[:16384], magnet,
                 base.detail_url, None if multi else base.size_bytes,
                 '' if multi else base.date_text, source.name,
                 '' if multi else base.raw_size, (source.name,))
                 for magnet, label in unique.values())
