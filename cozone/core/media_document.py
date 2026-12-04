"""Bounded, offline discovery of explicitly described document media.

This module observes markup and metadata. It does not fetch links, infer opaque
platform endpoints, execute JavaScript, or establish that a candidate downloads.
"""
from __future__ import annotations

import codecs
from dataclasses import replace
from html.parser import HTMLParser
import json
import re
from urllib.parse import parse_qs, urljoin, urlsplit, urlunsplit
import xml.etree.ElementTree as ET

from .media_discovery import DiscoveryResult, make_candidate, merge_candidates

MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_NODES = 8192
MAX_DEPTH = 64
MAX_SCRIPT_CHARS = 1024 * 1024
MAX_URL_CHARS = 8192
MAX_CANDIDATES = 512
MAX_OBSERVATIONS = 4096
_VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())
_XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"
_ATOM = "http://www.w3.org/2005/Atom"
_MRSS = frozenset(("http://search.yahoo.com/mrss/", "https://search.yahoo.com/mrss/"))
_TENCENT_PATHS = frozenset(("/iframe/player.html", "/txp/iframe/player.html"))
_VID = re.compile(r"[A-Za-z0-9]{11}\Z")
_JSON_ASSIGNMENT = re.compile(
    r"(?:(?:var|let|const)\s+)?(?:window\.)?(?:__INITIAL_STATE__|__NEXT_DATA__|__NUXT__|__DATA__)\s*=\s*")
_JSON_CONTEXT = {
    "video": "video", "videos": "video", "videoobject": "video",
    "audio": "audio", "audios": "audio", "audioobject": "audio", "musicrecording": "audio",
    "image": "image", "images": "image", "imageobject": "image",
    "subtitle": "subtitle", "subtitles": "subtitle", "captions": "subtitle", "texttracks": "subtitle",
    "document": "document", "documents": "document", "digitaldocument": "document",
}
_URL_KEYS = frozenset(("url", "src", "file", "fileurl", "contenturl", "playurl", "playbackurl",
                       "downloadurl", "videourl", "audiourl", "sourceurl", "manifesturl", "thumbnailurl", "poster"))
_JSON_MEDIA_COLLECTIONS = frozenset(("sources", "formats", "renditions", "encodings", "encoding", "streams"))


class _BudgetReached(Exception):
    pass


def _key(value):
    return re.sub(r"[_\-]", "", str(value)).casefold()


def _label(value):
    if not isinstance(value, str):
        return ""
    return value.replace("\x00", "").encode("utf-8", errors="replace")[:768].decode("utf-8", errors="ignore")


def _safe_mime(value):
    if not isinstance(value, str) or len(value) > 256:
        return ""
    mime = value.split(";", 1)[0].strip().lower()
    return mime if re.fullmatch(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+", mime) else ""


def _http_url(value, base):
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_URL_CHARS:
        return ""
    value = value.strip()
    if value.startswith("#") or any(ord(c) < 32 or ord(c) == 127 for c in value):
        return ""
    try:
        absolute = urljoin(base, value)
        parsed = urlsplit(absolute)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            return ""
        if parsed.username is not None or parsed.password is not None:
            return ""
        _ = parsed.port
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))
    except (TypeError, ValueError):
        return ""


