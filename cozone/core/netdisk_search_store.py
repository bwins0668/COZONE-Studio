"""Persistent storage for Netdisk aggregation search sources (isolated in netdisk_sources.json)."""
from __future__ import annotations

from dataclasses import dataclass, replace
from .legacy_names import legacy_schema
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
from typing import Iterable
from urllib.parse import urlsplit, urlunsplit

from .netdisk_search_models import (
    ALL_NETDISK_FILTER_PLATFORMS,
    ALL_SEARCH_PLATFORMS,
    MAX_NETDISK_SOURCES,
    SOURCE_KINDS,
    NetdiskSource,
)
from .settings import app_dir

STORE_FILENAME = "netdisk_sources.json"
STORE_SCHEMA = 4

SOURCE_PACK_SCHEMA = "cozone.netdisk-source-pack.v1"
MAX_SOURCE_PACK_BYTES = 512 * 1024
MAX_HISTORY = 10
_PACK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_PRIVATE_ENDPOINT_KINDS = frozenset(("custom_json", "pansou_api"))


def default_netdisk_sources() -> tuple[NetdiskSource, ...]:
    """Live-verified no-proxy domestic netdisk sources enabled out-of-the-box; proxy/local templates stay optional."""
    return (
        NetdiskSource(
            id="pansearch_me",
            name="PanSearch 网盘直连（免代理）",
            kind="pansearch_web",
            endpoint="https://www.pansearch.me/search",
            channels=(),
            platforms=("quark", "baidu", "aliyun", "uc", "pan123", "xunlei"),
            enabled=True,
            needs_proxy=False,
            note="国内免代理直连（约 1 秒返回），覆盖百度 / 夸克 / 阿里 / UC / 123 / 迅雷云盘",
        ),
        NetdiskSource(
            id="pansou_public",
            name="PanSou 公益聚合节点（免代理 · 全平台）",
            kind="pansou_api",
            endpoint="https://so.252035.xyz/api/search",
            channels=(),
            platforms=ALL_SEARCH_PLATFORMS,
            enabled=True,
            needs_proxy=False,
            note="公开 PanSou 聚合接口（约 4~15 秒），一次并发聚合夸克 / 百度 / 阿里 / UC / 123 / 迅雷 / 磁力",
        ),
        NetdiskSource(
            id="mpyit_wp",
            name="殁漂遥软件库（免代理 · 城通/夸克/迅雷）",
            kind="wp_json",
            endpoint="https://www.mpyit.com/wp-json/wp/v2/posts",
            channels=(),
            platforms=ALL_NETDISK_FILTER_PLATFORMS,
            enabled=True,
            needs_proxy=False,
            note="国内绿色软件源（WordPress REST），高频包含免登直下城通网盘、夸克与迅雷链接",
        ),
        NetdiskSource(
            id="ghxi_wp",
            name="果核剥壳软件库（免代理 · 软件/工具）",
            kind="wp_json",
            endpoint="https://www.ghxi.com/wp-json/wp/v2/posts",
            channels=(),
            platforms=ALL_NETDISK_FILTER_PLATFORMS,
            enabled=True,
            needs_proxy=False,
            note="国内精品绿色软件与工具索引（WordPress REST），覆盖夸克 / 迅雷 / 百度 / 蓝奏 / 城通",
        ),
        NetdiskSource(
            id="s423down_web",
            name="423Down 软件库（免代理 · 百度/123/蓝奏/夸克）",
            kind="html_detail_web",
            endpoint="https://www.423down.com/?s={keyword}",
            channels=(),
            platforms=ALL_NETDISK_FILTER_PLATFORMS,
            enabled=True,
            needs_proxy=False,
            note="国内老牌绿色软件站直连，高频包含百度 / 123 云盘 / 蓝奏 / 夸克多网盘分流",
        ),
        NetdiskSource(
            id="xzys_web",
            name="校长影视网盘库（免代理 · 影视/动漫）",
            kind="html_detail_web",
            endpoint="https://xzys.fun/search.html?keyword={keyword}",
            channels=(),
            platforms=("quark", "aliyun", "baidu", "uc", "pan123", "xunlei"),
            enabled=True,
            needs_proxy=False,
            note="国内高清影视与动漫网盘分享站直连（约 1 秒返回），覆盖夸克 / 阿里 / 百度 / 迅雷",
        ),
        NetdiskSource(
            id="pansou_local",
            name="自建 PanSou / PanSeek API（本机直连）",
            kind="pansou_api",
            endpoint="http://127.0.0.1:8888/api/search",
            channels=(),
            platforms=ALL_SEARCH_PLATFORMS,
            enabled=False,
            needs_proxy=False,
            note="可选：若你在本机或局域网自建了 PanSou / PanSeek Docker，填写地址并启用即可零限流检索",
        ),
        NetdiskSource(
            id="tg_netdisk_custom",
            name="Telegram 公开频道（需代理 · 自填频道）",
            kind="tg_web",
            endpoint="https://t.me/s/",
            channels=(),
            platforms=ALL_NETDISK_FILTER_PLATFORMS,
            enabled=False,
            needs_proxy=True,
            note="需开启代理并在频道清单中填入你确认活跃的公开频道名（不开代理时自动跳过）",
        ),
        NetdiskSource(
            id="github_lanzou",
            name="GitHub 开源蓝奏云索引（可选 · 仅软件项目）",
            kind="github_lanzou",
            endpoint="https://api.github.com/search/repositories",
            channels=(),
            platforms=("lanzou",),
            enabled=False,
            needs_proxy=False,
            note="可选源：扫描 GitHub 公开仓库简介与主页中的蓝奏云分享链接，适合搜开源小工具",
        ),
        NetdiskSource(
            id="iplaysoft_rss",
            name="异次元软件世界（RSS · 免代理软件工具）",
            kind="rss_atom_web",
            endpoint="https://www.iplaysoft.com/?s={keyword}&feed=rss2",
            channels=(),
            platforms=ALL_SEARCH_PLATFORMS,
            enabled=True,
            needs_proxy=False,
            note="国内老牌正版与精品效率软件推荐站（RSS 2.0 免代理检索，自动提取文章内网盘与磁力链接）",
        ),
        NetdiskSource(
            id="discourse_custom",
            name="Discourse 资源论坛社区（可选 JSON）",
            kind="discourse_api",
            endpoint="https://discourse.example/search.json?q={keyword}",
            channels=(),
            platforms=ALL_SEARCH_PLATFORMS,
            enabled=False,
            needs_proxy=False,
            note="模板源：填入任意 Discourse 社区 /search.json?q={keyword} 接口并启用即可检索论坛分享帖",
        ),
    )


