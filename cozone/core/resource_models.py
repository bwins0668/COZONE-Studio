"""Immutable resource-search interchange types; no settings, network or Qt imports.

Search metadata is deliberately separate from TaskSpec and the downloaded-file library.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib

from .torrent_meta import parse_magnet

MAX_SOURCES = 64
MAX_RESULTS = 5000
MAX_PER_SOURCE = 1000
MAX_DOWNLOAD_MAGNET = 8192
DEFAULT_SLOW_KIB = 256


@dataclass(frozen=True)
class ApiMapping:
    name: str = ""
    list_path: str = "data.list"
    title_field: str = "title"
    size_field: str = "size"
    hash_field: str = "hash"
    date_field: str = "date"
    total_field: str = ""
    code_field: str = ""
    success_value: str = ""
    page_size: int = 20
    id_field: str = ""
    detail_url_template: str = ""
    hot_field: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict) -> "ApiMapping":
        if not isinstance(value, dict):
            raise ValueError("API字段映射必须是对象")
        known = {k: v for k, v in value.items() if k in cls.__dataclass_fields__}
        size = known.get("page_size", 20)
        if type(size) is not int or not 1 <= size <= MAX_PER_SOURCE:
            raise ValueError("API每页数量无效")
        if any(not isinstance(v, str) or len(v) > 8192 for k, v in known.items() if k != "page_size"):
            raise ValueError("API映射文本无效")
        return cls(**known)


@dataclass(frozen=True)
class ResourceSource:
    id: str
    name: str
    search_url: str
    enabled: bool = True
    needs_proxy: bool = False
    division: str = ""
    next_page: str = ""
    web2: str = "FALSE"
    encoding: str = "UrlEncode"
    is_api: bool = False
    navigation_url: str = ""
    fixed_rules: bool | None = None
    api: ApiMapping | None = None
    note: str = ""

    @property
    def browser_required(self) -> bool:
        return self.web2.split("/", 1)[0].strip().upper() == "TRUE"

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict) -> "ResourceSource":
        if not isinstance(value, dict):
            raise ValueError("资源库规则必须是对象")
        known = {k: v for k, v in value.items() if k in cls.__dataclass_fields__}
        for key in ("id", "name", "search_url"):
            if not isinstance(known.get(key), str) or not known[key].strip():
                raise ValueError("资源库缺少必要字段")
        for key, v in known.items():
            if key in ("enabled", "needs_proxy", "is_api"):
                if type(v) is not bool:
                    raise ValueError("资源库开关必须是布尔值")
            elif key == "fixed_rules":
                if v is not None and type(v) is not bool:
                    raise ValueError("固定规则开关无效")
            elif key == "api":
                if v is not None:
                    known[key] = ApiMapping.from_dict(v)
            elif not isinstance(v, str) or len(v) > 16384 or "\x00" in v:
                raise ValueError("资源库字段过长或含无效字符")
        return cls(**known)


@dataclass(frozen=True)
class ResourceHit:
    source_id: str
    title: str
    magnet: str = ""
    detail_url: str = ""
    size_bytes: int | None = None
    date_text: str = ""
    source_name: str = ""
    raw_size: str = ""
    sources: tuple[str, ...] = ()
    # Logical selections can survive detail resolution and cross-source merging.
    # These are UI aliases, not proof for merging unrelated BT hashes.
    origin_keys: tuple[str, ...] = ()

    @property
    def info_hash(self) -> str:
        try:
            return parse_magnet(self.magnet).ident if self.magnet else ""
        except (ValueError, TypeError):
            return ""

    @property
    def downloadable(self) -> bool:
        return bool(self.info_hash)

    @property
    def key(self) -> str:
        ident = self.info_hash
        if ident:
            return "bt:" + ident
        raw = self.source_id + "\n" + self.detail_url + "\n" + self.title
        return "result:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict:
        value = asdict(self)
        value["sources"] = list(self.sources)
        value["origin_keys"] = list(self.origin_keys)
        return value

    @classmethod
    def from_dict(cls, value: dict) -> "ResourceHit":
        if not isinstance(value, dict):
            raise ValueError("搜索结果必须是对象")
        known = {k: v for k, v in value.items() if k in cls.__dataclass_fields__}
        for key in ("source_id", "title", "magnet", "detail_url", "date_text", "source_name", "raw_size"):
            v = known.get(key, "")
            if not isinstance(v, str) or len(v) > (65536 if key == "magnet" else 16384) or "\x00" in v:
                raise ValueError("搜索结果文本无效")
        size = known.get("size_bytes")
        if size is not None and (type(size) is not int or size < 0 or size > 2**63 - 1):
            raise ValueError("资源大小无效")
        sources = known.get("sources", ())
        if not isinstance(sources, (tuple, list)) or len(sources) > MAX_SOURCES or any(not isinstance(s, str) or len(s) > 256 for s in sources):
            raise ValueError("资源来源无效")
        known["sources"] = tuple(sources)
        origins = known.get("origin_keys", ())
        if (not isinstance(origins, (tuple, list)) or len(origins) > 256
                or any(not isinstance(key, str) or len(key) > 256 or "\x00" in key for key in origins)):
            raise ValueError("资源选择标识无效")
        known["origin_keys"] = tuple(dict.fromkeys(origins))
        return cls(**known)


@dataclass(frozen=True)
class SearchPage:
    source_id: str
    hits: tuple[ResourceHit, ...] = ()
    page: int = 1
    has_more: bool = False
    total: int | None = None
    error: str = ""
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class SearchOptions:
    exact: bool = False
    regex: str = ""
    minimum_size: int = 0
    include_unknown_size: bool = True
    deduplicate: bool = True
    exclude_words: tuple[str, ...] = ()
    sort_by: str = "relevance"  # relevance/title/size/date
    descending: bool = False
    max_results: int = MAX_RESULTS
    maximum_size: int | None = None
    date_after: str = ""
    date_before: str = ""
    formats: tuple[str, ...] = ()


@dataclass(frozen=True)
class FetchResponse:
    url: str
    status: int
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def text(self) -> str:
        content_type = self.headers.get("content-type", "")
        charset = "utf-8-sig"
        if "charset=" in content_type.lower():
            charset = content_type.lower().split("charset=", 1)[1].split(";", 1)[0].strip(' \"\'')
        try:
            return self.body.decode(charset, errors="replace")
        except LookupError:
            return self.body.decode("utf-8-sig", errors="replace")


@dataclass(frozen=True)
class Catalog:
    sources: tuple[ResourceSource, ...] = ()
    metadata: dict[str, str] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class ResourceAdmission:
    key: str
    status: str  # added/requeued/already_queued/cancelled/refused/importing
    task_id: str = ""
    reason: str = ""


def source_id(name: str) -> str:
    return "source-" + hashlib.sha256(name.strip().casefold().encode("utf-8")).hexdigest()[:16]
