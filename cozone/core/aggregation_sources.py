"""Explicit, declarative source previews and an application-owned source store.

Importing this module, creating a registry/store, loading configuration and
listing providers never fetch a URL. A preview is data, not a saved source or a
download authorization. Only ``fetch_source_preview`` performs an explicit
metadata request; only ``SourceStore.save`` writes the fixed store filename.
"""
from __future__ import annotations

from dataclasses import dataclass
import copy
import hashlib
import importlib
import ipaddress
import json
import math
from pathlib import Path
import re
import sys
import threading
import time
from urllib.parse import urlsplit

from . import durable


from .legacy_names import legacy_schema

SCHEMA = "cozone.aggregation-sources.v1"
_READ_SCHEMAS = (SCHEMA, legacy_schema(SCHEMA))
STORE_FILENAME = "aggregation_sources.json"
MAX_SOURCES = 64
MAX_SOURCE_BYTES = 512 * 1024
MUSIC_SOURCE_URLS = (
    "https://13413.kstore.vip/QingMusic/music.json",
    "https://musicapi.haitangw.net/music.json",
)
_KINDS = frozenset(("music", "ebooks"))
_COMMON = frozenset(("id", "name", "kind", "provider", "enabled", "deleted", "builtin",
                     "status", "source_url", "homepage", "description", "config", "issue"))
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_PROVIDER_ID = re.compile(r"[a-z][a-z0-9_.-]{0,63}\Z")
_FUNCTION = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,95}\Z")
_JSON_CONFIG = frozenset(("search_url", "detail_url", "items_path", "next_cursor_path",
                          "options_path", "item_fields", "option_fields", "quality_fields", "public_acquisition"))
_OPDS_CONFIG = frozenset(("feed_url", "contact", "search_template", "public_acquisition"))
_QING_LINES = (
    (
        "kg",
        "小狗源 · 酷狗",
        "https://www.kugou.com/",
        "青听音源的小狗线路：酷狗目录检索，完整文件由青听音乐网关解析；失败时回退同曲匹配。",
    ),
    (
        "tx",
        "小Q源 · QQ音乐",
        "https://y.qq.com/",
        "青听音源的小Q线路：QQ音乐目录检索，完整文件由青听音乐网关解析；失败时回退同曲匹配。",
    ),
    (
        "wy",
        "小云源 · 网易云",
        "https://music.163.com/",
        "青听音源的小云线路：网易云全库检索，完整文件由青听音乐网关解析，标准到无损/Hi-Res按实际返回列出。",
    ),
    (
        "kw",
        "小窝源 · 酷我",
        "https://www.kuwo.cn/",
        "青听音源的小窝线路：酷我目录检索，完整文件由青听音乐网关解析；失败时回退同曲匹配。",
    ),
)
_QING_LINE_IDS = tuple(line_id for line_id, *_ in _QING_LINES)
_QING_LINE_METADATA = {
    line_id: {"name": name, "homepage": homepage, "description": desc}
    for line_id, name, homepage, desc in _QING_LINES
}
_UNSET = object()


class SourceConfigError(ValueError):
    """An invalid, unsupported or concurrently changed source configuration."""


def _text(value, name, maximum=2048, *, empty=True):
    if not isinstance(value, str) or len(value) > maximum:
        raise SourceConfigError(f"{name} 必须为不超过 {maximum} 字符的文本")
    if any(ord(char) < 32 and char not in "\n\t" or ord(char) == 127 for char in value):
        raise SourceConfigError(f"{name} 包含控制字符")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise SourceConfigError(f"{name} 含无效 Unicode") from None
    if not empty and not value.strip():
        raise SourceConfigError(f"{name} 不能为空")
    return value


def _boolean(value, name):
    if type(value) is not bool:
        raise SourceConfigError(f"{name} 必须为布尔值")
    return value


def _kind(value):
    if not isinstance(value, str) or value not in _KINDS:
        raise SourceConfigError("未知来源类型")
    return value