def curated_netdisk_source_presets() -> tuple[NetdiskSource, ...]:
    """Categorized template catalog for quick 1-click source expansion inside NetdiskSourcesDialog."""
    return (
        NetdiskSource(
            id="preset_appinn_feed",
            name="小众软件最新（RSS · 免代理）",
            kind="rss_atom_web",
            endpoint="https://www.appinn.com/feed/",
            platforms=ALL_NETDISK_FILTER_PLATFORMS,
            enabled=True,
            needs_proxy=False,
            note="小众软件主站最新推荐 Feed，本地按关键词筛选网盘分享",
        ),
        NetdiskSource(
            id="preset_discourse_tpl",
            name="Discourse 论坛 /search.json 模板",
            kind="discourse_api",
            endpoint="https://meta.discourse.org/search.json?q={keyword}",
            platforms=ALL_SEARCH_PLATFORMS,
            enabled=False,
            needs_proxy=False,
            note="填入目标 Discourse 论坛域名即可解析帖子内的网盘链接与提取码",
        ),
        NetdiskSource(
            id="preset_rss_tpl",
            name="自定义 RSS / Atom 订阅模板",
            kind="rss_atom_web",
            endpoint="https://blog.example/feed/?s={keyword}",
            platforms=ALL_SEARCH_PLATFORMS,
            enabled=False,
            needs_proxy=False,
            note="兼容软件站、动漫字幕组、无损音乐站、电子书博客的 RSS/Atom XML Feed",
        ),
        NetdiskSource(
            id="preset_panseek_local",
            name="PanSeek 本地/局域网镜像模板",
            kind="pansou_api",
            endpoint="http://127.0.0.1:8888/api/search",
            platforms=ALL_SEARCH_PLATFORMS,
            enabled=False,
            needs_proxy=False,
            note="自建 PanSou / PanSeek 后启用，多个节点用逗号分隔以切换故障节点",
        ),
        NetdiskSource(
            id="preset_github_releases_rss",
            name="GitHub Releases 开源发行版 Atom 模板",
            kind="rss_atom_web",
            endpoint="https://github.com/OWNER/REPO/releases.atom",
            platforms=ALL_NETDISK_FILTER_PLATFORMS,
            enabled=False,
            needs_proxy=False,
            note="合规开源软件镜像模板：替换为目标仓库 releases.atom 后从发布说明提取官方镜像链接",
        ),
        NetdiskSource(
            id="preset_github_lanzou_oss",
            name="GitHub 开源软件仓库公开索引模板",
            kind="github_lanzou",
            endpoint="https://api.github.com/search/repositories",
            platforms=("lanzou",),
            enabled=False,
            needs_proxy=False,
            note="合规公开仓库检索模板：扫描开源项目简介与主页中的公开直下分流链接",
        ),
        NetdiskSource(
            id="preset_archive_mirror_json",
            name="Archive.org 开源软件镜像检索模板",
            kind="custom_json",
            endpoint="https://archive.org/advancedsearch.php?q={keyword}+AND+mediatype:software&output=json",
            platforms=ALL_NETDISK_FILTER_PLATFORMS,
            enabled=False,
            needs_proxy=False,
            note="Internet Archive 开放软件与公共领域镜像 JSON 检索模板（HTTPS 只读公开目录）",
        ),
        NetdiskSource(
            id="preset_archive_oss_rss",
            name="Archive.org 开放软件订阅源 (RSS)",
            kind="rss_atom_web",
            endpoint="https://archive.org/services/collection-rss.php?collection=open_source_software",
            platforms=ALL_NETDISK_FILTER_PLATFORMS,
            enabled=False,
            needs_proxy=False,
            note="Internet Archive 开源软件合集官方 RSS 2.0 订阅源模板",
        ),
    )


