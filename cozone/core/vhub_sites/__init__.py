"""Built-in and generic site adapters for 聚合视频 (vhub)."""
from __future__ import annotations

from dataclasses import replace
from html import unescape as html_unescape
from html.parser import HTMLParser
import re
from urllib.parse import quote, urlsplit

from ..vhub_models import (
    DEFAULT_DESKTOP_UA,
    VhubCatalogPage,
    VhubCategory,
    VhubChallengeError,
    VhubSiteAdapter,
    VhubStreamResult,
    VhubVideoItem,
    detect_challenge_kind,
    extract_av_code,
    normalize_relative_url,
    validate_vhub_url,
)
from ..vhub_resolver import extract_static_streams, is_blocked_ad_url
from .avple import AvpleAdapter
from .empflix import EmpFlixAdapter
from .eporner import EpornerAdapter
from .hqporner import HQPornerAdapter
from .jable import JableAdapter
from .javbangers import JavBangersAdapter
from .maccms import MacCmsVodAdapter
from .missav import MissAvAdapter
from .mw import MwAdapter
from .njavtv import NjavTvAdapter
from .p91 import P91Adapter
from .porntrex import PornTrexAdapter
from .redtube import RedTubeAdapter
from .tnaflix import TnaFlixAdapter
from .txxx import TxxxAdapter
from .vjav import VJavAdapter
from .xhamster import XHamsterAdapter
from .xvideos import XVideosAdapter
from .youporn import YouPornAdapter

try:
    from ..vhub_models import is_compliant_vhub_text
except ImportError:
    _COMPLIANCE_BLOCK_RE = re.compile(
        r"偷拍|针孔|厕拍|街拍偷|迷奸|强奸|未成年|幼女|萝莉|儿童|小学生|中学生|高中生|乱伦|兽交|人兽|暗网",
        re.IGNORECASE,
    )
    _NON_VIDEO_CATEGORY_RE = re.compile(r"小说|美图|图片|资讯", re.IGNORECASE)

    def is_compliant_vhub_text(text: str, *, is_category: bool = False) -> bool:
        raw = str(text or "").strip()
        if not raw:
            return True
        if _COMPLIANCE_BLOCK_RE.search(raw):
            return False
        if is_category and _NON_VIDEO_CATEGORY_RE.search(raw):
            return False
        return True

