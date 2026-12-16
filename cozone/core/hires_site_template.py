"""Reusable Hi-Res music site template engine & JSON template store.

Provides structured data models for Hi-Res album detail pages (tracks, audio spec,
audition stream, netdisk mirrors with auto-extracted access & unzip passwords) and
a persistent JSON-serializable site template store shipping built-in CNHIRES_TEMPLATE.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
from urllib.parse import urlsplit, urlunsplit

from .audio_quality import AudioQuality
from .cnhifi_account import (
    ALIAS_HOSTS,
    DISPLAY_NAME,
    MIRROR_ORIGINS,
    PUBLIC_ORIGIN,
    canonicalize_cnhires_url,
)
from .cnhifi_music_provider import (
    DEFAULT_CNHIFI_PLATFORM_ORDER,
    extract_detail_metadata,
    sort_cnhifi_mirrors,
)
from .settings import app_dir, atomic_write_text

TEMPLATES_FILENAME = "hires_templates.json"
TEMPLATES_SCHEMA = "cozone.hires-templates.v1"
_TEMPLATE_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}\Z")


@dataclass(frozen=True)
class HiResCategory:
    key: str
    label: str
    path: str
    query_hint: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "key": self.key,
            "label": self.label,
            "path": self.path,
            "query_hint": self.query_hint,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "HiResCategory":
        if not isinstance(data, dict):
            raise ValueError("HiResCategory 数据格式无效")
        key = str(data.get("key") or "").strip()
        label = str(data.get("label") or "").strip()
        path = str(data.get("path") or "/").strip() or "/"
        query_hint = str(data.get("query_hint") or "").strip()
        if not key or not label:
            raise ValueError("HiResCategory 缺少 key 或 label")
        return cls(key=key[:48], label=label[:64], path=path[:256], query_hint=query_hint[:128])


@dataclass(frozen=True)
class HiResTrack:
    index: int
    title: str
    duration_sec: int = 0
    spec: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "index": self.index,
            "title": self.title,
            "duration_sec": self.duration_sec,
            "spec": self.spec,
        }


@dataclass(frozen=True)
class HiResNetdiskMirror:
    platform: str
    platform_label: str
    url: str
    access_code: str = ""
    unzip_password: str = ""
    note: str = ""
    vip_required: bool = False

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "platform": self.platform,
            "platform_label": self.platform_label,
            "url": self.url,
            "access_code": self.access_code,
            "unzip_password": self.unzip_password,
            "note": self.note,
        }
        if self.vip_required:
            out["vip_required"] = True
        return out


@dataclass(frozen=True)
class HiResAlbumDetail:
    site_id: str
    item_id: str
    title: str
    artist: str = ""
    cover_url: str = ""
    source_url: str = ""
    spec_badge: str = ""
    quality: AudioQuality | None = None
    release_info: str = ""
    description: str = ""
    tracks: tuple[HiResTrack, ...] = ()
    audition_url: str = ""
    mirrors: tuple[HiResNetdiskMirror, ...] = ()
    vip_required: bool = False
    vip_note: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "site_id": self.site_id,
            "item_id": self.item_id,
            "title": self.title,
            "artist": self.artist,
            "cover_url": self.cover_url,
            "source_url": self.source_url,
            "spec_badge": self.spec_badge,
            "quality": self.quality.to_dict() if hasattr(self.quality, "to_dict") else (
                {
                    "codec": self.quality.codec,
                    "sample_rate": self.quality.sample_rate,
                    "bit_depth": self.quality.bit_depth,
                    "lossless": self.quality.lossless,
                    "label": self.quality.label,
                }
                if self.quality is not None
                else None
            ),
            "release_info": self.release_info,
            "description": self.description,
            "tracks": [t.to_dict() for t in self.tracks],
            "audition_url": self.audition_url,
            "mirrors": [m.to_dict() for m in self.mirrors],
            "vip_required": bool(self.vip_required),
            "vip_note": self.vip_note,
        }


@dataclass(frozen=True)
class HiResSiteTemplateSpec:
    id: str
    name: str
    aliases: tuple[str, ...]
    origin: str
    requires_vip_cookie: bool = True
    categories: tuple[HiResCategory, ...] = ()
    search_path: str = "/search/?key={query}"
    detail_path: str = "/show/?id={id}"
    browse_path: str = "/"
    enabled: bool = True
    description: str = ""
    fallback_mirrors: tuple[str, ...] = ()
    primary_netdisk: str = "baidu"
    preferred_netdisks: tuple[str, ...] = DEFAULT_CNHIFI_PLATFORM_ORDER
    id_aliases: tuple[str, ...] = ()

    @property
    def site_id(self) -> str:
        return self.id

    @property
    def base_url(self) -> str:
        return self.origin

    @property
    def all_mirrors(self) -> tuple[str, ...]:
        seen: list[str] = []
        for cand in (self.origin, *self.fallback_mirrors):
            clean = str(cand or "").strip().rstrip("/")
            if clean and clean not in seen:
                seen.append(clean)
        return tuple(seen)

    def matches_host(self, url_or_host: str) -> bool:
        raw = str(url_or_host or "").strip()
        if not raw:
            return False
        candidate = raw if "://" in raw else "https://" + raw.lstrip("/")
        try:
            host = (urlsplit(candidate).hostname or "").lower()
        except ValueError:
            return False
        if not host:
            return False
        known = {a.lower() for a in self.aliases if a}
        for mirror_url in self.all_mirrors:
            mh = (urlsplit(mirror_url).hostname or "").lower()
            if mh:
                known.add(mh)
        return host in known

    def canonicalize_url(self, url_or_host: str) -> str:
        raw = str(url_or_host or "").strip()
        if not raw:
            return ""
        if self.id in ("cnhires", "cnhifi"):
            return canonicalize_cnhires_url(raw, origin=self.origin)
        if not self.matches_host(raw):
            return raw
        sp_origin = urlsplit(self.origin)
        if "://" not in raw:
            candidate = "https://" + raw.lstrip("/")
            sp = urlsplit(candidate)
            path = sp.path or ""
            if path == "/" and not sp.query and not sp.fragment and "/" not in raw:
                path = ""
            return urlunsplit((sp_origin.scheme or "https", sp_origin.netloc, path, sp.query, sp.fragment))
        sp = urlsplit(raw)
        return urlunsplit((sp_origin.scheme or "https", sp_origin.netloc, sp.path or "", sp.query, sp.fragment))

    def browse_params_for(self, category: str = "latest", page: int = 1) -> dict[str, object]:
        """Build clean browse query parameters; 'latest'/homepage fetches '/' without cat."""
        cat = str(category or "").strip()
        params: dict[str, object] = {}
        if cat and cat.lower() not in ("latest", "home", "index", "all"):
            params["cat"] = cat
        page_num = max(1, int(page or 1))
        if page_num > 1:
            params["page"] = page_num
        return params

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "id_aliases": list(self.id_aliases),
            "name": self.name,
            "aliases": list(self.aliases),
            "origin": self.origin,
            "base_url": self.origin,
            "fallback_mirrors": list(self.fallback_mirrors),
            "primary_netdisk": self.primary_netdisk,
            "preferred_netdisks": list(self.preferred_netdisks),
            "requires_vip_cookie": bool(self.requires_vip_cookie),
            "categories": [c.to_dict() for c in self.categories],
            "search_path": self.search_path,
            "detail_path": self.detail_path,
            "browse_path": self.browse_path,
            "enabled": bool(self.enabled),
            "description": self.description,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "HiResSiteTemplateSpec":
        if not isinstance(data, dict):
            raise ValueError("HiResSiteTemplateSpec 数据必须为 JSON 对象")
        tid = str(data.get("id") or "").strip().lower()
        if not _TEMPLATE_ID_RE.fullmatch(tid):
            raise ValueError(f"无效的模板 ID: {tid!r}")
        name = str(data.get("name") or "").strip()
        if not name:
            raise ValueError("模板缺少 name 字段")
        origin = str(data.get("origin") or data.get("base_url") or "").strip().rstrip("/")
        sp = urlsplit(origin)
        if sp.scheme.lower() not in ("http", "https") or not sp.hostname:
            raise ValueError(f"模板 origin 必须为有效的 http(s) 地址: {origin!r}")
        raw_aliases = data.get("aliases") or ()
        if not isinstance(raw_aliases, (list, tuple)):
            raise ValueError("aliases 必须为字符串列表")
        aliases = tuple(
            dict.fromkeys(
                str(a).strip().lower()
                for a in raw_aliases
                if isinstance(a, str) and str(a).strip()
            )
        )
        raw_cats = data.get("categories") or ()
        if not isinstance(raw_cats, (list, tuple)):
            raise ValueError("categories 必须为分类对象列表")
        categories = tuple(HiResCategory.from_dict(c) for c in raw_cats)
        raw_mirrors = data.get("fallback_mirrors") or ()
        fallback_mirrors = tuple(
            dict.fromkeys(
                str(m).strip().rstrip("/")
                for m in (raw_mirrors if isinstance(raw_mirrors, (list, tuple)) else ())
                if isinstance(m, str) and urlsplit(str(m).strip()).scheme.lower() in ("http", "https")
            )
        )
        raw_pref = data.get("preferred_netdisks") or DEFAULT_CNHIFI_PLATFORM_ORDER
        preferred_netdisks = tuple(
            dict.fromkeys(
                str(p).strip().lower()
                for p in (raw_pref if isinstance(raw_pref, (list, tuple)) else DEFAULT_CNHIFI_PLATFORM_ORDER)
                if isinstance(p, str) and str(p).strip()
            )
        ) or DEFAULT_CNHIFI_PLATFORM_ORDER
        primary_netdisk = str(data.get("primary_netdisk") or preferred_netdisks[0] or "baidu").strip().lower()
        raw_id_aliases = data.get("id_aliases") or ()
        id_aliases = tuple(
            dict.fromkeys(
                str(a).strip().lower()
                for a in (raw_id_aliases if isinstance(raw_id_aliases, (list, tuple)) else ())
                if isinstance(a, str) and _TEMPLATE_ID_RE.fullmatch(str(a).strip().lower())
            )
        )
        return cls(
            id=tid,
            name=name[:128],
            aliases=aliases,
            origin=origin,
            requires_vip_cookie=bool(data.get("requires_vip_cookie", True)),
            categories=categories,
            search_path=str(data.get("search_path") or "/search/?key={query}").strip()[:256],
            detail_path=str(data.get("detail_path") or "/show/?id={id}").strip()[:256],
            browse_path=str(data.get("browse_path") or "/").strip()[:256],
            enabled=bool(data.get("enabled", True)),
            description=str(data.get("description") or "").strip()[:512],
            fallback_mirrors=fallback_mirrors,
            primary_netdisk=primary_netdisk[:32],
            preferred_netdisks=preferred_netdisks,
            id_aliases=id_aliases,
        )


CNHIRES_TEMPLATE = HiResSiteTemplateSpec(
    id="cnhires",
    name=DISPLAY_NAME,
    aliases=ALIAS_HOSTS,
    origin=PUBLIC_ORIGIN,
    requires_vip_cookie=False,
    categories=(
        HiResCategory("latest", "最新上架", "/", ""),
        HiResCategory("hires24", "Hi-Res专辑库", "/hires/", "24bit"),
        HiResCategory("dsd", "DSD & WAV母带", "/class/", "DSD"),
        HiResCategory("free", "免费体验", "/free-audition/", "免费"),
        HiResCategory("mandopop", "流行乐", "/hires/?keyworks=%E6%B5%81%E8%A1%8C%E4%B9%90", "流行"),
        HiResCategory("classical", "古典乐", "/hires/?keyworks=%E5%8F%A4%E5%85%B8%E4%B9%90", "古典"),
        HiResCategory("jazz", "爵士乐", "/hires/?keyworks=%E7%88%B5%E5%A3%AB%E4%B9%90", "爵士"),
        HiResCategory("global", "欧美歌手", "/class/?ID=%E6%AC%A7%E7%BE%8E", "欧美"),
    ),
    search_path="/search/?key={query}",
    detail_path="/show/?id={id}",
    browse_path="/",
    enabled=True,
    description="内置 CNHiFi Hi-Res 母带音乐站模板，优先连接 www.cnhifi.com / hr.cnhifi.net，百度网盘原盘优先，支持公开浏览及提取码与解压密码解析。",
    fallback_mirrors=MIRROR_ORIGINS[1:],
    primary_netdisk="baidu",
    preferred_netdisks=DEFAULT_CNHIFI_PLATFORM_ORDER,
    id_aliases=("cnhifi",),
)

CNHIFI_TEMPLATE = CNHIRES_TEMPLATE
BUILTIN_TEMPLATES: tuple[HiResSiteTemplateSpec, ...] = (CNHIRES_TEMPLATE,)


class HiResTemplateStore:
    """Persistent store for built-in and user-imported Hi-Res site templates (hires_templates.json)."""

    def __init__(self, path: Path | None = None):
        self._path = Path(path) if path is not None else (app_dir() / TEMPLATES_FILENAME)
        self._templates: dict[str, HiResSiteTemplateSpec] = {t.id: t for t in BUILTIN_TEMPLATES}
        self._load()

    @property
    def path(self) -> Path:
        return self._path

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = self._path.read_text(encoding="utf-8")
            doc = json.loads(raw)
        except (OSError, ValueError):
            return
        rows = doc.get("templates") if isinstance(doc, dict) else doc
        if not isinstance(rows, list):
            return
        for row in rows:
            try:
                spec = HiResSiteTemplateSpec.from_dict(row)
            except ValueError:
                continue
            if spec.id == CNHIRES_TEMPLATE.id and (
                "www.cnhifi.com" not in spec.aliases or spec.origin == "https://hires.cnhifi.net"
            ):
                # Seamlessly migrate legacy v1.1.6 hires.cnhifi.net-only persisted built-in template
                spec = HiResSiteTemplateSpec.from_dict({**CNHIRES_TEMPLATE.to_dict(), "enabled": spec.enabled})
            self._templates[spec.id] = spec

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema": TEMPLATES_SCHEMA,
            "templates": [t.to_dict() for t in self._templates.values()],
        }
        atomic_write_text(self._path, json.dumps(payload, ensure_ascii=False, indent=2))

    def list_templates(self, *, only_enabled: bool = False) -> list[HiResSiteTemplateSpec]:
        items = list(self._templates.values())
        if only_enabled:
            items = [t for t in items if t.enabled]
        return items

    def get(self, template_id: str) -> HiResSiteTemplateSpec | None:
        tid = str(template_id or "").strip().lower()
        if not tid:
            return None
        direct = self._templates.get(tid)
        if direct is not None:
            return direct
        for spec in self._templates.values():
            if tid in spec.id_aliases:
                return spec
        return None

    def match_url(self, url_or_host: str) -> HiResSiteTemplateSpec | None:
        for spec in self._templates.values():
            if spec.enabled and spec.matches_host(url_or_host):
                return spec
        return None

    def upsert(self, spec: HiResSiteTemplateSpec) -> HiResSiteTemplateSpec:
        if not isinstance(spec, HiResSiteTemplateSpec):
            raise ValueError("需要 HiResSiteTemplateSpec 实例")
        self._templates[spec.id] = spec
        self._save()
        return spec

    def set_enabled(self, template_id: str, enabled: bool) -> bool:
        tid = str(template_id or "").strip().lower()
        existing = self._templates.get(tid)
        if existing is None:
            return False
        updated = HiResSiteTemplateSpec.from_dict({**existing.to_dict(), "enabled": bool(enabled)})
        self._templates[tid] = updated
        self._save()
        return True

    def remove(self, template_id: str) -> bool:
        tid = str(template_id or "").strip().lower()
        if tid in {t.id for t in BUILTIN_TEMPLATES}:
            # Reset built-in template instead of deleting it
            builtin = next(t for t in BUILTIN_TEMPLATES if t.id == tid)
            self._templates[tid] = builtin
            self._save()
            return False
        if tid not in self._templates:
            return False
        del self._templates[tid]
        self._save()
        return True

    def export_json(self, template_id: str | None = None) -> str:
        if template_id is not None:
            spec = self.get(template_id)
            if spec is None:
                raise KeyError(f"未找到模板: {template_id}")
            return json.dumps(spec.to_dict(), ensure_ascii=False, indent=2)
        payload = {
            "schema": TEMPLATES_SCHEMA,
            "templates": [t.to_dict() for t in self._templates.values()],
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)

    def import_json(self, raw_json: str) -> list[HiResSiteTemplateSpec]:
        """Import one template JSON object or a bundle {'templates': [...]} / list and persist."""
        try:
            doc = json.loads(raw_json)
        except ValueError as exc:
            raise ValueError(f"模板 JSON 解析失败: {exc}") from None

        if isinstance(doc, dict) and "templates" in doc and isinstance(doc["templates"], list):
            raw_list = doc["templates"]
        elif isinstance(doc, dict):
            raw_list = [doc]
        elif isinstance(doc, list):
            raw_list = doc
        else:
            raise ValueError("模板 JSON 顶层必须为对象或数组")

        imported: list[HiResSiteTemplateSpec] = []
        for entry in raw_list:
            spec = HiResSiteTemplateSpec.from_dict(entry)
            self._templates[spec.id] = spec
            imported.append(spec)
        if imported:
            self._save()
        return imported


def parse_album_detail_with_template(
    raw_html: bytes | str,
    item=None,
    template: HiResSiteTemplateSpec = CNHIRES_TEMPLATE,
) -> HiResAlbumDetail:
    """Parse album detail HTML using a HiResSiteTemplateSpec into a structured HiResAlbumDetail."""
    meta = extract_detail_metadata(raw_html, item=item, origin=template.origin)
    tracks = tuple(
        HiResTrack(
            index=int(t.get("index", idx)),
            title=str(t.get("title") or ""),
            duration_sec=int(t.get("duration_sec") or 0),
            spec=str(t.get("spec") or ""),
        )
        for idx, t in enumerate(meta.get("tracks") or (), start=1)
        if str(t.get("title") or "").strip()
    )
    raw_mirrors = sort_cnhifi_mirrors(
        (m for m in (meta.get("mirrors") or ()) if str(m.get("url") or "").strip()),
        platform_order=template.preferred_netdisks or DEFAULT_CNHIFI_PLATFORM_ORDER,
    )
    mirrors = tuple(
        HiResNetdiskMirror(
            platform=str(m.get("platform") or ""),
            platform_label=str(m.get("platform_label") or ""),
            url=str(m.get("url") or ""),
            access_code=str(m.get("access_code") or ""),
            unzip_password=str(m.get("unzip_password") or ""),
            note=str(m.get("note") or ""),
            vip_required=bool(m.get("vip_required", False)),
        )
        for m in raw_mirrors
    )
    item_id = str(getattr(item, "item_id", "") or (item.get("id") if isinstance(item, dict) else "") or "")
    source_url = str(meta.get("source_url") or "")
    if source_url:
        source_url = template.canonicalize_url(source_url)
    elif item_id:
        source_url = template.origin.rstrip("/") + template.detail_path.format(id=item_id)

    return HiResAlbumDetail(
        site_id=template.id,
        item_id=item_id,
        title=str(meta.get("title") or getattr(item, "title", "") or (item.get("title") if isinstance(item, dict) else "") or ""),
        artist=str(meta.get("artist") or (item.get("artist") if isinstance(item, dict) else "") or ""),
        cover_url=str(meta.get("cover_url") or ""),
        source_url=source_url,
        spec_badge=str(meta.get("spec_badge") or ""),
        quality=meta.get("quality"),
        release_info=str(meta.get("release_info") or ""),
        description=str(meta.get("description") or ""),
        tracks=tracks,
        audition_url=str(meta.get("audition_url") or ""),
        mirrors=mirrors,
        vip_required=bool(meta.get("vip_required", False)),
        vip_note=str(meta.get("vip_note") or ""),
    )


__all__ = [
    "BUILTIN_TEMPLATES",
    "CNHIFI_TEMPLATE",
    "CNHIRES_TEMPLATE",
    "HiResAlbumDetail",
    "HiResCategory",
    "HiResNetdiskMirror",
    "HiResSiteTemplateSpec",
    "HiResTemplateStore",
    "HiResTrack",
    "TEMPLATES_FILENAME",
    "TEMPLATES_SCHEMA",
    "parse_album_detail_with_template",
]