class _Collector:
    def __init__(self, page_url, limit):
        self.page_url = page_url
        self.base_url = page_url
        self.limit = limit
        self.rows = []
        self.warnings = []
        self.truncated = False
        self.observations = 0
        self.title = ""

    def warn(self, reason, *, truncated=False):
        if reason not in self.warnings and len(self.warnings) < 24:
            self.warnings.append(reason)
        self.truncated |= truncated

    def emit(self, value, *, kind="", mime="", title="", evidence="document:html",
             base=None, unresolved=False, drm=False, live=False, size_bytes=None):
        self.observations += 1
        if self.observations > MAX_OBSERVATIONS:
            self.warn("document_observation_budget", truncated=True)
            raise _BudgetReached
        if isinstance(value, str) and value.lstrip().lower().startswith("blob:"):
            self.warn("blob_media_requires_original_source")
            return
        absolute = _http_url(value, self.base_url if base is None else base)
        if not absolute:
            return
        mime = _safe_mime(mime)
        candidate = make_candidate(absolute, kind=kind, title=_label(title),
                                   mime=mime, source_url=self.page_url,
                                   evidence=(evidence,))
        if candidate is None or candidate.kind == "unknown":
            return
        inferred = make_candidate(absolute, mime=mime)
        if inferred is not None and inferred.kind in ("hls", "dash") and candidate.kind not in ("hls", "dash"):
            candidate = replace(candidate, kind=inferred.kind)
        changes = {}
        if unresolved or drm:
            changes["requires_resolution"] = True
        if drm:
            changes.update(drm=True, note="Protected media metadata; direct saving is unavailable.")
        elif unresolved:
            changes["note"] = "Embedded player page; an extractor or browser must resolve its media."
        if live:
            changes["live"] = True
        if urlsplit(absolute).path.lower().endswith((".ts", ".m4s", ".cmfv", ".cmfa")):
            changes.update(requires_resolution=True, note="Media fragment; select its manifest instead.")
            self.warn("media_fragment_requires_manifest")
        if isinstance(size_bytes, int) and not isinstance(size_bytes, bool) and 0 <= size_bytes <= 2**63 - 1:
            changes["size_bytes"] = size_bytes
        if changes:
            candidate = replace(candidate, **changes)
        self.rows.append(candidate)

    def tencent(self, value):
        absolute = _http_url(value, self.base_url)
        if not absolute:
            return False
        parsed = urlsplit(absolute)
        if parsed.hostname != "v.qq.com" or parsed.path not in _TENCENT_PATHS:
            return False
        if parsed.port not in (None, 80 if parsed.scheme == "http" else 443):
            return False
        values = parse_qs(parsed.query, keep_blank_values=True).get("vid", [])
        if len(values) != 1 or not _VID.fullmatch(values[0]):
            self.warn("tencent_iframe_invalid_vid")
            return True
        self.emit("https://v.qq.com/x/page/" + values[0] + ".html", kind="video",
                  evidence="embed:tencent", unresolved=True)
        return True

    def finish(self):
        rows = merge_candidates(self.rows, limit=MAX_CANDIDATES)
        if len(rows) > self.limit or len({row.key for row in self.rows}) > MAX_CANDIDATES:
            self.warn("document_candidate_limit", truncated=True)
        rows = rows[:self.limit]
        if self.title:
            rows = tuple(replace(row, title=_label(self.title)) if not row.title else row for row in rows)
        return DiscoveryResult(candidates=tuple(rows), warnings=tuple(self.warnings), truncated=self.truncated)


def _json_value(text, collector):
    if len(text) > MAX_SCRIPT_CHARS:
        collector.warn("json_body_budget", truncated=True)
        return None
    depth, quoted, escaped = 0, False, False
    for char in text:
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "[{":
            depth += 1
            if depth > MAX_DEPTH:
                collector.warn("json_depth_budget", truncated=True)
                return None
        elif char in "]}":
            depth -= 1
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        collector.warn("invalid_embedded_json")
        return None


def _walk_json(value, collector, evidence):
    pending = [(value, "", 0)]
    count = 0
    while pending:
        obj, inherited, depth = pending.pop()
        count += 1
        if count > MAX_NODES or depth > MAX_DEPTH:
            collector.warn("json_node_budget", truncated=True)
            return
        if isinstance(obj, list):
            if len(obj) > MAX_NODES:
                collector.warn("json_list_budget", truncated=True)
            pending.extend((item, inherited, depth + 1) for item in reversed(obj[:MAX_NODES]))
            continue
        if not isinstance(obj, dict):
            continue
        normalized = {_key(k): v for k, v in list(obj.items())[:512]}
        if len(obj) > 512:
            collector.warn("json_object_budget", truncated=True)
        kind = inherited
        declared = normalized.get("@type", normalized.get("mediatype", normalized.get("type", "")))
        types = declared if isinstance(declared, list) else (declared,)
        for declared_type in types[:16]:
            if isinstance(declared_type, str):
                hint = _JSON_CONTEXT.get(declared_type.rstrip("/").rsplit("/", 1)[-1].casefold())
                if hint:
                    kind = hint
                    break
        mime = normalized.get("encodingformat", normalized.get("contenttype", normalized.get("mimetype",
                              normalized.get("mime", normalized.get("type", "")))))
        mime = mime if isinstance(mime, str) else ""
        title = normalized.get("name", normalized.get("title", ""))
        title = title if isinstance(title, str) else ""
        drm = normalized.get("drm") not in (None, False, "", 0, "false", "none")
        live = any(normalized.get(key) is True for key in ("live", "islive", "islivebroadcast"))
        for raw_key, child in list(obj.items())[:512]:
            key = _key(raw_key)
            context = _JSON_CONTEXT.get(key, kind if key in _JSON_MEDIA_COLLECTIONS else "")
            hint = {"videourl": "video", "audiourl": "audio", "thumbnailurl": "image", "poster": "image"}.get(key, kind)
            child_mime = "" if key in ("thumbnailurl", "poster") else mime
            if isinstance(child, list) and key in _URL_KEYS:
                for source in child[:512]:
                    if isinstance(source, str):
                        collector.emit(source, kind=hint, mime=child_mime, title=title,
                                       evidence=evidence, drm=drm, live=live)
                    elif isinstance(source, (dict, list)):
                        pending.append((source, context, depth + 1))
                if len(child) > 512:
                    collector.warn("json_media_list_budget", truncated=True)
            elif isinstance(child, (dict, list)):
                pending.append((child, context, depth + 1))
            elif isinstance(child, str) and key in _URL_KEYS:
                if key in ("url", "src") and not (hint or child_mime):
                    inferred = make_candidate(_http_url(child, collector.base_url))
                    if inferred is None or inferred.kind == "unknown":
                        continue
                collector.emit(child, kind=hint, mime=child_mime, title=title, evidence=evidence, drm=drm, live=live)
            elif isinstance(child, str) and key == "embedurl" and kind in ("video", "audio"):
                if not collector.tencent(child):
                    collector.emit(child, kind=kind, title=title, evidence=evidence,
                                   unresolved=True, drm=drm, live=live)