_LOGO_OR_ICON_RE = re.compile(r"(?:logo|favicon|avatar|icon|sprite|banner|ads?|promo)", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")


class _GenericCardHTMLParser(HTMLParser):
    """Best-effort generic ``<a href><img src></a>`` card extractor for custom web URLs."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_a = False
        self._cur_href = ""
        self._cur_title = ""
        self._cur_img = ""
        self._cur_img_alt = ""
        self._text_buf: list[str] = []
        self.cards: list[tuple[str, str, str]] = []  # (href, cover, title)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "").strip() for k, v in attrs if k}
        if t == "a":
            href = amap.get("href", "")
            if href and not href.startswith(("#", "javascript:", "mailto:")):
                self._in_a = True
                self._cur_href = href
                self._cur_title = amap.get("title", "")
                self._cur_img = ""
                self._cur_img_alt = ""
                self._text_buf = []
        elif t == "img" and self._in_a and not self._cur_img:
            src = (
                amap.get("data-src")
                or amap.get("data-original")
                or amap.get("data-lazy-src")
                or amap.get("src")
                or ""
            )
            if src and not src.startswith("data:") and not _LOGO_OR_ICON_RE.search(src):
                self._cur_img = src
                self._cur_img_alt = amap.get("alt", "")

    def handle_data(self, data: str) -> None:
        if self._in_a and data:
            self._text_buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._in_a:
            if self._cur_href and self._cur_img:
                txt = _WS_RE.sub(" ", "".join(self._text_buf)).strip()
                title = self._cur_title or self._cur_img_alt or txt
                self.cards.append((self._cur_href, self._cur_img, title[:160]))
            self._in_a = False
            self._cur_href = ""
            self._cur_img = ""
            self._text_buf = []


class GenericWebSiteAdapter(VhubSiteAdapter):
    """Generic public web adapter for user-added custom HTML video sources."""

    requires_webengine_catalog: bool = False
    requires_webengine_stream: bool = False

    def __init__(
        self,
        *,
        key: str,
        title: str,
        entry_url: str,
        timeout: float = 10.0,
        allow_loopback_for_tests: bool = False,
    ) -> None:
        self.key = str(key or "").strip()
        self.title = str(title or self.key).strip()
        self.timeout = float(timeout)
        self._allow_loopback_for_tests = bool(allow_loopback_for_tests)
        safe = validate_vhub_url(entry_url, allow_loopback_for_tests=self._allow_loopback_for_tests)
        self.mirrors = (safe,)

    def categories(self) -> list[VhubCategory]:
        return [VhubCategory("all", "全部", "")]

    def build_list_url(self, category: str = "", page: int = 1, base: str | None = None) -> str:
        del category
        root = str(base or self.mirrors[0]).strip()
        pg = max(1, int(page or 1))
        if pg <= 1:
            return root
        sep = "&" if "?" in root else "?"
        return f"{root}{sep}page={pg}"

    def build_search_url(self, query: str, page: int = 1, base: str | None = None) -> str:
        root = str(base or self.mirrors[0]).strip()
        q = quote(str(query or "").strip(), safe="")
        sep = "&" if "?" in root else "?"
        url = f"{root}{sep}q={q}" if q else root
        pg = max(1, int(page or 1))
        if pg > 1:
            url = f"{url}&page={pg}"
        return url

    def parse_catalog_html(self, html: str, *, base_url: str = "", page: int = 1) -> VhubCatalogPage:
        root = base_url or self.mirrors[0]
        parser = _GenericCardHTMLParser()
        try:
            parser.feed(str(html or ""))
        except Exception:  # noqa: BLE001
            pass

        items: list[VhubVideoItem] = []
        seen_urls: set[str] = set()
        for raw_href, raw_cover, raw_title in parser.cards:
            full_url = normalize_relative_url(raw_href, root)
            cover_url = normalize_relative_url(raw_cover, root)
            if not full_url or not cover_url or full_url in seen_urls:
                continue
            if is_blocked_ad_url(full_url) or is_blocked_ad_url(cover_url):
                continue
            try:
                safe_url = validate_vhub_url(full_url, allow_loopback_for_tests=self._allow_loopback_for_tests)
                safe_cover = validate_vhub_url(cover_url, allow_loopback_for_tests=self._allow_loopback_for_tests)
            except ValueError:
                continue
            title = html_unescape(raw_title or "").strip() or safe_url.rsplit("/", 1)[-1]
            if not is_compliant_vhub_text(title):
                continue
            seen_urls.add(safe_url)
            cov_hdrs = tuple(self.cover_headers(safe_cover).items())
            items.append(
                VhubVideoItem(
                    site_key=self.key,
                    video_id=safe_url.rstrip("/").rsplit("/", 1)[-1] or f"item-{len(items)}",
                    title=title[:160],
                    url=safe_url,
                    cover_url=safe_cover,
                    code=extract_av_code(title),
                    cover_headers=cov_hdrs,
                )
            )
            if len(items) >= 60:
                break

        pg = max(1, int(page or 1))
        return VhubCatalogPage(
            site_key=self.key,
            items=tuple(items),
            page=pg,
            has_next=len(items) >= 10,
            categories=tuple(self.categories()),
        )

    def parse_stream_html(self, html: str, item: VhubVideoItem) -> VhubStreamResult | None:
        doc = str(html or "")
        challenge = detect_challenge_kind(doc)
        if challenge is not None:
            raise VhubChallengeError(
                f"{self.title} 需要站点验证（{challenge}）",
                url=item.url or self.mirrors[0],
                kind=challenge,
            )
        ref = item.url or self.mirrors[0]
        res = extract_static_streams(
            doc,
            base_url=ref,
            default_headers=self.stream_headers("", referer_url=ref),
            allow_loopback_for_tests=self._allow_loopback_for_tests,
        )
        if res is None:
            return None
        return replace(
            res,
            headers=self.stream_headers(res.url, referer_url=ref),
            title=item.title or res.title,
            code=item.code or res.code,
        )

    def cover_headers(self, cover_url: str) -> dict[str, str]:
        del cover_url
        sp = urlsplit(self.mirrors[0])
        origin = f"{sp.scheme}://{sp.netloc}/" if sp.scheme and sp.netloc else ""
        hdrs = {
            "User-Agent": DEFAULT_DESKTOP_UA,
            "Accept": "image/avif,image/webp,image/*;q=0.8,*/*;q=0.8",
        }
        if origin:
            hdrs["Referer"] = origin
        return hdrs


SHAYU_DEFAULT_CATEGORIES: tuple[VhubCategory, ...] = (
    VhubCategory("all", "全部最新", ""),
    VhubCategory("20", "中文字幕", "20"),
    VhubCategory("1", "国产情色", "1"),
    VhubCategory("2", "日本无码", "2"),
    VhubCategory("3", "AV明星", "3"),
    VhubCategory("21", "网红主播", "21"),
    VhubCategory("22", "成人动漫", "22"),
    VhubCategory("23", "欧美情色", "23"),
    VhubCategory("24", "国模私拍", "24"),
    VhubCategory("25", "长腿丝袜", "25"),
    VhubCategory("26", "邻家人妻", "26"),
    VhubCategory("27", "韩国伦理", "27"),
    VhubCategory("28", "香港伦理", "28"),
    VhubCategory("31", "精品推荐", "31"),
)


def create_builtin_adapters() -> list[VhubSiteAdapter]:
    """Instantiate all 34 verified active built-in site adapters in default display order."""
    return [
        MacCmsVodAdapter(
            key="maccms_shayu",
            title="鲨鱼资源",
            api_url="https://shayuapi.com/api.php/provide/vod/",
            default_categories=SHAYU_DEFAULT_CATEGORIES,
        ),
        MacCmsVodAdapter(
            key="maccms_fanhao",
            title="番号资源",
            api_url="https://fhapi9.com/api.php/provide/vod/",
            mirrors=("http://fhapi9.com/api.php/provide/vod/",),
        ),
        MacCmsVodAdapter(
            key="maccms_hsck",
            title="仓库资源",
            api_url="https://hsckzy888.com/api.php/provide/vod/",
            mirrors=(
                "https://hsckzy.vip/api.php/provide/vod/",
                "http://hsckzy.vip/api.php/provide/vod/",
            ),
        ),
        MacCmsVodAdapter(
            key="maccms_155zy",
            title="155资源",
            api_url="https://155api.com/api.php/provide/vod/",
        ),
        MacCmsVodAdapter(
            key="maccms_91md",
            title="麻豆资源",
            api_url="https://91md.me/api.php/provide/vod/",
        ),
        MacCmsVodAdapter(
            key="maccms_kxgav",
            title="开心果资源",
            api_url="https://www.kxgav.com/api/json.php",
        ),
        MacCmsVodAdapter(
            key="maccms_jkun",
            title="JKUN资源",
            api_url="https://jkunzyapi.com/api.php/provide/vod/",
        ),
        MacCmsVodAdapter(
            key="maccms_xingba",
            title="杏吧资源",
            api_url="https://xingba222.com/api.php/provide/vod/",
            mirrors=("https://xingba111.com/api.php/provide/vod/",),
        ),
        MacCmsVodAdapter(
            key="maccms_lebo",
            title="乐播资源",
            api_url="https://lbapi9.com/api.php/provide/vod/",
        ),
        MacCmsVodAdapter(
            key="maccms_yutu",
            title="玉兔资源",
            api_url="https://apiyutu.com/api.php/provide/vod/",
        ),
        MacCmsVodAdapter(
            key="maccms_lajiao",
            title="辣椒资源",
            api_url="https://apilj.com/api.php/provide/vod/",
        ),
        MacCmsVodAdapter(
            key="maccms_didi",
            title="滴滴资源",
            api_url="https://api.ddapi.cc/api.php/provide/vod/",
        ),
        MacCmsVodAdapter(
            key="maccms_aosika",
            title="奥斯卡资源",
            api_url="https://aosikazy.com/api.php/provide/vod/",
        ),
        MacCmsVodAdapter(
            key="maccms_senlin",
            title="森林资源",
            api_url="https://slapibf.com/api.php/provide/vod/",
            mirrors=("https://beiyong.slapibf.com/api.php/provide/vod/",),
        ),
        MacCmsVodAdapter(
            key="maccms_naixx",
            title="奶香香资源",
            api_url="https://naixxzy.com/api.php/provide/vod/",
        ),
        MacCmsVodAdapter(
            key="maccms_souav",
            title="搜AV资源",
            api_url="https://api.souavzy.vip/api.php/provide/vod/",
        ),
        MissAvAdapter(),
        NjavTvAdapter(),
        MwAdapter(),
        P91Adapter(),
        EpornerAdapter(),
        XVideosAdapter(),
        XHamsterAdapter(),
        PornTrexAdapter(),
        JavBangersAdapter(),
        HQPornerAdapter(),
        RedTubeAdapter(),
        TnaFlixAdapter(),
        YouPornAdapter(),
        VJavAdapter(),
        TxxxAdapter(),
        EmpFlixAdapter(),
        JableAdapter(),
        AvpleAdapter(),
    ]


__all__ = [
    "AvpleAdapter",
    "EmpFlixAdapter",
    "EpornerAdapter",
    "GenericWebSiteAdapter",
    "HQPornerAdapter",
    "JableAdapter",
    "JavBangersAdapter",
    "MacCmsVodAdapter",
    "MissAvAdapter",
    "MwAdapter",
    "NjavTvAdapter",
    "P91Adapter",
    "PornTrexAdapter",
    "RedTubeAdapter",
    "SHAYU_DEFAULT_CATEGORIES",
    "TnaFlixAdapter",
    "TxxxAdapter",
    "VJavAdapter",
    "XHamsterAdapter",
    "XVideosAdapter",
    "YouPornAdapter",
    "create_builtin_adapters",
]