def _migrate_sources(existing: list[NetdiskSource], schema: int) -> list[NetdiskSource]:
    """Upgrade legacy schema-1/2/3 netdisk_sources.json by adding newly verified live sources."""
    defaults = default_netdisk_sources()
    existing_ids = {s.id for s in existing}
    if schema < 2:
        live_defaults = [s for s in defaults if s.enabled]
        live_ids = {s.id for s in live_defaults}
        cleaned_existing: list[NetdiskSource] = []
        for src in existing:
            if src.id in live_ids:
                continue
            if src.id == "pansou_local" and src.endpoint.strip() == "http://127.0.0.1:8888/api/search" and src.enabled:
                src = NetdiskSource(
                    id=src.id,
                    name=src.name,
                    kind=src.kind,
                    endpoint=src.endpoint,
                    channels=src.channels,
                    platforms=src.platforms,
                    enabled=False,
                    needs_proxy=src.needs_proxy,
                    token=src.token,
                    note=src.note,
                )
            cleaned_existing.append(src)
        return (live_defaults + cleaned_existing)[:MAX_NETDISK_SOURCES]
    # schema 2 -> 3/4: inject newly verified v0.59/v0.63 sources if absent
    wanted_ids = ("s423down_web", "xzys_web") if schema == 2 else ()
    if schema < 4:
        wanted_ids = (*wanted_ids, "iplaysoft_rss", "discourse_custom")
    added = [s for s in defaults if s.id in wanted_ids and s.id not in existing_ids]
    return (list(existing) + added)[:MAX_NETDISK_SOURCES]