class _DocumentHTML(HTMLParser):
    def __init__(self, collector):
        super().__init__(convert_charrefs=True)
        self.collector = collector
        self.stack = []
        self.script = None
        self.script_parts = []
        self.script_size = 0
        self.title_parts = []
        self.base_seen = False
        self.nodes = 0
        self.og_types = {kind: "" for kind in ("image", "audio", "video")}
        self.og_indexes = {kind: [] for kind in self.og_types}

    def parse_html_declaration(self, i):
        # Recent Python patch releases treat unknown marked sections as bogus
        # comments. Preserve our bounded partial-result contract across runtimes:
        # valid sections are consumed, malformed ones stop discovery at this point.
        if self.rawdata.startswith("<![", i):
            return self.parse_marked_section(i)
        return super().parse_html_declaration(i)

    def handle_starttag(self, tag, attrs):
        self.nodes += 1
        if self.nodes > MAX_NODES or len(self.stack) >= MAX_DEPTH:
            self.collector.warn("html_node_or_depth_budget", truncated=True)
            raise _BudgetReached
        values = {}
        for key, value in attrs[:128]:
            values.setdefault(key, value or "")
        if len(attrs) > 128:
            self.collector.warn("html_attribute_budget", truncated=True)
        parents = [name for name, _attrs in self.stack]
        media_parent = next((name for name in reversed(parents) if name in ("audio", "video", "picture")), "")
        title = values.get("title", values.get("aria-label", values.get("alt", "")))
        mime = values.get("type", "")
        if tag == "base" and "href" in values and not self.base_seen:
            self.base_seen = True
            self.collector.base_url = _http_url(values["href"], self.collector.page_url) or self.collector.page_url
        elif tag in ("video", "audio", "mp-video", "mpvoice"):
            kind = "audio" if tag in ("audio", "mpvoice") else "video"
            source = values.get("src") or values.get("data-src")
            if source:
                self.collector.emit(source, kind=kind, mime=mime, title=title,
                                    evidence="document:wechat" if tag.startswith("mp") else "document:html5")
            elif tag in ("mp-video", "mpvoice"):
                self.collector.warn("wechat_opaque_media_id_requires_observed_url")
            if tag == "video" and values.get("poster"):
                self.collector.emit(values["poster"], kind="image", evidence="document:poster")
        elif tag == "source":
            kind = "image" if media_parent == "picture" else media_parent
            source = values.get("src") or values.get("data-src")
            if source:
                self.collector.emit(source, kind=kind, mime=mime, title=title, evidence="document:html5")
            if kind == "image" and values.get("srcset"):
                self._srcset(values["srcset"], title)
        elif tag == "track":
            self.collector.emit(values.get("src"), kind="subtitle", mime=mime, title=values.get("label", title),
                                evidence="document:track")
        elif tag == "img":
            self.collector.emit(values.get("src") or values.get("data-src"), kind="image", title=title,
                                evidence="document:image")
            if values.get("srcset"):
                self._srcset(values["srcset"], title)
        elif tag == "a":
            self.collector.emit(values.get("href"), mime=mime, title=title, evidence="document:link")
        elif tag in ("iframe", "embed", "object"):
            source = values.get("src", values.get("data", ""))
            if not self.collector.tencent(source):
                self.collector.emit(source, mime=mime, title=title, evidence="document:embed")
        elif tag == "meta":
            self._metadata(values)
        if tag == "script":
            self.script = values
            self.script_parts = []
            self.script_size = 0
        if tag not in _VOID:
            self.stack.append((tag, values))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_data(self, data):
        if self.script is not None:
            self.script_size += len(data)
            if self.script_size <= MAX_SCRIPT_CHARS:
                self.script_parts.append(data)
            else:
                self.collector.warn("json_body_budget", truncated=True)
                self.script_parts.clear()
        elif self.stack and self.stack[-1][0] == "title" and sum(map(len, self.title_parts)) < 512:
            self.title_parts.append(data[:512])

    def handle_endtag(self, tag):
        if tag == "script" and self.script is not None:
            self._script_json()
            self.script = None
            self.script_parts.clear()
        if tag == "title" and not self.collector.title:
            self.collector.title = " ".join("".join(self.title_parts).split())[:512]
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                break

    def _srcset(self, value, title):
        for match in re.finditer(r"(?:^|\s*,\s*|\s+)([^\s]+)(?:\s+[0-9.]+[wx])?", value[:MAX_URL_CHARS]):
            part = match.group(1).rstrip(",")
            if part and not re.fullmatch(r"[0-9.]+[wx]", part):
                self.collector.emit(part, kind="image", title=title, evidence="document:srcset")

    def _metadata(self, values):
        prop = (values.get("property") or values.get("name", "")).casefold()
        if prop == "og:title":
            self.collector.title = values.get("content", "")[:512]
            return
        for kind in self.og_types:
            if prop == f"og:{kind}:type":
                mime = _safe_mime(values.get("content"))
                self.og_types[kind] = mime
                for index in self.og_indexes[kind]:
                    row = self.collector.rows[index]
                    inferred = make_candidate(row.url, mime=mime)
                    changes = {"mime": mime}
                    if inferred is not None and inferred.kind in ("hls", "dash"):
                        changes["kind"] = inferred.kind
                    if mime in ("text/html", "application/xhtml+xml"):
                        changes.update(requires_resolution=True, note="OpenGraph identifies an HTML player page.")
                    self.collector.rows[index] = replace(row, **changes)
                return
            roots = (f"og:{kind}", f"og:{kind}:url", f"og:{kind}:secure_url")
            extras = {"video": ("twitter:player:stream",), "image": ("twitter:image",), "audio": ()}
            if prop not in roots + extras[kind]:
                continue
            if prop in roots[:2] and self.og_indexes[kind]:
                self.og_indexes[kind] = []
                self.og_types[kind] = ""
            mime = self.og_types[kind]
            before = len(self.collector.rows)
            self.collector.emit(values.get("content"), kind=kind, mime=mime, evidence="document:opengraph",
                                unresolved=mime in ("text/html", "application/xhtml+xml"))
            if len(self.collector.rows) > before:
                self.og_indexes[kind].append(before)
            return

    def _script_json(self):
        if self.script_size > MAX_SCRIPT_CHARS:
            return
        text = "".join(self.script_parts).strip()
        mime = self.script.get("type", "").split(";", 1)[0].strip().lower()
        if mime in ("application/ld+json", "application/json", "application/vnd.api+json"):
            value = _json_value(text, self.collector)
            if value is not None:
                _walk_json(value, self.collector,
                           "document:json-ld" if mime == "application/ld+json" else "document:json")
            return
        assignment = _JSON_ASSIGNMENT.match(text)
        if assignment:
            payload = text[assignment.end():].strip().removesuffix(";").strip()
            value = _json_value(payload, self.collector)
            if value is not None:
                _walk_json(value, self.collector, "document:embedded-json")