def validate_source_url(value, *, empty=False):
    """Pure URL data syntax; only guarded transport grants network permission.

    A literal local address in a configuration is not a permission to contact
    it. The production fetch path rejects non-public DNS/IPs without an
    internal, nonce-bound fixture lease. No configuration field enables one.
    """
    value = _text(value, "来源地址", 4096)
    if not value and empty:
        return ""
    if (not value or value != value.strip() or "\\" in value
            or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)):
        raise SourceConfigError("来源地址必须是无控制字符的 HTTP(S) 地址")
    try:
        parts = urlsplit(value)
        host = parts.hostname
        port = parts.port
        if (parts.scheme not in ("http", "https") or not host or parts.username is not None
                or parts.password is not None or parts.fragment or port == 0 or "%" in host):
            raise ValueError
        host = host.rstrip(".").lower()
        try:
            ipaddress.ip_address(host)
        except ValueError:
            ascii_host = host.encode("idna").decode("ascii")
            if (len(ascii_host) > 253 or any(not re.fullmatch(
                    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                    for label in ascii_host.split("."))):
                raise ValueError from None
    except (ValueError, UnicodeError):
        raise SourceConfigError("来源地址仅支持不含凭据的 HTTP(S) 地址") from None
    return value


def _json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise SourceConfigError("来源 JSON 含重复字段")
        result[key] = value
    return result


def _source_bytes(body):
    if isinstance(body, str):
        if len(body) > MAX_SOURCE_BYTES:
            raise SourceConfigError("来源配置超过元数据预算")
        try:
            body = body.encode("utf-8")
        except UnicodeError:
            raise SourceConfigError("来源配置必须为 UTF-8") from None
    length = body.nbytes if isinstance(body, memoryview) else len(body) if isinstance(body, (bytes, bytearray)) else None
    if length is None or length > MAX_SOURCE_BYTES:
        raise SourceConfigError("来源配置超过元数据预算或不是文本")
    return bytes(body)


def _json_load(body, *, metadata_comment=False):
    body = _source_bytes(body)
    try:
        text = body.decode("utf-8-sig").lstrip()
        if metadata_comment and text.startswith("/**"):
            end = text.find("*/")
            if end < 0 or end > 8192:
                raise SourceConfigError("来源说明注释未终止或过长")
            text = text[end + 2:].lstrip()
        result = json.loads(text, object_pairs_hook=_json_object,
                            parse_constant=lambda _: (_ for _ in ()).throw(SourceConfigError("不支持非有限数值")))
    except (ValueError, UnicodeError, RecursionError) as exc:
        if isinstance(exc, SourceConfigError):
            raise
        raise SourceConfigError("来源不是有效的有界 JSON 配置；不会执行脚本") from None

    def bounded(value, depth=0):
        if depth > 12:
            raise SourceConfigError("来源 JSON 嵌套过深")
        if isinstance(value, dict):
            if len(value) > 64:
                raise SourceConfigError("来源对象字段过多")
            for key, item in value.items():
                _text(key, "字段名", 128)
                bounded(item, depth + 1)
        elif isinstance(value, list):
            if len(value) > MAX_SOURCES:
                raise SourceConfigError("来源列表最多 64 项")
            for item in value:
                bounded(item, depth + 1)
        elif isinstance(value, str):
            _text(value, "配置文本", 8192)
        elif type(value) is float and not math.isfinite(value):
            raise SourceConfigError("不支持非有限数值")
        elif value is not None and type(value) not in (bool, int, float):
            raise SourceConfigError("不支持的配置值")
    bounded(result)
    return result


def _contact(value):
    value = _text(value, "联系地址", 512)
    if not value:
        return ""
    if value.startswith(("https://", "http://")):
        return validate_source_url(value)
    if not re.fullmatch(r"[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+", value):
        raise SourceConfigError("联系地址需为真实邮箱或公开网页")
    return value


def _config(provider, raw):
    if not isinstance(raw, dict):
        raise SourceConfigError("来源 config 必须为对象")
    if provider == "json":
        if set(raw) - _JSON_CONFIG:
            raise SourceConfigError("声明式 JSON 来源含不支持的配置或凭据字段")
        try:
            validator = importlib.import_module(".aggregation_json_provider", __package__).validate_json_source_config
            return validator(copy.deepcopy(raw)), True
        except (ImportError, AttributeError):
            raise SourceConfigError("声明式 JSON 来源适配器不可用") from None
        except (TypeError, ValueError) as exc:
            raise SourceConfigError(str(exc)) from None
    if provider == "opds":
        if set(raw) - _OPDS_CONFIG:
            raise SourceConfigError("OPDS 来源含不支持的配置或凭据字段")
        try:
            validator = importlib.import_module(".opds_provider", __package__).validate_opds_source_config
            return validator(copy.deepcopy(raw)), True
        except (ImportError, AttributeError):
            raise SourceConfigError("OPDS 来源适配器不可用") from None
        except (TypeError, ValueError) as exc:
            raise SourceConfigError(str(exc)) from None
    if provider == "gutenberg":
        if set(raw) - {"contact"}:
            raise SourceConfigError("Gutenberg 仅接受真实联系地址配置")
        try:
            validator = importlib.import_module(".book_providers", __package__).validate_gutenberg_source_config
            return validator(copy.deepcopy(raw)), True
        except (ImportError, AttributeError):
            raise SourceConfigError("Gutenberg 来源适配器不可用") from None
        except (TypeError, ValueError) as exc:
            raise SourceConfigError(str(exc)) from None
    if provider == "wikisource":
        try:
            validator = importlib.import_module(".wikisource_provider", __package__).validate_wikisource_config
            return validator(copy.deepcopy(raw)), True
        except (ImportError, AttributeError):
            raise SourceConfigError("维基文库来源适配器不可用") from None
        except (TypeError, ValueError) as exc:
            raise SourceConfigError(str(exc)) from None
    if provider == "qingmusic":
        if set(raw) - {"source_id", "search_function", "detail_function", "qualities"}:
            raise SourceConfigError("青听来源说明含不支持字段")
        source_id = _text(raw.get("source_id", ""), "原来源标识", 64, empty=False)
        if not _ID.fullmatch(source_id):
            raise SourceConfigError("无效的原来源标识")
        values = dict(source_id=source_id)
        for field in ("search_function", "detail_function"):
            value = _text(raw.get(field, ""), field, 96)
            if value and not _FUNCTION.fullmatch(value):
                raise SourceConfigError("来源函数名不是声明式符号")
            values[field] = value
        qualities = raw.get("qualities", [])
        if not isinstance(qualities, (list, tuple)) or len(qualities) > 32:
            raise SourceConfigError("音质标签过多")
        values["qualities"] = [_text(value, "音质标签", 64, empty=False) for value in qualities]
        if sys.modules.get(f"{__package__}.qing_music_provider", True) is None:
            raise SourceConfigError("青听线路适配器不可用")
        return values, source_id in _QING_LINE_IDS
    if raw:
        raise SourceConfigError("该内置来源不接受额外配置")
    return {}, True


def builtin_sources(kind=None):
    """Fresh local descriptions, never network availability claims."""
    if kind is not None:
        _kind(kind)
    data = (
        ("commons_music", "Wikimedia Commons", "music", "https://commons.wikimedia.org/", "公开音频与逐项许可；实际格式和访问状态按结果显示。"),
        ("archive_music", "Internet Archive 音频", "music", "https://archive.org/", "公开音频档案；部分作品或文件可能受限。"),
        ("incompetech_music", "Incompetech 原创音乐", "music", "https://incompetech.com/", "无需账号的完整 MP3，CC BY 4.0 需署名；免费源不提供无损 WAV。"),
        ("bilibili_music", "哔哩哔哩音乐音轨", "music", "https://www.bilibili.com/", "无需账号的公开音乐视频音轨；仅保存实际可用的完整 AAC，不标为无损。"),
        ("netease_music", "网易云音乐（公开免费曲目）", "music", "https://music.163.com/", "无需账号的实际免费完整曲目；会员、试听和受限条目按来源状态显示。"),
        ("ccmixter_music", "ccMixter", "music", "https://ccmixter.org/", "无需账号的公开混音音乐；逐曲核对许可、实际格式与完整文件。"),
        ("podcast_rss", "公开播客与有声书 (RSS)", "music", "https://podcasts.apple.com/", "无需账号的公开播客与有声书 RSS；直接解析 <enclosure> 中的 MP3/M4A 单集音频。"),
        ("gutenberg", "Project Gutenberg", "ebooks", "https://www.gutenberg.org/", "无需账号的公开索引与官方列名镜像文件；可选真实联系地址使用 OPDS。"),
        ("standard_ebooks", "Standard Ebooks", "ebooks", "https://standardebooks.org/", "无需账号的官方公共书目与真实开放格式；按用户操作检索。"),
        ("archive_books", "Internet Archive 电子书", "ebooks", "https://archive.org/", "公开书目与实际开放文件；元数据公开不等于可下载。"),
        ("wikisource", "维基文库", "ebooks", "https://zh.wikisource.org/", "无需账号的中文公开原著；按实际可导出的 EPUB 保存。"),
        ("openstax_books", "OpenStax 开放教材", "ebooks", "https://openstax.org/", "无需账号的开放教材；仅按实际公开授权的完整 PDF 保存。"),
        ("openalex_books", "OpenAlex 开放图书", "ebooks", "https://openalex.org/", "开放获取图书索引；只列经应用下载器预下载校验的完整 PDF。"),
        ("doab_books", "DOAB 开放学术图书", "ebooks", "https://directory.doabooks.org/", "开放获取学术专著目录；仅列出声明为开放获取的 PDF / EPUB。"),
        ("arxiv_books", "arXiv 开放预印本", "ebooks", "https://arxiv.org/", "开放获取科研论文与专著预印本；提供官方 PDF 下载。"),
        ("zlibrary", "Z-Library（用户指定站点）", "ebooks", "https://z-lib.mx/", "身份未独立确认，实际搜索使用 z-lib.id；匿名仅书目，下载需在来源连接中自行登录。"),
    )
    result = []
    for identifier, name, item_kind, homepage, description in data:
        if kind is not None and kind != item_kind:
            continue
        result.append(dict(id=identifier, name=name, kind=item_kind, provider=identifier,
                           enabled=True, deleted=False, builtin=True,
                           status="ready", source_url="",
                           homepage=homepage, description=description,
                           config={"contact": ""} if identifier == "gutenberg"
                           else {"language": "zh"} if identifier == "wikisource" else {}))
    if kind in (None, "music"):
        # The QingTing lines the user explicitly imported; implemented against
        # fixed public catalogue endpoints rather than the app's private callbacks.
        for position, source_id in enumerate(_QING_LINE_IDS):
            meta = _QING_LINE_METADATA[source_id]
            result.insert(position, dict(id="qing_" + source_id, name=meta["name"], kind="music",
                                        provider="qingmusic", enabled=True, deleted=False, builtin=True,
                                        status="ready", source_url=MUSIC_SOURCE_URLS[0], homepage=meta["homepage"],
                                        description=meta["description"],
                                        config={"source_id": source_id, "search_function": "",
                                                "detail_function": "", "qualities": []}))
    return tuple(result)


_BUILTIN_KEYS_CACHE: dict[str, str] | None = None
_BUILTIN_KEYS_LOCK = threading.Lock()
globals().pop("_BUILTIN_KEYS", None)


def _builtin_keys() -> dict[str, str]:
    global _BUILTIN_KEYS_CACHE
    cached = _BUILTIN_KEYS_CACHE
    if cached is not None:
        return cached
    with _BUILTIN_KEYS_LOCK:
        if _BUILTIN_KEYS_CACHE is None:
            _BUILTIN_KEYS_CACHE = {row["id"]: row["kind"] for row in builtin_sources()}
        return _BUILTIN_KEYS_CACHE


def __getattr__(name: str):
    if name == "_BUILTIN_KEYS":
        keys = _builtin_keys()
        globals()["_BUILTIN_KEYS"] = keys
        return keys
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _safe_legacy_config(provider, raw):
    """Preserve inert incompatible records, never unknown credential/script keys."""
    builtin_keys = _builtin_keys()
    allowed = (_JSON_CONFIG if provider == "json" else _OPDS_CONFIG if provider == "opds"
               else {"language"} if provider == "wikisource" else {"contact"} if provider == "gutenberg"
               else {"source_id", "search_function", "detail_function", "qualities"} if provider == "qingmusic"
               else set() if provider in builtin_keys else None)
    if not isinstance(raw, dict) or allowed is None or set(raw) - allowed:
        raise SourceConfigError("来源配置含不支持的字段，原文件保持")
    if provider == "json":
        # JSON was already adapter-validated in v0.28. Only identity/common
        # incompatibilities may be retained; never launder credentialed URLs,
        # unsupported mappings or a newly invalid JSON network configuration.
        _config(provider, raw)
    elif provider == "opds":
        validate_source_url(raw.get("feed_url", ""))
        _contact(raw.get("contact", ""))
        _boolean(raw.get("public_acquisition", False), "公开获取策略")
        template = _text(raw.get("search_template", ""), "搜索模板", 4096)
        if template:
            validate_source_url(template)
            if urlsplit(raw["feed_url"]).scheme == "https" and urlsplit(template).scheme != "https":
                raise SourceConfigError("来源配置不能降低 HTTPS 安全性，原文件保持")
    elif provider == "gutenberg":
        _contact(raw.get("contact", ""))
    try:
        serialized = json.dumps(raw, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError):
        raise SourceConfigError("来源配置不是有界纯数据，原文件保持") from None
    return _json_load(serialized)


def _retired_config(raw):
    """Inert bounded leftovers of a removed adapter; never credentials or code."""
    if not isinstance(raw, dict):
        return {}
    keep = {}
    for key in ("language", "contact"):
        value = raw.get(key)
        if isinstance(value, str) and len(value) <= 512 and not any(ord(char) < 32 for char in value):
            keep[key] = value
    return keep


def _validated_source(source, *, kind=None, retain_incompatible=False):
    if not isinstance(source, dict) or set(source) - _COMMON:
        raise SourceConfigError("来源必须为声明式对象，不能含脚本、凭据或未知字段")
    source = copy.deepcopy(source)
    identifier = _text(source.get("id", ""), "来源标识", 64, empty=False)
    if not _ID.fullmatch(identifier):
        raise SourceConfigError("来源标识仅支持字母、数字、点、短横线和下划线")
    item_kind = _kind(source.get("kind", kind))
    if kind is not None and item_kind != _kind(kind):
        raise SourceConfigError("来源类型与当前工作区不符")
    builtin_keys = _builtin_keys()
    provider = _text(source.get("provider", ""), "来源适配器", 64, empty=False)
    retired = provider not in {*builtin_keys, "json", "opds", "qingmusic"}
    if retired and not retain_incompatible:
        raise SourceConfigError("不支持的来源适配器；不会执行外部脚本")
    reserved_mismatch = (
        identifier in builtin_keys and (provider != identifier or item_kind != builtin_keys[identifier])
        or provider in builtin_keys and (provider != identifier or item_kind != builtin_keys[provider]))
    if provider == "qingmusic" and identifier.startswith("qing_"):
        # QingTing line rows keep their declared id while the adapter name stays
        # "qingmusic"; the line identity lives in config["source_id"].
        reserved_mismatch = False
    if (provider == "opds" and item_kind != "ebooks"
            or provider == "qingmusic" and item_kind != "music"):
        raise SourceConfigError("来源类型或保留标识不匹配")
    issue = ""
    name = _text(source.get("name", identifier), "来源名称", 128, empty=False)
    description = _text(source.get("description", ""), "来源说明")
    config_validated = False
    try:
        if retired:
            raise SourceConfigError("来源适配器已移除")
        config, ready = _config(provider, source.get("config", {}))
        config_validated = True
        if reserved_mismatch:
            raise SourceConfigError("来源类型或保留标识不匹配")
        if provider in ("json", "opds") and not _PROVIDER_ID.fullmatch(identifier):
            raise SourceConfigError("JSON/OPDS 来源标识须以小写字母开头，且只含小写字母、数字、点、短横线和下划线")
        if provider == "json" and any(ord(char) < 32 for char in name + description):
            raise SourceConfigError("JSON 来源名称和说明不能包含换行或控制字符")
    except SourceConfigError:
        if retired:
            # A removed adapter (e.g. an older build's "shuge") must not make the
            # whole store unreadable: retain the row inert and disabled.
            config = _retired_config(source.get("config", {}))
            ready = False
            issue = "旧版来源适配器已移除，记录保留为停用；可删除或忽略。"
        elif not retain_incompatible or provider == "json" and not config_validated:
            raise
        else:
            config = _safe_legacy_config(provider, source.get("config", {}))
            ready = False
            issue = ("此标识与新增内置来源冲突，原自定义配置已保留并停用；请为自定义来源选择新标识。"
                     if reserved_mismatch else "来源标识与适配器不兼容，请使用小写字母开头的标识重新接入。"
                     if not _PROVIDER_ID.fullmatch(identifier)
                     else "来源配置与适配器不兼容，已停用；请检查接口、联系地址或搜索模板。")
    homepage = source.get("homepage", "")
    if provider == "qingmusic":
        if ready:
            issue = ""
            meta = _QING_LINE_METADATA.get(config.get("source_id", ""))
            if meta:
                name = meta["name"]
                description = meta["description"]
                homepage = meta["homepage"]
        elif config.get("source_id") == "bili":
            issue = "哔哩哔哩线路由内置「哔哩哔哩音乐音轨」来源提供，无需重复启用。"
        else:
            issue = "该青听线路需要原应用内置签名，本版暂未接通；可用小云源、小Q源、小狗源、小窝源。"
    deleted = _boolean(source.get("deleted", False), "删除标记")
    enabled = _boolean(source.get("enabled", True), "启用状态") and ready and not deleted
    return dict(id=identifier, name=name,
                kind=item_kind, provider=provider, enabled=enabled, deleted=deleted,
                builtin=identifier in builtin_keys, status="ready" if ready else "needs_config",
                source_url=validate_source_url(source.get("source_url", ""), empty=True),
                homepage=validate_source_url(homepage, empty=True),
                description=description, config=config, issue=issue)


def validate_source(source, *, kind=None):
    """Strict validation for new/edited sources, using adapter-owned constraints."""
    return _validated_source(source, kind=kind)


def _sources(values, *, kind=None, retain_incompatible=False):
    if not isinstance(values, (list, tuple)) or len(values) > MAX_SOURCES:
        raise SourceConfigError("来源列表最多 64 项")
    result, seen = [], set()
    for value in values:
        item = _validated_source(value, kind=kind, retain_incompatible=retain_incompatible)
        key = item["kind"], item["id"]
        if key in seen:
            raise SourceConfigError("来源标识重复")
        seen.add(key)
        result.append(item)
    return tuple(result)


def merge_sources(current, incoming):
    """Keep existing user choices/configuration; imports only append new IDs."""
    current, incoming = _sources(current, retain_incompatible=True), _sources(incoming)
    keys = {(row["kind"], row["id"]) for row in current}
    result = list(current)
    result.extend(row for row in incoming if (row["kind"], row["id"]) not in keys)
    if len(result) > MAX_SOURCES:
        raise SourceConfigError("来源已达 64 项；不会删除已有来源以腾出容量")
    return tuple(copy.deepcopy(result))


@dataclass(frozen=True)
class SourcePreview:
    sources: tuple[dict, ...] = ()
    warnings: tuple[str, ...] = ()
    source_url: str = ""
    format: str = ""

    def to_dict(self):
        return dict(sources=copy.deepcopy(list(self.sources)), warnings=list(self.warnings),
                    source_url=self.source_url, format=self.format)


def _opds_preview(body, source_url):
    if not source_url:
        raise SourceConfigError("OPDS Feed 预览需明确的来源地址")
    identifier = "opds_" + hashlib.sha256(source_url.encode("utf-8")).hexdigest()[:16]
    try:
        parser = importlib.import_module(".opds_provider", __package__).validate_opds_source
        page = parser(body, source_url, provider_id=identifier, limit=1)
    except ImportError:
        raise SourceConfigError("OPDS 适配器不可用") from None
    except (TypeError, ValueError) as exc:
        raise SourceConfigError(str(exc)) from None
    parts = urlsplit(source_url)
    row = dict(id=identifier, name="OPDS · " + (parts.hostname or "")[:96], kind="ebooks",
               provider="opds", enabled=True, source_url=source_url,
               homepage=f"{parts.scheme}://{parts.netloc}/", description="用户明确导入的 OPDS Feed；格式和访问状态以实际链接为准。",
               config={"feed_url": source_url})
    warnings = tuple(_text(value, "来源提示") for value in page.warnings)
    return SourcePreview(_sources([row], kind="ebooks"), warnings, source_url, "opds_feed")


def parse_source_preview(body, *, kind, source_url=""):
    """Pure preview of JSON data; no save, provider execution or network access."""
    _kind(kind)
    source_url = validate_source_url(source_url, empty=True)
    body = _source_bytes(body)
    if body.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"<"):
        if kind != "ebooks":
            raise SourceConfigError("只有电子书来源支持有界 OPDS Feed")
        return _opds_preview(body, source_url)
    data = _json_load(body, metadata_comment=True)
    if not isinstance(data, dict):
        raise SourceConfigError("来源配置顶层必须为对象")
    if kind == "ebooks" and ("publications" in data or "navigation" in data):
        if "authentication" in data:
            raise SourceConfigError("登录说明不作为公开 OPDS 来源启用")
        return _opds_preview(body, source_url)
    if "lines" in data:
        if kind != "music" or set(data) != {"lines"} or not isinstance(data["lines"], list):
            raise SourceConfigError("青听来源说明仅适用于音乐，且不得含脚本")

        rows, warnings = [], []
        for line in data["lines"]:
            if (not isinstance(line, dict)
                    or set(line) - {"id", "name", "enabled", "searchApi", "detailApi", "levels", "qualitys"}):
                raise SourceConfigError("青听来源说明含未支持字段；不会执行脚本")
            source_id = _text(line.get("id", ""), "原来源标识", 64, empty=False)
            if not _ID.fullmatch(source_id) or len(source_id) > 59:
                raise SourceConfigError("无效的原来源标识")
            declared = _boolean(line.get("enabled", True), "声明启用状态")
            functions = {}
            for field in ("searchApi", "detailApi"):
                value = _text(line.get(field, ""), field, 96)
                if value and not _FUNCTION.fullmatch(value):
                    raise SourceConfigError("来源函数名不是声明式符号")
                functions[field] = value
            levels = line.get("levels", line.get("qualitys", []))
            if not isinstance(levels, (list, tuple)) or len(levels) > 32:
                raise SourceConfigError("音质标签过多")
            levels = [_text(level, "音质标签", 64, empty=False) for level in levels]
            if source_id not in _QING_LINE_IDS:
                warnings.append("「%s」线路需要原应用内置签名，本版暂未接通，已保留为停用说明；"
                                "小云源、小Q源、小狗源、小窝源已接通。"
                                % _text(line.get("name", source_id), "线路名", 64))
                rows.append(dict(id="qing_" + source_id, name=line.get("name", source_id), kind="music",
                                 provider="qingmusic", enabled=False, source_url=source_url,
                                 description="该青听线路需要原应用内置签名，本版暂未接通。",
                                 config=dict(source_id=source_id, search_function=functions["searchApi"],
                                             detail_function=functions["detailApi"], qualities=levels)))
                continue
            meta = _QING_LINE_METADATA[source_id]
            rows.append(dict(id="qing_" + source_id, name=meta["name"], kind="music",
                             provider="qingmusic", enabled=declared, source_url=source_url,
                             homepage=meta["homepage"], description=meta["description"],
                             config=dict(source_id=source_id, search_function=functions["searchApi"],
                                         detail_function=functions["detailApi"], qualities=levels)))
        if any(row["id"] in {"qing_" + line_id for line_id in _QING_LINE_IDS} for row in rows) and not warnings:
            warnings.append("已接通小云源、小Q源、小狗源、小窝源；完整文件经公开聚合接口解析，"
                            "链接有效期与地区可用性由来源决定。")
        sources = _sources(rows, kind=kind)
        return SourcePreview(sources, tuple(warnings), source_url, "qingmusic_metadata")
    if "sources" in data:
        if set(data) - {"schema", "sources"} or data.get("schema", SCHEMA) not in _READ_SCHEMAS:
            raise SourceConfigError("不支持的来源配置版本或字段")
        sources = _sources(data["sources"], kind=kind)
    elif "provider" in data:
        sources = _sources([data], kind=kind)
    else:
        raise SourceConfigError("未识别的声明式来源配置；不支持执行脚本")
    return SourcePreview(sources, (), source_url, "declarative_json")


