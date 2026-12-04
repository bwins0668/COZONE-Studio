"""Bounded structural checks for newly downloaded PDF/EPUB files.

This is an admission check, not a renderer, EPUBCheck replacement, PDF conformance
checker, or proof of rights/absence of active content. Nothing is extracted or
executed. Only an explicitly supported format can be published by collections.
"""
from __future__ import annotations

import os
from pathlib import Path
import posixpath
import re
import stat
import struct
import unicodedata
from urllib.parse import unquote, urlsplit
import xml.etree.ElementTree as ET
import zipfile
import zlib

MAX_FILE_BYTES = 512 * 1024 * 1024
MAX_PDF_FILE_BYTES = 1024 * 1024 * 1024
MAX_TXT_FILE_BYTES = 128 * 1024 * 1024
MAX_ENTRIES = 10000
MAX_DIRECTORY_BYTES = 8 * 1024 * 1024
MAX_EXPANDED_BYTES = 512 * 1024 * 1024
MAX_MEMBER_BYTES = 128 * 1024 * 1024
MAX_COMPRESSION_RATIO = 500
MAX_XML_BYTES = 1024 * 1024
MAX_XML_NODES = 20000
MAX_XML_DEPTH = 64
_CHUNK = 65536
_OCF = "{urn:oasis:names:tc:opendocument:xmlns:container}"
_OPF = "{http://www.idpf.org/2007/opf}"
_DC = "{http://purl.org/dc/elements/1.1/}"
_ENC = "{http://www.w3.org/2001/04/xmlenc#}"
_FONT_MIMES = frozenset(("font/ttf", "font/otf", "font/woff", "font/woff2",
                         "application/font-sfnt", "application/vnd.ms-opentype", "application/font-woff"))
_FONT_OBFUSCATION = frozenset(("http://www.idpf.org/2008/embedding", "http://ns.adobe.com/pdf/enc#RC"))
_PDF_SPACE = rb"[\x00\t\n\f\r ]"


def _check(cancel) -> None:
    if cancel is not None and cancel():
        raise ValueError("电子书校验已取消")


def _fail(message: str) -> None:
    raise ValueError("电子书文件校验失败：" + message)


def _xml(body: bytes):
    if len(body) > MAX_XML_BYTES:
        _fail("XML 超过解析预算")
    # Removing NULs also catches UTF-16/UTF-32 spellings before Expat sees them.
    if re.search(br"<!\s*(?:DOCTYPE|ENTITY)\b", body.replace(b"\0", b""), re.I):
        _fail("不接受 DTD 或实体声明")
    parser = ET.XMLPullParser(events=("start", "end"))
    count = depth = 0
    root = None
    try:
        for start in range(0, len(body), 16384):
            parser.feed(body[start:start + 16384])
            for event, element in parser.read_events():
                if event == "start":
                    if root is None:
                        root = element
                    count += 1
                    depth += 1
                    if count > MAX_XML_NODES or depth > MAX_XML_DEPTH:
                        _fail("XML 层级或节点超过预算")
                else:
                    depth -= 1
        parser.close()
    except (ET.ParseError, UnicodeError, LookupError):
        _fail("XML 结构无效")
    if root is None or depth != 0:
        _fail("XML 结构无效")
    return root


def _member_path(name: str) -> str:
    if (not name or len(name) > 1024 or "\\" in name or name.startswith("/")
            or any(ord(char) < 32 or ord(char) == 127 for char in name)
            or re.match(r"^[a-zA-Z]:", name)):
        _fail("ZIP 成员路径无效")
    parts = name.rstrip("/").split("/")
    if any(part in ("", ".", "..") for part in parts):
        _fail("ZIP 成员路径越界或含歧义")
    return "/".join(parts)


def _reference(value: str, parent: str = "", *, fragments=False) -> str:
    if not isinstance(value, str) or not value or len(value) > 2048:
        _fail("EPUB 资源引用无效")
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc or parsed.query or (parsed.fragment and not fragments):
        _fail("EPUB 包路径不是本地资源")
    if re.search(r"%(?![0-9a-fA-F]{2})", parsed.path):
        _fail("EPUB 包路径编码无效")
    try:
        decoded = unquote(parsed.path, errors="strict")
    except UnicodeError:
        _fail("EPUB 包路径编码无效")
    if (not decoded or decoded.startswith("/") or "\\" in decoded
            or any(ord(char) < 32 or ord(char) == 127 for char in decoded)
            or re.match(r"^[a-zA-Z]:", decoded)):
        _fail("EPUB 包路径越界")
    result = posixpath.normpath(posixpath.join(parent, decoded))
    if result in (".", "..") or result.startswith("../"):
        _fail("EPUB 包路径越界")
    return result