class NetdiskSourceStore:
    """Loads/saves user-configured NetdiskSource entries & recent keywords in netdisk_sources.json."""

    def __init__(self, base_dir: Path | None = None):
        self._dir = Path(base_dir) if base_dir is not None else app_dir()

    @property
    def path(self) -> Path:
        return self._dir / STORE_FILENAME

    def _read_raw(self) -> dict:
        p = self.path
        if not p.is_file():
            return {}
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {"schema": 1, "sources": data}
        except Exception:
            return {}

    def load_history(self) -> tuple[str, ...]:
        raw = self._read_raw()
        hist = raw.get("history")
        if not isinstance(hist, list):
            return ()
        out: list[str] = []
        for item in hist:
            kw = str(item or "").strip()
            if kw and kw not in out:
                out.append(kw[:80])
                if len(out) >= MAX_HISTORY:
                    break
        return tuple(out)

    def record_history(self, keyword: str) -> tuple[str, ...]:
        kw = (keyword or "").strip()[:80]
        if not kw:
            return self.load_history()
        hist = [kw] + [h for h in self.load_history() if h != kw]
        hist = hist[:MAX_HISTORY]
        sources = self.load()
        self.save(sources, history=hist)
        return tuple(hist)

    def remove_history(self, keyword: str) -> tuple[str, ...]:
        kw = (keyword or "").strip()[:80]
        hist = [h for h in self.load_history() if h != kw]
        sources = self.load()
        self.save(sources, history=hist)
        return tuple(hist)

    def clear_history(self) -> None:
        sources = self.load()
        self.save(sources, history=[])

    def load(self) -> tuple[NetdiskSource, ...]:
        p = self.path
        if not p.is_file():
            return default_netdisk_sources()
        try:
            raw = self._read_raw()
            schema = int(raw.get("schema", 1))
            rows = raw.get("sources")
            if not isinstance(rows, list):
                return default_netdisk_sources()
            out: list[NetdiskSource] = []
            seen: set[str] = set()
            for row in rows:
                try:
                    src = NetdiskSource.from_dict(row)
                except (ValueError, TypeError):
                    continue
                if src.id in seen:
                    continue
                seen.add(src.id)
                out.append(src)
                if len(out) >= MAX_NETDISK_SOURCES:
                    break
            if not out:
                return default_netdisk_sources()
            if schema < STORE_SCHEMA:
                migrated = _migrate_sources(out, schema)
                self.save(migrated, history=self.load_history())
                return tuple(migrated)
            return tuple(out)
        except Exception:
            return default_netdisk_sources()

    def save(self, sources: Iterable[NetdiskSource], *, history: Iterable[str] | None = None) -> bool:
        items = list(sources)[:MAX_NETDISK_SOURCES]
        hist = list(history)[:MAX_HISTORY] if history is not None else list(self.load_history())
        payload = {"schema": STORE_SCHEMA, "sources": [s.to_dict() for s in items], "history": hist}
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
            return True
        except OSError:
            return False

    def reset_defaults(self) -> tuple[NetdiskSource, ...]:
        defaults = default_netdisk_sources()
        self.save(defaults)
        return defaults

    @staticmethod
    def export_json(sources: Iterable[NetdiskSource]) -> str:
        items = list(sources)[:MAX_NETDISK_SOURCES]
        return json.dumps({"schema": STORE_SCHEMA, "sources": [s.to_dict() for s in items]}, ensure_ascii=False, indent=2)

    @staticmethod
    def import_json(raw_text: str) -> tuple[NetdiskSource, ...]:
        data = json.loads(raw_text)
        rows = data.get("sources") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            raise ValueError("导入 JSON 必须是包含 sources 数组的对象或数组")
        out: list[NetdiskSource] = []
        seen: set[str] = set()
        for row in rows:
            src = NetdiskSource.from_dict(row)
            if src.id not in seen:
                seen.add(src.id)
                out.append(src)
                if len(out) >= MAX_NETDISK_SOURCES:
                    break
        if not out:
            raise ValueError("未找到任何有效的网盘搜索源配置")
        return tuple(out)