def fetch_source_preview(url, *, kind, fetch=None, cancel=None, timeout=25, proxy=None):
    """Explicit guarded metadata operation; callers should run it off the GUI thread."""
    url = validate_source_url(url)
    _kind(kind)
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout) or not 0 < timeout <= 60):
        raise SourceConfigError("无效的来源类型或请求时间预算")
    if fetch is None:
        fetch = importlib.import_module(".aggregation_http", __package__).fetch_document
    if not callable(fetch):
        raise SourceConfigError("来源传输器无效")
    response = fetch(url, referer="", cancel=cancel, timeout=timeout,
                     max_bytes=MAX_SOURCE_BYTES, proxy=proxy)
    final_url = validate_source_url(getattr(response, "url", url))
    if urlsplit(url).scheme == "https" and urlsplit(final_url).scheme != "https":
        raise SourceConfigError("来源预览不能降低 HTTPS 安全性")
    return parse_source_preview(response.body, kind=kind, source_url=final_url)


class SourceRegistry:
    def __init__(self, kind, *, fetch=None, sources=None):
        _kind(kind)
        if fetch is not None and not callable(fetch):
            raise SourceConfigError("来源传输器无效")
        self.kind, self.fetch = kind, fetch
        values = builtin_sources(kind) if sources is None else sources
        self._sources = tuple(row for row in _sources(values, retain_incompatible=True) if row["kind"] == kind)
        self._providers_cache = None
        self._provider_lock = threading.RLock()
        self._diagnostics = []
        for row in self._sources:
            if row.get("issue") and not row["deleted"]:
                self._record_issue(row, "configuration", row["issue"])

    def sources(self):
        return copy.deepcopy(self._sources)

    def _record_issue(self, row, stage, message):
        value = dict(provider_id=row["id"], kind=self.kind, stage=stage, message=message[:256])
        if value not in self._diagnostics:
            self._diagnostics.append(value)

    def diagnostics(self):
        """Pure safe descriptions; never expose arbitrary constructor exceptions."""
        with self._provider_lock:
            return tuple(copy.deepcopy(self._diagnostics))

    def providers(self):
        # A provider can retain bounded search-derived options. Detail must see
        # that same instance rather than a freshly constructed empty cache.
        with self._provider_lock:
            if self._providers_cache is None:
                self._providers_cache = self._make_providers()
            return self._providers_cache

    def _make_providers(self):
        from .aggregation_models import ProviderInfo

        result = []
        factories = {
            "commons_music": (".music_providers", "CommonsMusicProvider"),
            "archive_music": (".music_providers", "ArchiveMusicProvider"),
            "incompetech_music": (".incompetech_music_provider", "IncompetechMusicProvider"),
            "bilibili_music": (".bilibili_music_provider", "BilibiliMusicProvider"),
            "netease_music": (".netease_music_provider", "NetEaseMusicProvider"),
            "ccmixter_music": (".ccmixter_music_provider", "CcMixterMusicProvider"),
            "podcast_rss": (".podcast_provider", "PodcastRssProvider"),
            "gutenberg": (".book_providers", "GutenbergProvider"),
            "standard_ebooks": (".book_providers", "StandardEbooksProvider"),
            "archive_books": (".book_providers", "ArchiveBooksProvider"),
            "wikisource": (".wikisource_provider", "WikisourceProvider"),
            "openstax_books": (".openstax_provider", "OpenStaxBooksProvider"),
            "openalex_books": (".openalex_provider", "OpenAlexBooksProvider"),
            "doab_books": (".open_books_ext", "DoabBooksProvider"),
            "arxiv_books": (".open_books_ext", "ArxivBooksProvider"),
            "zlibrary": (".zlib_provider", "ZLibraryProvider"),
            "opds": (".opds_provider", "OpdsProvider"),
            "json": (".aggregation_json_provider", "JsonApiProvider"),
            "qingmusic": (".qing_music_provider", "QingLineProvider"),
        }
        for row in self._sources:
            if not row["enabled"] or row["deleted"] or row["status"] != "ready":
                continue
            try:
                module, name = factories[row["provider"]]
                factory = getattr(importlib.import_module(module, __package__), name)
                kwargs = copy.deepcopy(row["config"])
                if row["provider"] == "json":
                    kwargs.update(provider_id=row["id"], name=row["name"], kind=self.kind,
                                  homepage=row["homepage"], description=row["description"], enabled=True)
                elif row["provider"] == "opds":
                    kwargs.update(provider_id=row["id"], name=row["name"])
                elif row["provider"] == "qingmusic":
                    kwargs = dict(source_id=kwargs.get("source_id", ""), provider_id=row["id"],
                                  name=row["name"], homepage=row["homepage"],
                                  description=row["description"], gateway=True)
                provider = factory(fetch=self.fetch, **kwargs)
                if (type(provider.info) is not ProviderInfo or provider.info.id != row["id"]
                        or provider.info.kind != self.kind or not provider.info.enabled):
                    raise SourceConfigError("来源返回不兼容的身份或启用状态")
            except Exception:
                # Constructors are trusted, inert adapters, yet one optional
                # source must not make every working source disappear. Do not
                # put arbitrary exception text, URLs or credentials in the UI.
                row.update(enabled=False, status="needs_config", issue="来源初始化失败，已跳过；请修改配置或恢复此来源。")
                self._record_issue(row, "construction", row["issue"])
                continue
            result.append(provider)
        return tuple(result)