def _zip_preflight(stream, size: int, cancel) -> tuple[int, int]:
    stream.seek(max(0, size - 65557))
    tail = stream.read(65557)
    at = tail.rfind(b"PK\x05\x06")
    if at < 0 or at + 22 > len(tail):
        _fail("EPUB ZIP 目录缺失")
    signature, disk, directory_disk, count_disk, count, length, offset, comment = struct.unpack_from(
        "<4s4H2LH", tail, at)
    del signature
    eocd = size - len(tail) + at
    if at + 22 + comment != len(tail):
        _fail("EPUB ZIP 尾部无效")
    if disk or directory_disk or count_disk != count:
        _fail("不支持分卷 EPUB")
    if count == 65535 or length == 0xFFFFFFFF or offset == 0xFFFFFFFF:
        _fail("EPUB ZIP64 超过当前校验范围")
    if not 1 <= count <= MAX_ENTRIES or not 0 < length <= MAX_DIRECTORY_BYTES:
        _fail("EPUB ZIP 目录超过预算")
    if offset < 30 or offset + length != eocd:
        _fail("EPUB ZIP 目录位置无效")
    # ZipFile constructs ZipInfo objects from directory bytes, not EOCD's count.
    # Verify the real record envelope first, without allocating names/extras.
    stream.seek(offset)
    actual = 0
    while stream.tell() < eocd:
        _check(cancel)
        start = stream.tell()
        header = stream.read(46)
        if len(header) != 46 or header[:4] != b"PK\x01\x02":
            _fail("EPUB ZIP 目录记录无效")
        name_bytes, extra_bytes, comment_bytes, member_disk = struct.unpack_from("<4H", header, 28)
        record_bytes = 46 + name_bytes + extra_bytes + comment_bytes
        if not name_bytes or start + record_bytes > eocd or member_disk:
            _fail("EPUB ZIP 目录记录越界或分卷")
        if (0xFFFFFFFF in struct.unpack_from("<LL", header, 20)
                or struct.unpack_from("<L", header, 42)[0] == 0xFFFFFFFF):
            _fail("EPUB ZIP64 超过当前校验范围")
        actual += 1
        if actual > MAX_ENTRIES:
            _fail("EPUB ZIP 实际成员数超过预算")
        stream.seek(start + record_bytes)
    if actual != count:
        _fail("EPUB ZIP 成员数不一致")
    return count, offset


def _read_member(archive, info, *, budget=MAX_XML_BYTES) -> bytes:
    if info.file_size > budget:
        _fail("EPUB 必需文件超过读取预算")
    with archive.open(info) as member:
        body = member.read(budget + 1)
    if len(body) != info.file_size or len(body) > budget:
        _fail("EPUB 成员大小无效")
    return body


def _package(archive, members, path: str) -> tuple[set[str], set[str]]:
    if path not in members or members[path].is_dir():
        _fail("EPUB 缺少实际 OPF 包文件")
    package = _xml(_read_member(archive, members[path]))
    if package.tag != _OPF + "package" or not re.fullmatch(r"[23]\.\d+", package.get("version", "")):
        _fail("EPUB OPF 包结构无效")
    metadata = package.find(_OPF + "metadata")
    manifest = package.find(_OPF + "manifest")
    spine = package.find(_OPF + "spine")
    if metadata is None or manifest is None or spine is None:
        _fail("EPUB OPF 缺少元数据、清单或阅读顺序")
    # Bibliographic completeness (identifier/title/language) is not required:
    # many readable real-world books omit it, and readers open them fine.
    entries, paths, fonts, not_fonts = {}, {}, set(), set()
    parent = posixpath.dirname(path)
    for node in manifest:
        if node.tag != _OPF + "item":
            continue
        key, href, mime = node.get("id", ""), node.get("href", ""), node.get("media-type", "")
        if not key or len(key) > 256 or key in entries:
            continue  # sloppy manifest rows are ignored, not fatal
        parsed = urlsplit(href)
        if parsed.scheme or parsed.netloc:
            # EPUB can declare remote resources. Never follow them; a spine
            # document still has to be packaged locally for this admission path.
            if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username or parsed.password:
                _fail("EPUB 外部资源引用无效")
            entries[key] = False
            continue
        try:
            resource = _reference(href, parent, fragments=True)
        except ValueError:
            entries[key] = False
            continue
        if resource not in members or members[resource].is_dir():
            entries[key] = False  # declared but not packaged (e.g. a missing cover)
            continue
        entries[key] = True
        paths[key] = resource
        (fonts if mime.lower() in _FONT_MIMES else not_fonts).add(resource)
    refs = [node.get("idref", "") for node in spine if node.tag == _OPF + "itemref"]
    refs = [key for key in refs if entries.get(key)]
    if not refs:
        _fail("EPUB 阅读顺序无实际本地资源")
    # A font declaration cannot also be used to disguise a spine document or a
    # resource declared as another media type (including across renditions).
    not_fonts.update(paths[key] for key in refs)
    return fonts, not_fonts