def _xml_parts(tag):
    if tag.startswith("{") and "}" in tag:
        namespace, name = tag[1:].split("}", 1)
        return namespace, name.lower()
    return "", tag.lower()


def _discover_feed(text, collector):
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, re.IGNORECASE):
        collector.warn("xml_dtd_or_entity_forbidden")
        return
    parser = ET.XMLPullParser(events=("start", "end"))
    root, nodes, depth = None, 0, 0
    try:
        for offset in range(0, len(text), 4096):
            parser.feed(text[offset:offset + 4096])
            for event, element in parser.read_events():
                if event == "start":
                    root = element if root is None else root
                    nodes += 1
                    depth += 1
                    if nodes > MAX_NODES or depth > MAX_DEPTH:
                        collector.warn("xml_node_or_depth_budget", truncated=True)
                        return
                else:
                    depth -= 1
        parser.close()
    except (ET.ParseError, ValueError):
        collector.warn("invalid_xml_feed")
        return
    if root is None or _xml_parts(root.tag)[1] not in ("rss", "feed", "rdf"):
        collector.warn("unsupported_xml_document")
        return
    pending = [(root, collector.page_url, "")]
    while pending:
        element, base, title = pending.pop()
        base = _http_url(element.attrib.get(_XML_BASE), base) or base
        namespace, name = _xml_parts(element.tag)
        if name in ("item", "entry", "channel", "feed"):
            title = next((" ".join((child.text or "").split())[:512] for child in element
                          if _xml_parts(child.tag)[1] == "title"), title)
        if name == "enclosure" and namespace in ("", _ATOM):
            size = element.attrib.get("length", "")
            collector.emit(element.attrib.get("url"), mime=element.attrib.get("type", ""), title=title,
                           evidence="document:rss", base=base,
                           size_bytes=int(size) if re.fullmatch(r"\d{1,19}", size) else None)
        elif name == "link" and namespace in ("", _ATOM) and element.attrib.get("rel", "").lower() == "enclosure":
            collector.emit(element.attrib.get("href"), mime=element.attrib.get("type", ""), title=title,
                           evidence="document:atom", base=base)
        elif namespace in _MRSS and name in ("content", "thumbnail"):
            kind = "image" if name == "thumbnail" else ""
            collector.emit(element.attrib.get("url"), kind=kind, mime=element.attrib.get("type", ""), title=title,
                           evidence="document:media-rss", base=base)
        pending.extend((child, base, title) for child in reversed(element))