class SourceStore:
    """Explicit application directory, fixed filename and atomic confirmed save."""

    def __init__(self, root):
        self.root = Path(root)
        if not self.root.is_absolute():
            raise SourceConfigError("来源存储需明确的应用绝对目录")
        self.path = self.root / STORE_FILENAME
        self._loaded = _UNSET

    def _read(self):
        if self.root.is_symlink() or self.path.is_symlink():
            raise SourceConfigError("来源存储不能经过符号链接")
        try:
            if not self.path.exists():
                return None, ()
            if not self.path.is_file() or self.path.stat().st_size > MAX_SOURCE_BYTES:
                raise SourceConfigError("来源存储不是有界文件")
            raw = None
            for attempt in range(4):
                try:
                    raw = self.path.read_bytes()
                    break
                except OSError as exc:
                    # Another program (indexer/AV) briefly holds the file: retry
                    # instead of declaring the store damaged.
                    if getattr(exc, "winerror", None) in (32, 33) and attempt < 3:
                        time.sleep(0.25)
                        continue
                    raise
            data = _json_load(raw)
            if not isinstance(data, dict) or set(data) != {"schema", "sources"} or data["schema"] not in _READ_SCHEMAS:
                raise SourceConfigError("来源存储结构或版本无效")
            return raw, _sources(data["sources"], retain_incompatible=True)
        except OSError as exc:
            raise SourceConfigError("无法读取来源存储") from exc

    def load(self):
        raw, current = self._read()
        self._loaded = raw
        # A valid user inventory at capacity stays readable. New defaults may
        # fill spare slots; they never evict an existing custom/deleted record.
        keys = {(row["kind"], row["id"]) for row in current}
        additions = [row for row in builtin_sources() if (row["kind"], row["id"]) not in keys]
        return tuple(copy.deepcopy(list(current) + additions[:MAX_SOURCES - len(current)]))

    def merge(self, incoming):
        return merge_sources(self.load(), incoming)

    def save(self, sources):
        current_raw, _ = self._read()  # A damaged existing file is never overwritten.
        if self._loaded is not _UNSET and current_raw != self._loaded:
            raise SourceConfigError("来源配置已被其他操作修改，请重新载入")
        rows = list(_sources(sources, retain_incompatible=True))
        keys = {(row["kind"], row["id"]) for row in rows}
        for builtin in builtin_sources():
            if (builtin["kind"], builtin["id"]) not in keys and len(rows) < MAX_SOURCES:
                builtin.update(deleted=True, enabled=False)
                rows.append(builtin)
        rows = _sources(rows, retain_incompatible=True)
        raw = (json.dumps(dict(schema=SCHEMA, sources=rows), ensure_ascii=False, indent=2,
                          allow_nan=False) + "\n").encode("utf-8")
        if len(raw) > MAX_SOURCE_BYTES:
            raise SourceConfigError("来源存储超过字节预算")
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            if self.root.is_symlink() or self.path.is_symlink():
                raise SourceConfigError("来源存储不能经过符号链接")
            latest_raw, _ = self._read()
            if latest_raw != current_raw:
                raise SourceConfigError("保存期间来源配置变化，原文件保持")
            # durable keeps the previous good version as .bak (never a damaged one).
            durable.atomic_write_text(self.path, raw.decode("utf-8"), keep_bak=0)
            self._loaded = raw
        except OSError as exc:
            raise SourceConfigError("无法原子保存来源配置，原文件保持") from exc
        return copy.deepcopy(rows)

    def repair(self):
        """Explicit user action: set an unreadable store aside (.bad) and rebuild
        from its .bak when usable, else from builtins. Never silently invoked."""
        try:
            self._read()
            return False
        except SourceConfigError:
            pass
        rows = None
        try:
            bak = durable.bak_path(self.path)
            if bak.is_file():
                data = _json_load(bak.read_bytes())
                if isinstance(data, dict) and set(data) == {"schema", "sources"} and data["schema"] in _READ_SCHEMAS:
                    rows = list(_sources(data["sources"], retain_incompatible=True))
        except (OSError, SourceConfigError, ValueError, TypeError):
            rows = None
        durable.set_aside(self.path)
        self._loaded = _UNSET
        self.save(rows if rows is not None else [])
        return True