def _font_obfuscation(archive, members, fonts: set[str], not_fonts: set[str], cancel) -> None:
    info = members.get("META-INF/encryption.xml")
    if info is None:
        return
    if info.is_dir():
        _fail("EPUB 字体混淆描述不是文件")
    root = _xml(_read_member(archive, info))
    if root.tag != _OCF + "encryption" or root.attrib or not len(root) or (root.text or "").strip():
        _fail("EPUB 字体混淆描述无效")
    seen = set()
    for entry in root:
        _check(cancel)
        if (entry.tag != _ENC + "EncryptedData" or entry.attrib or len(entry) != 2
                or (entry.text or "").strip() or (entry.tail or "").strip()):
            _fail("不支持该 EPUB 加密描述")
        method, cipher = entry
        if (method.tag != _ENC + "EncryptionMethod" or len(method)
                or set(method.attrib) != {"Algorithm"}
                or method.get("Algorithm") not in _FONT_OBFUSCATION
                or (method.text or "").strip() or (method.tail or "").strip()):
            _fail("当前仅支持标准字体混淆，不支持 EPUB 内容加密")
        if (cipher.tag != _ENC + "CipherData" or cipher.attrib or len(cipher) != 1
                or (cipher.text or "").strip() or (cipher.tail or "").strip()):
            _fail("EPUB 字体混淆资源描述无效")
        reference = cipher[0]
        if (reference.tag != _ENC + "CipherReference" or len(reference)
                or set(reference.attrib) != {"URI"}
                or (reference.text or "").strip() or (reference.tail or "").strip()):
            _fail("EPUB 字体混淆资源引用无效")
        resource = _reference(reference.get("URI", ""))
        if (resource not in fonts or resource in not_fonts or resource in seen
                or resource not in members or members[resource].is_dir() or not members[resource].file_size):
            _fail("EPUB 混淆描述未指向唯一的实际清单字体")
        seen.add(resource)
    # Only recognise metadata here. Preserve every obfuscated font byte: no key
    # derivation, deobfuscation, extraction or book-content execution is needed.