def _is_ssrf_or_private_url(raw_url: str) -> tuple[bool, str]:
    """Classify a single URL for SSRF/non-public host safety; returns (is_private_or_local, canonical_url)."""
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise ValueError("源地址不能为空")
    text = raw_url.strip()
    if len(text) > 2048 or "\\" in text or any(ord(ch) < 33 or ord(ch) == 127 for ch in text):
        raise ValueError("源地址包含无效字符或超长")
    # Protect template placeholders in path/query without allowing placeholders in scheme/authority.
    probe_url = text.replace("{keyword}", "cozone").replace("{query}", "cozone")
    try:
        parsed = urlsplit(probe_url)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("源地址格式无效") from exc
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"不支持的源协议: {scheme or 'empty'}")
    if parsed.username is not None or parsed.password is not None or parsed.fragment:
        raise ValueError("源地址不能包含账号凭据或页面片段")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("源端口无效")
    host = (parsed.hostname or "").rstrip(".").strip().lower()
    if not host or "%" in host or "{" in host or "}" in host:
        raise ValueError("源主机无效")
    if host in ("localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"):
        return True, urlunsplit((scheme, parsed.netloc, parsed.path, parsed.query, ""))
    if host.endswith((".localhost", ".local", ".internal", ".arpa", ".home.arpa")):
        return True, urlunsplit((scheme, parsed.netloc, parsed.path, parsed.query, ""))
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        try:
            ascii_host = host.encode("idna").decode("ascii").lower()
        except UnicodeError as exc:
            raise ValueError("源主机编码无效") from exc
        labels = ascii_host.split(".")
        if len(labels) < 2:
            return True, urlunsplit((scheme, parsed.netloc, parsed.path, parsed.query, ""))
        if any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels):
            raise ValueError("源主机语法无效")
        # Reject obfuscated numeric/octal/hex host representations (e.g., 0177.0.0.1, 0x7f.0.0.1)
        if all(re.fullmatch(r"(?:0x[0-9a-f]+|0[0-7]+|[0-9]+)", label) for label in labels):
            return True, urlunsplit((scheme, parsed.netloc, parsed.path, parsed.query, ""))
        if not any("a" <= ch <= "z" for ch in labels[-1]):
            return True, urlunsplit((scheme, parsed.netloc, parsed.path, parsed.query, ""))
        return False, text
    else:
        mapped = getattr(addr, "ipv4_mapped", None)
        target_ip = mapped if mapped is not None else addr
        if not target_ip.is_global:
            return True, urlunsplit((scheme, parsed.netloc, parsed.path, parsed.query, ""))
        return False, text