def _decode(body, content_type):
    if isinstance(body, str):
        return body if len(body) <= MAX_BODY_BYTES else None
    if not isinstance(body, bytes) or len(body) > MAX_BODY_BYTES:
        return None
    if body.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        encoding = "utf-32"
    elif body.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        encoding = "utf-16"
    elif body.startswith(codecs.BOM_UTF8):
        encoding = "utf-8-sig"
    else:
        charset = re.search(r"charset\s*=\s*[\"']?([A-Za-z0-9_.-]{1,40})", content_type, re.IGNORECASE)
        encoding = charset.group(1) if charset else "utf-8"
    try:
        return body.decode(encoding, errors="replace")
    except (LookupError, UnicodeError):
        return body.decode("utf-8", errors="replace")


def discover_document(body, page_url, content_type="", *, limit=512):
    """Return explicitly declared HTTP media candidates; never make a request.

    Output is bounded separately from parser work. Relative links follow the
    document base URL, while provenance always identifies the actual input page.
    """
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
        raise ValueError("media candidate limit must be a nonnegative integer")
    normalized_page = _http_url(page_url, "")
    collector = _Collector(normalized_page, min(limit, MAX_CANDIDATES))
    if not normalized_page or make_candidate(normalized_page) is None:
        return DiscoveryResult(warnings=("invalid_document_url",))
    text = _decode(body, content_type if isinstance(content_type, str) else "")
    if text is None:
        return DiscoveryResult(warnings=("document_body_budget_or_type",), truncated=True)
    mime = content_type.split(";", 1)[0].strip().lower() if isinstance(content_type, str) else ""
    try:
        if mime in ("application/json", "application/ld+json", "application/vnd.api+json"):
            value = _json_value(text, collector)
            if value is not None:
                _walk_json(value, collector, "document:json")
        elif (mime in ("application/rss+xml", "application/atom+xml", "application/xml", "text/xml")
              or re.match(r"\s*<\?xml\b", text)
              or re.search(r"<(?:[A-Za-z_][\w.-]*:)?(?:rss|feed)\b", text[:2048], re.IGNORECASE)):
            _discover_feed(text, collector)
        else:
            parser = _DocumentHTML(collector)
            try:
                parser.feed(text)
                parser.close()
            except AssertionError:
                # HTMLParser rejects malformed marked sections with an internal
                # assertion. Keep prior observations explicitly partial.
                collector.warn("invalid_html_document", truncated=True)
    except _BudgetReached:
        pass
    return collector.finish()