def _epub(stream, size: int, cancel) -> str:
    expected_count, directory_at = _zip_preflight(stream, size, cancel)
    try:
        with zipfile.ZipFile(stream) as archive:
            infos = archive.infolist()
            if len(infos) != expected_count:
                _fail("EPUB ZIP 成员数不一致")
            members, seen, prefixes, offsets = {}, set(), {}, set()
            expanded = 0
            for info in infos:
                _check(cancel)
                if info.orig_filename != info.filename:
                    _fail("EPUB ZIP 原始成员名含控制字符")
                name = _member_path(info.filename)
                folded = unicodedata.normalize("NFC", name).casefold()
                if folded in seen:
                    _fail("EPUB ZIP 成员重名")
                seen.add(folded)
                components = name.split("/")
                for index in range(1, len(components) + 1):
                    prefix = "/".join(components[:index])
                    canonical = unicodedata.normalize("NFC", prefix).casefold()
                    identity = (prefix, index < len(components) or info.is_dir())
                    if canonical in prefixes and prefixes[canonical] != identity:
                        _fail("EPUB ZIP 路径冲突")
                    prefixes[canonical] = identity
                if (info.flag_bits & 1 or stat.S_ISLNK(info.external_attr >> 16)
                        or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
                    _fail("不支持加密、链接或此压缩形式的 EPUB")
                if info.is_dir() and (info.file_size or info.CRC):
                    _fail("EPUB ZIP 目录成员不为空")
                if (info.header_offset in offsets or not 0 <= info.header_offset < directory_at
                        or info.file_size < 0 or info.compress_size < 0):
                    _fail("EPUB ZIP 成员位置无效")
                offsets.add(info.header_offset)
                if (info.file_size > MAX_MEMBER_BYTES
                        or info.file_size > max(1, info.compress_size) * MAX_COMPRESSION_RATIO):
                    _fail("EPUB ZIP 展开比例或成员大小超过预算")
                expanded += info.file_size
                if expanded > MAX_EXPANDED_BYTES:
                    _fail("EPUB ZIP 展开总量超过预算")
                members[name] = info
            mime = members.get("mimetype")
            stream.seek(0)
            local = stream.read(38)
            local_mime = (len(local) == 38 and local[:4] == b"PK\x03\x04"
                          and struct.unpack_from("<H", local, 8)[0] == zipfile.ZIP_STORED
                          and struct.unpack_from("<HH", local, 26) == (8, 0)
                          and local[30:] == b"mimetype")
            if (mime is None or infos[0] is not mime or mime.header_offset != 0
                    or mime.compress_type != zipfile.ZIP_STORED or mime.extra or not local_mime
                    or _read_member(archive, mime, budget=64) != b"application/epub+zip"):
                _fail("不是具有真实 mimetype 的 EPUB 容器")
            if "META-INF/rights.xml" in members:
                _fail("当前不支持带授权描述的 EPUB")
            container = members.get("META-INF/container.xml")
            if container is None or container.is_dir():
                _fail("EPUB 缺少 container.xml")
            root = _xml(_read_member(archive, container))
            if root.tag != _OCF + "container":
                _fail("EPUB container.xml 根元素无效")
            rootfiles = root.find(_OCF + "rootfiles")
            refs = [] if rootfiles is None else rootfiles.findall(_OCF + "rootfile")
            if not refs or len(refs) > 16:
                _fail("EPUB OPF 包引用无效")
            fonts, not_fonts = set(), set()
            for ref in refs:
                if ref.get("media-type") != "application/oebps-package+xml":
                    _fail("EPUB OPF 包类型无效")
                package_fonts, package_not_fonts = _package(
                    archive, members, _reference(ref.get("full-path", "")))
                fonts.update(package_fonts)
                not_fonts.update(package_not_fonts)
            _font_obfuscation(archive, members, fonts, not_fonts, cancel)
            # Read every member with bounded memory so a bad CRC, corrupt Deflate
            # stream, or truncated local record cannot be published as an EPUB.
            for info in infos:
                _check(cancel)
                read = 0
                with archive.open(info) as member:
                    while block := member.read(_CHUNK):
                        _check(cancel)
                        read += len(block)
                        if read > info.file_size or read > MAX_MEMBER_BYTES:
                            _fail("EPUB ZIP 实际展开超过预算")
                if read != info.file_size:
                    _fail("EPUB ZIP 成员被截断")
    except (zipfile.BadZipFile, zipfile.LargeZipFile, NotImplementedError, RuntimeError, EOFError,
            zlib.error) as error:
        raise ValueError("电子书文件校验失败：EPUB ZIP 结构或校验和无效") from error
    return ".epub"


def _pdf(stream, size: int, cancel) -> str:
    _check(cancel)
    stream.seek(0)
    if not re.match(rb"%PDF-[12]\.\d(?:\r\n|\r|\n)", stream.read(16)):
        _fail("不是有效 PDF 头")
    stream.seek(max(0, size - _CHUNK))
    tail = stream.read(_CHUNK)
    match = re.search(rb"startxref" + _PDF_SPACE + rb"+(\d{1,20})"
                      + _PDF_SPACE + rb"+%%EOF" + _PDF_SPACE + rb"*$", tail)
    if match is None:
        _fail("PDF 缺少完整的交叉引用尾部")
    offset = int(match[1])
    if not 9 <= offset < size:
        _fail("PDF 交叉引用位置无效")
    for _ in range(16):
        _check(cancel)
        stream.seek(offset)
        section = stream.read(_CHUNK)
        table = re.match(rb"xref" + _PDF_SPACE + rb"+\d+" + _PDF_SPACE + rb"+\d+", section)
        xref_stream = (re.match(rb"\d+" + _PDF_SPACE + rb"+\d+" + _PDF_SPACE + rb"+obj\b", section)
                       and re.search(rb"/Type" + _PDF_SPACE + rb"*/XRef\b", section))
        if not table and not xref_stream:
            _fail("PDF 交叉引用目标不匹配")
        if re.search(rb"/Root" + _PDF_SPACE + rb"+\d+" + _PDF_SPACE + rb"+\d+" + _PDF_SPACE + rb"+R\b", section):
            break
        previous = re.search(rb"/Prev" + _PDF_SPACE + rb"+(\d{1,20})\b", section)
        if previous is None or not 9 <= int(previous[1]) < offset:
            _fail("PDF 缺少文档根引用")
        offset = int(previous[1])
    else:
        _fail("PDF 增量交叉引用超过预算")
    _check(cancel)
    return ".pdf"


def ebook_file_size_limit(format: str) -> int:
    """Return the supported format's byte ceiling without inspecting a file."""
    if (not isinstance(format, str) or format.lower().removeprefix(".")
            not in ("pdf", "epub", "txt", "mobi", "azw3", "djvu")):
        _fail("当前仅支持已验证的 PDF／EPUB／TXT／MOBI／AZW3／DJVU 文件")
    name = format.lower().removeprefix(".")
    if name in ("pdf", "djvu"):
        return MAX_PDF_FILE_BYTES
    return MAX_TXT_FILE_BYTES if name == "txt" else MAX_FILE_BYTES


def _palm(stream, size: int, cancel, extension: str) -> str:
    """MOBI/AZW3: PalmDB header with a BOOKMOBI or TEXtREAd type at offset 60."""
    head = stream.read(128)
    _check(cancel)
    if len(head) < 68 or head[60:68] not in (b"BOOKMOBI", b"TEXtREAd"):
        _fail("不是可识别的 MOBI/AZW3 文件")
    return extension


def _djvu(stream, size: int, cancel) -> str:
    """DjVu: IFF FORM container with a DJVU or DJVM subtype."""
    head = stream.read(64)
    _check(cancel)
    if len(head) < 16 or head[:8] != b"AT&TFORM" or head[12:16] not in (b"DJVU", b"DJVM"):
        _fail("不是可识别的 DjVu 文件")
    return ".djvu"


def _txt(stream, size: int, cancel) -> str:
    """Plain text only: decodable, no binary control bytes, not a web/error page."""
    head = stream.read(_CHUNK)
    _check(cancel)
    text = None
    bom16 = (bytes((0xFF, 0xFE)), bytes((0xFE, 0xFF)))
    allowed = {9, 10, 12, 13, 26}  # tab, LF, FF, CR and the DOS end-of-file mark
    for encoding in (("utf-16",) if head.startswith(bom16) else ("utf-8-sig", "gb18030", "big5")):
        for trim in range(4):  # the bounded sample may end inside a multi-byte character
            try:
                text = head[:len(head) - trim].decode(encoding)
                break
            except UnicodeError:
                continue
        if text is not None:
            break
    if text is None or any(ord(char) < 32 and ord(char) not in allowed for char in text):
        _fail("文件不是可识别的纯文本")
    if not text.strip() or text.lstrip()[:15].lower().startswith(("<!doctype", "<html", "<?xml")):
        _fail("来源返回的是网页而不是文本文件")
    return ".txt"


def validate_ebook_file(path, format: str, *, cancel=None) -> str:
    """Return ``.pdf``/``.epub`` only after bounded checks of an owned payload.

    Unsupported/invalid/cancelled input raises ValueError; local I/O failures
    remain OSError so callers can retain their existing local-error mapping.
    This function neither publishes a file nor chooses a save path.
    """
    maximum = ebook_file_size_limit(format)
    _check(cancel)
    with Path(os.fspath(path)).open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        if not 16 <= size <= maximum:
            _fail("文件为空、被截断或超过大小预算")
        name = format.lower().removeprefix(".")
        if name == "txt":
            return _txt(stream, size, cancel)
        if name in ("mobi", "azw3"):
            return _palm(stream, size, cancel, "." + name)
        if name == "djvu":
            return _djvu(stream, size, cancel)
        return _pdf(stream, size, cancel) if name == "pdf" else _epub(stream, size, cancel)