def validate_source_pack_entry(
    entry: dict | NetdiskSource,
    *,
    allow_private: bool = False,
) -> NetdiskSource:
    """Validate one NetdiskSource entry for safe import/export, enforcing HTTPS & SSRF rules."""
    if isinstance(entry, NetdiskSource):
        raw_dict = entry.to_dict()
    elif isinstance(entry, dict):
        if "allow_private" in entry:
            raise ValueError("源条目不允许内联声明 allow_private")
        raw_dict = dict(entry)
    else:
        raise ValueError("源条目必须是对象或 NetdiskSource")

    if "enabled" in raw_dict and type(raw_dict["enabled"]) is not bool:
        raise ValueError("源条目 enabled 必须为布尔值")
    if "needs_proxy" in raw_dict and type(raw_dict["needs_proxy"]) is not bool:
        raise ValueError("源条目 needs_proxy 必须为布尔值")

    src = NetdiskSource.from_dict(raw_dict)
    if not _PACK_ID_RE.fullmatch(src.id):
        raise ValueError(f"无效的源标识: {src.id}")
    if src.kind not in SOURCE_KINDS:
        raise ValueError(f"不支持的源类型: {src.kind}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in src.name + src.note + src.token):
        raise ValueError("源条目包含控制字符")

    raw_ep = src.endpoint.strip()
    if not raw_ep:
        raise ValueError("源条目缺少接口地址 endpoint")

    endpoints = [u.strip() for u in re.split(r"[\s,;，；\r\n]+", raw_ep) if u.strip()] if src.kind == "pansou_api" else [raw_ep]
    if not endpoints:
        raise ValueError("源条目接口地址为空")

    for ep in endpoints:
        is_private, _ = _is_ssrf_or_private_url(ep)
        scheme = urlsplit(ep).scheme.lower()
        if is_private:
            if not (allow_private and src.kind in _PRIVATE_ENDPOINT_KINDS):
                raise ValueError(f"禁止导入本机/内网 SSRF 地址: {ep}")
        else:
            if scheme != "https":
                raise ValueError(f"外部搜索源必须使用 HTTPS 协议: {ep}")

    return src


def compute_source_pack_checksum(sources: Iterable[NetdiskSource | dict]) -> str:
    """Compute canonical SHA-256 hex digest over a sequence of source entries."""
    rows = [s.to_dict() if isinstance(s, NetdiskSource) else dict(s) for s in sources]
    canonical = json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _canonical_endpoint_key(src: NetdiskSource) -> str:
    ep = src.endpoint.strip()
    if not ep:
        return ""
    parts = urlsplit(ep)
    if parts.scheme and parts.netloc:
        return f"{parts.scheme.lower()}://{parts.netloc.lower()}{parts.path.rstrip('/')}{('?' + parts.query) if parts.query else ''}"
    return ep.lower().rstrip("/")


@dataclass(frozen=True)
class SourcePackImportResult:
    sources: tuple[NetdiskSource, ...]
    added: int
    skipped: int
    checksum: str
    warnings: tuple[str, ...] = ()


def export_source_pack(
    sources: Iterable[NetdiskSource],
    *,
    pack_name: str = "COZONE Netdisk Source Pack",
    redact_tokens: bool = True,
    include_disabled: bool = True,
) -> str:
    """Serialize validated netdisk sources into a checksummed JSON source pack."""
    items: list[NetdiskSource] = []
    seen_ids: set[str] = set()
    for src in sources:
        if not isinstance(src, NetdiskSource):
            src = NetdiskSource.from_dict(src)
        if not include_disabled and not src.enabled:
            continue
        if src.id in seen_ids:
            continue
        seen_ids.add(src.id)
        cleaned = replace(src, token="") if redact_tokens else src
        items.append(cleaned)
        if len(items) >= MAX_NETDISK_SOURCES:
            break
    rows = [s.to_dict() for s in items]
    digest = compute_source_pack_checksum(rows)
    payload = {
        "schema": SOURCE_PACK_SCHEMA,
        "pack_name": str(pack_name or "COZONE Netdisk Source Pack")[:128],
        "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "count": len(rows),
        "sha256": digest,
        "sources": rows,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def import_source_pack(
    raw_text: str | bytes,
    *,
    existing: Iterable[NetdiskSource] = (),
    allow_private: bool = False,
    require_checksum: bool = False,
    strict: bool = True,
    max_sources: int = MAX_NETDISK_SOURCES,
) -> SourcePackImportResult:
    """Validate and deterministically merge a JSON source pack into *existing*."""
    if isinstance(raw_text, (bytes, bytearray)):
        if len(raw_text) > MAX_SOURCE_PACK_BYTES:
            raise ValueError("源包超过大小上限 (512 KiB)")
        text = bytes(raw_text).decode("utf-8-sig")
    elif isinstance(raw_text, str):
        if len(raw_text.encode("utf-8")) > MAX_SOURCE_PACK_BYTES:
            raise ValueError("源包超过大小上限 (512 KiB)")
        text = raw_text.lstrip("\ufeff")
    else:
        raise ValueError("源包内容必须为 JSON 文本或字节")

    cap = min(MAX_NETDISK_SOURCES, max(1, int(max_sources)))
    try:
        data = json.loads(text)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ValueError("源包不是有效的 JSON") from exc

    if isinstance(data, dict):
        schema = data.get("schema")
        if schema is not None and schema not in (SOURCE_PACK_SCHEMA, legacy_schema(SOURCE_PACK_SCHEMA), STORE_SCHEMA):
            raise ValueError(f"不支持的源包 schema: {schema}")
        rows = data.get("sources")
        declared_sha = data.get("sha256")
        if declared_sha is not None:
            if not isinstance(declared_sha, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", declared_sha):
                raise ValueError("源包 sha256 校验格式无效")
            if not isinstance(rows, list):
                raise ValueError("源包缺少 sources 数组")
            actual_sha = compute_source_pack_checksum(rows)
            if actual_sha.lower() != declared_sha.lower():
                raise ValueError("源包 SHA-256 校验失败，内容已被修改或损坏")
        elif require_checksum:
            raise ValueError("源包缺少 sha256 校验和")
    elif isinstance(data, list):
        if require_checksum:
            raise ValueError("源包缺少 sha256 校验和")
        rows = data
    else:
        raise ValueError("源包 JSON 顶层必须是对象或数组")

    if not isinstance(rows, list):
        raise ValueError("源包缺少 sources 数组")
    if strict and len(rows) > cap:
        raise ValueError(f"源包条目数超出上限 ({cap})")

    validated: list[NetdiskSource] = []
    warnings: list[str] = []
    skipped = 0
    for idx, row in enumerate(rows[: cap if not strict else len(rows)]):
        try:
            validated.append(validate_source_pack_entry(row, allow_private=allow_private))
        except (ValueError, TypeError) as exc:
            if strict:
                raise ValueError(f"第 {idx + 1} 个源校验失败：{exc}") from exc
            skipped += 1
            warnings.append(f"已跳过第 {idx + 1} 个无效源：{exc}")

    if not validated and not existing:
        raise ValueError("源包中不包含任何有效的搜索源")

    merged: list[NetdiskSource] = []
    seen_ids: set[str] = set()
    seen_endpoints: set[tuple[str, str]] = set()
    for src in existing:
        if src.id in seen_ids:
            continue
        seen_ids.add(src.id)
        ep_key = _canonical_endpoint_key(src)
        if ep_key:
            seen_endpoints.add((src.kind, ep_key))
        merged.append(src)
        if len(merged) >= cap:
            break

    added = 0
    for src in validated:
        ep_key = _canonical_endpoint_key(src)
        if src.id in seen_ids or (ep_key and (src.kind, ep_key) in seen_endpoints):
            skipped += 1
            continue
        if len(merged) >= cap:
            skipped += 1
            warnings.append(f"已达到最大源数量上限 ({cap})，其余条目未合入")
            continue
        seen_ids.add(src.id)
        if ep_key:
            seen_endpoints.add((src.kind, ep_key))
        merged.append(src)
        added += 1

    checksum = compute_source_pack_checksum(validated)
    return SourcePackImportResult(
        sources=tuple(merged),
        added=added,
        skipped=skipped,
        checksum=checksum,
        warnings=tuple(warnings),
    )
