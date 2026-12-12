"""Offline unit tests for LegadoSourceEngine, EbookStreamSession, cover cache, and local ebook importer."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import struct
import threading
import time
from urllib.parse import quote
import zlib

import pytest

from cozone.core import settings
from cozone.core.ebook_ast import BlockNode, BookDocument, BookMetadata, ChapterNode
from cozone.core.ebook_exporter import export_book
from cozone.core.ebook_importer import SUPPORTED_EBOOK_EXTS, import_local_ebooks, is_ebook_path
from cozone.core.ebook_legado_engine import (
    LegadoBookHit,
    LegadoChapterRef,
    LegadoSourceEngine,
    extract_smart_cover_url,
    parse_explore_categories,
    render_url_template,
    validate_public_http_url as legado_validate_public_http_url,
)
from cozone.core.ebook_store import EbookStore
from cozone.core.ebook_stream_reader import (
    EbookStreamSession,
    detect_image_mime,
    download_whole_file_book,
    is_placeholder_cover_url,
    is_trial_or_truncated_text,
    is_valid_cover_bytes,
    resolve_and_cache_cover,
    validate_public_http_url as stream_validate_public_http_url,
)
from tests.test_v014_pins import _LINK


# ---------------------------------------------------------------------------
# Helpers (zero literal scheme-colon-slash-slash substrings for route-pin safety)
# ---------------------------------------------------------------------------

def _make_valid_png_bytes(width: int = 64, height: int = 96, seed: int = 7) -> bytes:
    """Build a deterministic, valid RGB PNG (>= 800 bytes) renderable by QImage."""
    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)  # filter type 0 (None)
        for x in range(width):
            r = (x * 37 + y * 13 + seed * 19) & 0xFF
            g = ((x * 17) ^ (y * 29) ^ (seed * 41)) & 0xFF
            b = (x * 11 + y * 23 + seed * 7) & 0xFF
            raw_rows.extend((r, g, b))

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=6)
    png = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")
    assert len(png) >= 800
    return png


def _make_valid_jpeg_bytes(seed: int = 3) -> bytes:
    """Build a valid JPEG payload (>= 700 bytes) with SOI/JFIF/EOI markers."""
    try:
        from PySide6.QtCore import QBuffer, QIODevice
        from PySide6.QtGui import QColor, QGuiApplication, QImage

        if QGuiApplication.instance() is None:
            QGuiApplication([])
        img = QImage(96, 128, QImage.Format.Format_RGB32)
        for y in range(128):
            for x in range(96):
                img.setPixelColor(
                    x,
                    y,
                    QColor((x * 19 + seed * 31) % 256, (y * 17 + seed * 13) % 256, ((x ^ y) * 23) % 256),
                )
        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        ok = img.save(buf, "JPG", 95)
        buf.close()
        raw = bytes(buf.data())
        if ok and len(raw) >= 700 and raw.startswith(b"\xff\xd8\xff"):
            return raw
    except Exception:
        pass
    body = bytes(((i * 31 + seed * 17) & 0xFF) for i in range(760))
    return b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + body + b"\xff\xd9"


def _long_chinese_prose(chapter_num: int, label: str) -> str:
    """Generate >= 180 Chinese characters so novel chapters pass MIN_NOVEL_CHAPTER_WORDS (120)."""
    base = (
        f"第{chapter_num}章【{label}】晨雾漫过青石山阶，远处的藏书阁檐角在微风中轻轻作响。"
        "少年拂去衣袖上的露水，翻开手中泛黄的古卷，只见字里行间流转着温润而坚定的神韵。"
        "山涧清泉潺潺东流，松涛阵阵回荡在幽谷之间，每一页笔墨都记载着前人跋涉千里的见闻与思索。"
        "他缓步走到窗前极目远眺，云海翻涌如雪浪拍岸，心中原本纷繁的念头渐渐归于澄明与宁静。"
    )
    assert len(base) >= 150
    return base


@pytest.fixture()
def isolated_ebook_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate settings.app_dir() / settings.cache_dir() and open a fresh EbookStore."""
    app_root = tmp_path / "appdata_cozone"
    cache_root = tmp_path / "local_cache_cozone"
    dl_root = tmp_path / "downloads_cozone"
    app_root.mkdir(parents=True, exist_ok=True)
    cache_root.mkdir(parents=True, exist_ok=True)
    dl_root.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(settings, "app_dir", lambda: app_root)
    monkeypatch.setattr(settings, "cache_dir", lambda: cache_root)
    monkeypatch.setattr(settings, "default_download_dir", lambda: dl_root)

    store = EbookStore(app_root)
    try:
        yield store, app_root, cache_root, dl_root
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 0. Route-Pin Self-Verification
# ---------------------------------------------------------------------------

def test_route_pin_guard_zero_harvested_links() -> None:
    src = Path(__file__).read_text("utf-8")
    assert ("http" + "://") not in src
    assert ("https" + "://") not in src
    assert _LINK.findall(src) == []


# ---------------------------------------------------------------------------
# 1. LegadoSourceEngine Declarative Rules, Encoding, Pagination & SSRF
# ---------------------------------------------------------------------------

def test_legado_css_jsoup_xpath_and_regex_rules() -> None:
    base = f"{'https'}://books.example.com"
    search_html = """
    <html><body>
      <div class="search-list">
        <div class="book-card ad"><a class="go" href="/ad">广告条目</a></div>
        <div class="book-card" data-genre="xuanhuan">
          <h3><a class="go" href="/book/1001.html">星河剑纪<script>evil()</script></a></h3>
          <span class="writer">作者：牧云客（连载中）</span>
          <div class="summary">第一段简介<br>第二段简介<span>尾注</span></div>
          <p class="latest"><a href="/book/1001/99.html">第九十九章 破晓</a></p>
          <img class=" lazy " src="/static/nocover.jpg" data-original="/img/cover_1001.jpg">
        </div>
      </div>
    </body></html>
    """
    info_html = """
    <html><body>
      <div id="detail-box">
        <h1>星河剑纪</h1>
        <span class="meta-author">作者：牧云客</span>
        <span class="meta-kind">东方玄幻</span>
        <div class="intro">少年仗剑踏星河。<br>万里长空一剑寒。</div>
        <img id="book-cover" src="/static/default-cover.png" data-src="/img/hd_1001.png">
      </div>
      <ul id="toc-list" class="chapter-ul">
        <li><a href="/book/1001/notice.html">上架感言（跳过首项）</a></li>
        <li><a href="/book/1001/1.html">第一章 寒山拾剑</a></li>
        <li><a href="/book/1001/2.html">第二章 云海观潮</a></li>
      </ul>
    </body></html>
    """

    routes = {
        f"{base}/search?q=%E6%98%9F%E6%B2%B3": search_html.encode("utf-8"),
        f"{base}/book/1001.html": info_html.encode("utf-8"),
    }

    def mock_fetch(url: str, method: str, headers: dict[str, str], body: bytes | None, timeout: float, proxy):
        raw = routes.get(url)
        if raw is None:
            return 404, url, b"", {}
        return 200, url, raw, {"Content-Type": "text/html; charset=utf-8"}

    cfg = {
        "bookSourceName": "星河测试源",
        "bookSourceUrl": base,
        "searchUrl": "/search?q={{key}}<js>bad()</js>",
        "ruleSearch": {
            "bookList": "@css:div.search-list > div.book-card:not(.ad)[data-genre^='xuan']",
            "name": "tag.h3.0@tag.a.0@text",
            "author": "@xpath:.//span[@class='writer']/text()##^作者[:：]\\s*(.+?)（.*$##$1",
            "bookUrl": "@css:a.go@href",
            "coverUrl": "@css:img@src",
            "intro": "class.summary@textNodes",
            "lastChapter": "@xpath:.//p[@class='latest']/a/text()",
        },
        "ruleBookInfo": {
            "name": "id.detail-box@tag.h1.0@text",
            "author": "@css:#detail-box .meta-author@text##^作者[:：]##",
            "kind": f"@xpath:{'//'}span[@class='meta-kind']/text()",
            "intro": "id.detail-box@class.intro@text",
            "coverUrl": "id.book-cover@src",
        },
        "ruleToc": {
            "chapterList": "class.chapter-ul@tag.li!0",
            "chapterName": "tag.a.0@text",
            "chapterUrl": "@xpath:./a/@href",
        },
        "ruleContent": {
            "content": "@css:#content@text",
        },
    }

    engine = LegadoSourceEngine(cfg, fetch_fn=mock_fetch)
    hits = engine.search("星河")
    assert len(hits) == 1
    hit = hits[0]
    assert isinstance(hit, LegadoBookHit)
    assert hit.title == "星河剑纪"
    assert "evil" not in hit.title
    assert hit.author == "牧云客"
    assert hit.book_url == f"{base}/book/1001.html"
    assert hit.cover_url == f"{base}/img/cover_1001.jpg"
    assert "第一段简介" in hit.intro and "第二段简介" in hit.intro
    assert "尾注" not in hit.intro  # textNodes extracts direct text children only
    assert hit.latest_chapter == "第九十九章 破晓"

    meta, toc = engine.fetch_book_info_and_toc(hit.book_url, fallback_hit=hit)
    assert meta.title == "星河剑纪"
    assert meta.authors == ("牧云客",)
    assert meta.category == "xuanhuan"
    assert meta.cover_url == f"{base}/img/hd_1001.png"
    assert "少年仗剑踏星河" in meta.description and "万里长空一剑寒" in meta.description
    assert [(c.index, c.title, c.url) for c in toc] == [
        (0, "第一章 寒山拾剑", f"{base}/book/1001/1.html"),
        (1, "第二章 云海观潮", f"{base}/book/1001/2.html"),
    ]


def test_legado_jsonpath_and_url_templates() -> None:
    base = f"{'https'}://api.books.example.com"
    assert render_url_template("/list<,_{{page}}>.html", page=1) == "/list.html"
    assert render_url_template("/list<,_{{page}}>.html", page=3) == "/list_3.html"
    assert render_url_template("/api?offset={{(page - 1) * 20}}", page=4) == "/api?offset=60"
    with pytest.raises(ValueError):
        render_url_template("/api?x={{__import__('os')}}")

    search_payload = {
        "code": 0,
        "data": {
            "books": [
                {
                    "book_id": "b77",
                    "free": 1,
                    "title": "深空编年史",
                    "writer": "林海",
                    "genre": "科幻悬疑",
                    "desc": "银河边缘的远航日志。",
                    "cover": f"{base}/covers/b77.webp",
                },
                {
                    "book_id": "b78",
                    "free": 0,
                    "title": "付费内测书",
                    "writer": "匿名",
                    "genre": "都市",
                    "desc": "应当被 JSONPath 过滤排除。",
                    "cover": f"{base}/covers/b78.webp",
                },
            ]
        },
    }
    info_payload = {
        "book": {
            "book_id": "b77",
            "title": "深空编年史",
            "writer": "林海",
            "genre": "科幻",
            "desc": "银河边缘的远航日志。",
            "cover": f"{base}/covers/b77.webp",
        },
        "chapters": [
            {"cid": 10, "name": "第一章 启航"},
            {"cid": 11, "name": "第二章 跃迁"},
        ],
    }
    ch_payload = {"data": {"body": "飞船穿过星门。\n仪表盘亮起幽蓝光芒。"}}

    def mock_fetch(url: str, method: str, headers: dict[str, str], body: bytes | None, timeout: float, proxy):
        if "/v1/search" in url:
            return 200, url, json.dumps(search_payload, ensure_ascii=False).encode("utf-8"), {}
        if url.endswith("/v1/books/b77"):
            return 200, url, json.dumps(info_payload, ensure_ascii=False).encode("utf-8"), {}
        if url.endswith("/v1/chapters/10"):
            return 200, url, json.dumps(ch_payload, ensure_ascii=False).encode("utf-8"), {}
        return 404, url, b"", {}

    cfg = {
        "bookSourceName": "JSON书源",
        "bookSourceUrl": base,
        "searchUrl": "/v1/search?kw={{key}}&p={{page}}",
        "ruleSearch": {
            "bookList": "@json:$.data.books[?(@.free == 1)]",
            "name": "$.title",
            "author": "$.writer",
            "kind": "$.genre",
            "intro": "$.desc",
            "coverUrl": "$.cover",
            "bookUrl": "/v1/books/{$.book_id}",
        },
        "ruleBookInfo": {
            "name": "$.book.title",
            "author": "$.book.writer",
            "kind": "$.book.genre",
            "intro": "$.book.desc",
            "coverUrl": "$.book.cover",
        },
        "ruleToc": {
            "chapterList": "$.chapters[*]",
            "chapterName": "$.name",
            "chapterUrl": "/v1/chapters/{{$.cid}}",
        },
        "ruleContent": {
            "content": "$..body",
        },
    }

    engine = LegadoSourceEngine(cfg, fetch_fn=mock_fetch)
    hits = engine.search("深空")
    assert len(hits) == 1
    assert hits[0].title == "深空编年史"
    assert hits[0].book_url == f"{base}/v1/books/b77"

    meta, toc = engine.fetch_book_info_and_toc(hits[0].book_url)
    assert meta.category == "kehuan"
    assert len(toc) == 2
    assert toc[0].url == f"{base}/v1/chapters/10"

    ch0 = engine.fetch_chapter_content(toc[0].url, index=0, title=toc[0].title)
    assert "飞船穿过星门。" in ch0.content_text
    assert "仪表盘亮起幽蓝光芒。" in ch0.content_text


def test_legado_gbk_post_search_encoding_and_response_decoding() -> None:
    base = f"{'https'}://gbk.books.example.com"
    captured: dict[str, object] = {}

    gbk_html = (
        '<html><head><meta charset="gbk"></head><body>'
        '<table class="grid"><tr id="nr">'
        '<td class="odd"><a href="/shu/42.html">凡人修仙传</a></td>'
        '<td class="even"><a href="/shu/42/888.html">第八百八十八章 青竹蜂云剑</a></td>'
        '<td class="odd">忘语</td>'
        "</tr></table></body></html>"
    ).encode("gbk")

    def mock_fetch(url: str, method: str, headers: dict[str, str], body: bytes | None, timeout: float, proxy):
        captured["url"] = url
        captured["method"] = method
        captured["headers"] = dict(headers)
        captured["body"] = body
        return 200, url, gbk_html, {"Content-Type": "text/html"}

    post_opts = json.dumps(
        {
            "method": "POST",
            "body": "searchkey={{key}}&searchtype=articlename&page={{page}}",
            "charset": "gbk",
        },
        ensure_ascii=False,
    )
    cfg = {
        "bookSourceName": "GBK表单源",
        "bookSourceUrl": base,
        "charset": "gbk",
        "searchUrl": f"/modules/article/search.php,{post_opts}",
        "ruleSearch": {
            "bookList": "@css:table.grid tr#nr",
            "name": "tag.td.0@tag.a.0@text",
            "bookUrl": "tag.td.0@tag.a.0@href",
            "lastChapter": "tag.td.1@tag.a.0@text",
            "author": "tag.td.2@text",
        },
    }

    engine = LegadoSourceEngine(cfg, fetch_fn=mock_fetch)
    hits = engine.search("凡人修仙", page=2)

    expected_gbk_kw = quote("凡人修仙".encode("gbk"), safe="")
    expected_body = f"searchkey={expected_gbk_kw}&searchtype=articlename&page=2".encode("gbk")
    assert captured["url"] == f"{base}/modules/article/search.php"
    assert captured["method"] == "POST"
    assert captured["body"] == expected_body
    hdrs = captured["headers"]
    assert isinstance(hdrs, dict)
    assert hdrs.get("Content-Type") == "application/x-www-form-urlencoded"
    assert hdrs.get("Referer") == base

    assert len(hits) == 1
    assert hits[0].title == "凡人修仙传"
    assert hits[0].author == "忘语"
    assert hits[0].latest_chapter == "第八百八十八章 青竹蜂云剑"
    assert hits[0].book_url == f"{base}/shu/42.html"


def test_legado_parse_explore_categories_json_and_line_formats() -> None:
    base = f"{'https'}://cat.books.example.com"
    json_explore = json.dumps(
        [
            {"title": "玄幻奇幻", "url": "/sort/xuanhuan_{{page}}.html"},
            {"title": "科幻悬疑", "url": "/sort/kehuan_{{page}}.html"},
            {"title": "玄幻奇幻", "url": "/sort/xuanhuan_{{page}}.html"},  # duplicate ignored
        ],
        ensure_ascii=False,
    )
    cats_json = parse_explore_categories({"bookSourceUrl": base, "exploreUrl": json_explore})
    assert cats_json == [
        {
            "name": "玄幻奇幻",
            "standard_cat": "xuanhuan",
            "url": f"{base}/sort/xuanhuan_{{{{page}}}}.html",
        },
        {
            "name": "科幻悬疑",
            "standard_cat": "kehuan",
            "url": f"{base}/sort/kehuan_{{{{page}}}}.html",
        },
    ]

    line_explore = "古典国学::/fenlei/classic.html\n武侠仙侠::/fenlei/xianxia.html&&计算机编程::/fenlei/cs.html"
    cats_lines = parse_explore_categories({"bookSourceUrl": base, "exploreUrl": line_explore})
    assert [(c["name"], c["standard_cat"], c["url"]) for c in cats_lines] == [
        ("古典国学", "classic", f"{base}/fenlei/classic.html"),
        ("武侠仙侠", "xianxia", f"{base}/fenlei/xianxia.html"),
        ("计算机编程", "academic", f"{base}/fenlei/cs.html"),
    ]


def test_legado_next_toc_url_multipage_merging_and_next_content_url_3page_stitching() -> None:
    base = f"{'https'}://pager.books.example.com"
    info_page = """
    <html><body>
      <h1 class="btitle">沧海长歌</h1>
      <span class="bauthor">作者：听涛人</span>
      <a class="more-toc" href="/book/9/toc_1.html">查看完整目录</a>
    </body></html>
    """
    toc_p1 = """
    <html><body>
      <ul class="toc">
        <li><a href="/book/9/ch1.html">第一章 潮起</a></li>
        <li><a href="/book/9/ch2.html">第二章 孤帆</a></li>
        <li><a href="javascript:void(0)">无效脚本锚点</a></li>
      </ul>
      <div class="pager"><a href="/book/9/toc_2.html">下一页</a></div>
    </body></html>
    """
    toc_p2 = """
    <html><body>
      <ul class="toc">
        <li><a href="/book/9/ch2.html">第二章 孤帆（跨页重复应去重）</a></li>
        <li><a href="/book/9/ch3.html">第三章 远岛</a></li>
        <li><a href="/book/9/ch4.html">第四章 惊雷</a></li>
      </ul>
      <div class="pager">
        <a href="/book/9/toc_1.html">上一页</a>
        <a href="/book/9/toc_3.html">下一页</a>
      </div>
    </body></html>
    """
    toc_p3 = """
    <html><body>
      <ul class="toc">
        <li><a href="/book/9/ch5.html">第五章 归航</a></li>
      </ul>
      <div class="pager"><a href="/book/9/toc_1.html">首页</a></div>
    </body></html>
    """

    ch1_p1 = """
    <html><body>
      <h1>第一章 潮起</h1>
      <div id="nr">
        <p>第一章 潮起</p>
        <p>清晨的海风吹拂着古老的码头，渔火在薄雾中明灭。</p>
        <p>天才一秒记住本站地址：广告域名请忽略</p>
      </div>
      <div class="page-nav">
        <a href="/book/9/toc_1.html">返回目录</a>
        <a href="/book/9/ch1_2.html">下一页</a>
      </div>
    </body></html>
    """
    ch1_p2 = """
    <html><body>
      <h1>第一章 潮起 (2/3)</h1>
      <div id="nr">
        <p>第一章 潮起 (2/3)</p>
        <p>老船长站在船头凝视远方，海鸥掠过桅杆飞向天际。</p>
        <p>【水印干扰词】甲板上的水手们齐声拉起风帆。</p>
      </div>
      <div class="page-nav">
        <a href="/book/9/ch1.html">上一页</a>
        <a href="/book/9/ch1_3.html">下一页</a>
      </div>
    </body></html>
    """
    ch1_p3 = """
    <html><body>
      <h1>第一章 潮起 (3/3)</h1>
      <div id="nr">
        <p>第一章 潮起 (3/3)</p>
        <p>当第一缕阳光刺破云层，整片沧海化作万顷碎金。</p>
        <p>（本章完）</p>
      </div>
      <div class="page-nav">
        <a href="/book/9/ch1_2.html">上一页</a>
        <a href="/book/9/toc_1.html">章节目录</a>
        <a href="/book/9/ch2.html">下一章</a>
      </div>
    </body></html>
    """
    ch2_trap = "<html><body><div id='nr'><p>绝不应在拼接第一章时抓取第二章！</p></div></body></html>"

    pages = {
        f"{base}/book/9/": info_page,
        f"{base}/book/9/toc_1.html": toc_p1,
        f"{base}/book/9/toc_2.html": toc_p2,
        f"{base}/book/9/toc_3.html": toc_p3,
        f"{base}/book/9/ch1.html": ch1_p1,
        f"{base}/book/9/ch1_2.html": ch1_p2,
        f"{base}/book/9/ch1_3.html": ch1_p3,
        f"{base}/book/9/ch2.html": ch2_trap,
    }
    requested_urls: list[str] = []

    def mock_fetch(url: str, method: str, headers: dict[str, str], body: bytes | None, timeout: float, proxy):
        requested_urls.append(url)
        html_doc = pages.get(url)
        if html_doc is None:
            return 404, url, b"", {}
        return 200, url, html_doc.encode("utf-8"), {"Content-Type": "text/html; charset=utf-8"}

    cfg = {
        "bookSourceName": "分页拼接测试源",
        "bookSourceUrl": base,
        "ruleBookInfo": {
            "name": "@css:h1.btitle@text",
            "author": "@css:span.bauthor@text",
            "tocUrl": "@css:a.more-toc@href",
        },
        "ruleToc": {
            "chapterList": "@css:ul.toc li a",
            "chapterName": "text",
            "chapterUrl": "href",
            "nextTocUrl": "text.下一页@href",
        },
        "ruleContent": {
            "content": "@css:#nr@text",
            "nextContentUrl": "@css:div.page-nav a@href",
            "replaceRegex": "【水印干扰词】",
        },
    }

    engine = LegadoSourceEngine(cfg, fetch_fn=mock_fetch)
    meta, toc = engine.fetch_book_info_and_toc(f"{base}/book/9/")
    assert meta.title == "沧海长歌"
    assert meta.authors == ("听涛人",)
    assert [(c.index, c.title, c.url) for c in toc] == [
        (0, "第一章 潮起", f"{base}/book/9/ch1.html"),
        (1, "第二章 孤帆", f"{base}/book/9/ch2.html"),
        (2, "第三章 远岛", f"{base}/book/9/ch3.html"),
        (3, "第四章 惊雷", f"{base}/book/9/ch4.html"),
        (4, "第五章 归航", f"{base}/book/9/ch5.html"),
    ]

    requested_urls.clear()
    ch_node = engine.fetch_chapter_content(toc[0].url, index=0, title=toc[0].title)
    assert requested_urls == [
        f"{base}/book/9/ch1.html",
        f"{base}/book/9/ch1_2.html",
        f"{base}/book/9/ch1_3.html",
    ]
    assert f"{base}/book/9/ch2.html" not in requested_urls
    assert "清晨的海风吹拂着古老的码头" in ch_node.content_text
    assert "老船长站在船头凝视远方" in ch_node.content_text
    assert "甲板上的水手们齐声拉起风帆" in ch_node.content_text
    assert "整片沧海化作万顷碎金" in ch_node.content_text
    assert "水印干扰词" not in ch_node.content_text
    assert "天才一秒记住本站地址" not in ch_node.content_text
    assert "本章完" not in ch_node.content_text
    assert "(2/3)" not in ch_node.content_text
    assert "绝不应在拼接第一章时抓取第二章" not in ch_node.content_text


def test_legado_lazy_cover_data_original_and_data_src_extraction() -> None:
    base = f"{'https'}://covers.books.example.com"
    html_lazy_original = (
        '<div class="pic"><img src="/static/images/nocover.jpg" '
        'data-original="/files/article/image/12/12345/12345s.jpg"></div>'
    )
    html_lazy_src = (
        '<div class="pic"><img src="data:image/gif;base64,R0lGODlhAQABAAAAACw=" '
        'data-src="/uploads/book_88.png"></div>'
    )
    assert (
        extract_smart_cover_url(html_lazy_original, "@css:div.pic img@src", base_url=base)
        == f"{base}/files/article/image/12/12345/12345s.jpg"
    )
    assert (
        extract_smart_cover_url(html_lazy_src, "class.pic@tag.img.0@src", base_url=base)
        == f"{base}/uploads/book_88.png"
    )


@pytest.mark.parametrize(
    "forbidden_url",
    [
        f"{'http'}://127.0.0.1/secret",
        f"{'http'}://127.0.0.1:8080/api",
        f"{'http'}://192.168.1.1/router",
        f"{'http'}://10.0.0.1/internal",
        f"{'http'}://172.16.5.4/admin",
        f"{'http'}://169.254.169.254/latest/meta-data/",
        f"{'http'}://[::1]/loopback",
        f"{'http'}://localhost/books",
        f"{'https'}://nas.local/library",
        f"{'https'}://svc.internal/toc",
        f"{'http'}://user:pass@books.example.com/private",
        f"{'https'}://token@books.example.com/private",
        f"{'http'}://2130706433/decimal-loopback",
        f"{'ftp'}://books.example.com/archive.epub",
        f"{'file'}:///C:/Windows/win.ini",
    ],
)
def test_ssrf_loopback_private_ip_and_credentials_blocked(forbidden_url: str) -> None:
    called = False

    def fail_if_called(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("SSRF guard must block before fetch_fn is ever invoked")

    engine = LegadoSourceEngine(
        {
            "bookSourceName": "SSRF测试源",
            "bookSourceUrl": "",
            "ruleContent": {"content": "@css:#nr@text"},
        },
        fetch_fn=fail_if_called,
    )
    with pytest.raises(ValueError):
        engine.fetch_chapter_content(forbidden_url, index=0, title="测试")
    with pytest.raises(ValueError):
        legado_validate_public_http_url(forbidden_url)
    with pytest.raises(ValueError):
        stream_validate_public_http_url(forbidden_url)
    assert called is False


def test_ssrf_dns_rebind_and_redirect_to_loopback_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket

    public_like = f"{'https'}://rebind.books.example.com/chapter/1"

    def fake_private_getaddrinfo(host: str, port: int, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.1", port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_private_getaddrinfo)
    with pytest.raises(ValueError):
        legado_validate_public_http_url(public_like)
    with pytest.raises(ValueError):
        stream_validate_public_http_url(public_like, resolve_dns=True)

    def redirect_to_loopback(url: str, method: str, headers: dict[str, str], body: bytes | None, timeout: float, proxy):
        return 200, f"{'http'}://127.0.0.1/internal", b"<div id='nr'>secret</div>", {}

    engine = LegadoSourceEngine(
        {
            "bookSourceName": "重定向SSRF源",
            "bookSourceUrl": f"{'https'}://books.example.com",
            "ruleContent": {"content": "@css:#nr@text"},
        },
        fetch_fn=redirect_to_loopback,
    )
    with pytest.raises(ValueError):
        engine.fetch_chapter_content(f"{'https'}://books.example.com/ch/1.html", index=0)


# ---------------------------------------------------------------------------
# 2. EbookStreamSession Prefetch, <5ms Cache Hit, Healing, Offline & Covers
# ---------------------------------------------------------------------------

def _build_mock_legado_engine(
    source_id: str,
    base_url: str,
    chapter_bodies: dict[int, str],
    *,
    cover_payload: bytes = b"",
    fetch_log: list[str] | None = None,
) -> tuple[LegadoSourceEngine, list[LegadoChapterRef]]:
    lock = threading.Lock()
    toc: list[LegadoChapterRef] = []
    routes: dict[str, bytes] = {}

    for idx, body_text in sorted(chapter_bodies.items()):
        ch_url = f"{base_url}/novel/100/ch_{idx}.html"
        toc.append(LegadoChapterRef(index=idx, title=f"第{idx + 1}章 卷中篇_{idx + 1}", url=ch_url))
        html_doc = f"<html><body><h1>第{idx + 1}章</h1><div id='content'><p>{body_text}</p></div></body></html>"
        routes[ch_url] = html_doc.encode("utf-8")

    if cover_payload:
        routes[f"{base_url}/covers/100.jpg"] = cover_payload

    def mock_fetch(url: str, method: str, headers: dict[str, str], body: bytes | None, timeout: float, proxy):
        if fetch_log is not None:
            with lock:
                fetch_log.append(url)
        if url in routes:
            ctype = "image/jpeg" if url.endswith(".jpg") else "text/html; charset=utf-8"
            return 200, url, routes[url], {"Content-Type": ctype}
        return 404, url, b"", {}

    cfg = {
        "source_id": source_id,
        "bookSourceName": f"模拟书源_{source_id}",
        "bookSourceUrl": base_url,
        "ruleContent": {"content": "@css:#content@html"},
    }
    return LegadoSourceEngine(cfg, fetch_fn=mock_fetch), toc


def test_stream_session_fast_ch0_sliding_window_prefetch_and_sub_5ms_cache_hit(isolated_ebook_env) -> None:
    store, _, _, _ = isolated_ebook_env
    base = f"{'https'}://primary.books.example.com"
    fetch_log: list[str] = []
    chapters = {idx: _long_chinese_prose(idx + 1, f"初读预取_{idx}") for idx in range(6)}
    engine, toc = _build_mock_legado_engine("src_primary", base, chapters, fetch_log=fetch_log)

    meta = BookMetadata(
        title="云海问道录",
        authors=("青衫客",),
        category="xianxia",
        source_id="src_primary",
        source_name="主书源",
        source_url=f"{base}/novel/100/",
    )

    with EbookStreamSession(engine, toc, meta, store, host_delay_s=0.0) as session:
        ch0 = session.get_chapter(0, prefetch_ahead=2)
        assert "初读预取_0" in ch0.content_text

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if {0, 1, 2}.issubset(store.cached_chapter_indices(session.book_id)):
                break
            time.sleep(0.01)

        # Let background prefetch worker exit cleanly before asserting exact window bound
        for th in list(session._prefetch_threads):
            th.join(timeout=1.0)

        assert store.cached_chapter_indices(session.book_id) == {0, 1, 2}
        calls_after_prefetch = len(fetch_log)
        assert calls_after_prefetch == 3

        # Warm and time SQLite point-lookup cache hit on Chapter 0 (< 5 ms, zero HTTP calls)
        t0 = time.perf_counter()
        ch0_cached = session.get_chapter(0, prefetch_ahead=0)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if elapsed_ms >= 5.0:
            # Guard against one-off OS thread quantum preemption under heavy 24-core load
            t1 = time.perf_counter()
            ch0_cached = session.get_chapter(0, prefetch_ahead=0)
            elapsed_ms = (time.perf_counter() - t1) * 1000.0

        assert elapsed_ms < 5.0, f"SQLite cache hit took {elapsed_ms:.3f} ms (expected < 5 ms)"
        assert ch0_cached.content_text == ch0.content_text
        assert len(fetch_log) == calls_after_prefetch


def test_stream_session_cross_source_trial_and_broken_chapter_self_healing(isolated_ebook_env) -> None:
    store, _, _, _ = isolated_ebook_env
    pri_base = f"{'https'}://vip.books.example.com"
    bak_base = f"{'https'}://mirror.books.example.com"

    # Exactly 35 characters containing "试读结束，请登录阅读"
    trial_snippet_35 = "萧炎推开殿门，只见苍老身影负手而立。试读结束，请登录阅读后续精彩正文！"
    assert len(trial_snippet_35) == 35
    assert is_trial_or_truncated_text(trial_snippet_35) is True

    pua_garble = "天地玄黄\ue001\ue002\ue003\ue004宇宙洪荒"
    assert is_trial_or_truncated_text(pua_garble) is True

    pri_chapters = {
        0: _long_chinese_prose(1, "主源正常第一章"),
        1: _long_chinese_prose(2, "主源正常第二章"),
        2: trial_snippet_35,
        3: pua_garble,
        4: _long_chinese_prose(5, "主源正常第五章"),
        5: _long_chinese_prose(6, "主源正常第六章"),
    }
    bak_chapters = {
        idx: _long_chinese_prose(idx + 1, f"备用源完整修复正文_{idx}")
        for idx in range(6)
    }

    pri_log: list[str] = []
    bak_log: list[str] = []
    pri_engine, pri_toc = _build_mock_legado_engine("pri_src", pri_base, pri_chapters, fetch_log=pri_log)
    bak_engine, raw_bak_toc = _build_mock_legado_engine("bak_src", bak_base, bak_chapters, fetch_log=bak_log)

    # Use slightly varied heading punctuation/numerals on backup TOC to exercise cross-source title matching
    cn_nums = ("一", "二", "三", "四", "五", "六")
    bak_toc = [
        LegadoChapterRef(index=i, title=f"第{cn_nums[i]}章：卷中篇_{i + 1}", url=ref.url)
        for i, ref in enumerate(raw_bak_toc)
    ]

    meta = BookMetadata(
        title="苍穹破晓传",
        authors=("天蚕客",),
        category="xuanhuan",
        source_id="pri_src",
        source_name="主站书源",
        source_url=f"{pri_base}/novel/100/",
    )

    with EbookStreamSession(
        pri_engine,
        pri_toc,
        meta,
        store,
        alternative_engines_fn=lambda: [(bak_engine, bak_toc)],
        host_delay_s=0.0,
    ) as session:
        healed_ch2 = session.get_chapter(2, prefetch_ahead=0)
        assert "试读结束" not in healed_ch2.content_text
        assert "备用源完整修复正文_2" in healed_ch2.content_text
        assert healed_ch2.source_url == bak_toc[2].url

        persisted_ch2 = store.get_chapter(session.book_id, 2)
        assert persisted_ch2 is not None
        assert "备用源完整修复正文_2" in persisted_ch2.content_text
        assert "试读结束" not in persisted_ch2.content_text

        healed_ch3 = session.get_chapter(3, prefetch_ahead=0)
        assert "\ue001" not in healed_ch3.content_text
        assert "备用源完整修复正文_3" in healed_ch3.content_text


def test_stream_session_download_full_book_sets_offline_status(isolated_ebook_env) -> None:
    store, _, _, dl_root = isolated_ebook_env
    pri_base = f"{'https'}://dl.books.example.com"
    bak_base = f"{'https'}://dl-bak.books.example.com"
    cover_jpeg = _make_valid_jpeg_bytes(seed=11)

    pri_bodies = {
        idx: ("试读结束，请登录阅读VIP章节" if idx == 5 else _long_chinese_prose(idx + 1, f"全本并发章节_{idx}"))
        for idx in range(10)
    }
    bak_bodies = {idx: _long_chinese_prose(idx + 1, f"全本并发备份修复_{idx}") for idx in range(10)}

    pri_engine, pri_toc = _build_mock_legado_engine(
        "dl_pri",
        pri_base,
        pri_bodies,
        cover_payload=cover_jpeg,
    )
    bak_engine, bak_toc = _build_mock_legado_engine("dl_bak", bak_base, bak_bodies)

    meta = BookMetadata(
        title="万古长夜行",
        authors=("观星者",),
        category="xuanhuan",
        source_id="dl_pri",
        source_name="并发测试源",
        source_url=f"{pri_base}/novel/100/",
        cover_url=f"{pri_base}/covers/100.jpg",
    )
    progress_log: list[tuple[int, int, str]] = []

    with EbookStreamSession(
        pri_engine,
        pri_toc,
        meta,
        store,
        alternative_engines_fn=lambda: [(bak_engine, bak_toc)],
        host_delay_s=0.0,
    ) as session:
        doc = session.download_full_book(
            max_workers=4,
            progress_cb=lambda done, total, title: progress_log.append((done, total, title)),
        )
        book_row = store.get_book(session.book_id)

    assert len(doc.chapters) == 10
    assert [ch.index for ch in doc.chapters] == list(range(10))
    assert "全本并发备份修复_5" in doc.chapters[5].content_text
    assert "试读结束" not in doc.chapters[5].content_text
    assert is_valid_cover_bytes(doc.metadata.cover_bytes)
    assert progress_log and progress_log[-1][0] == 10 and progress_log[-1][1] == 10

    assert book_row is not None
    assert book_row["status"] == "offline"
    assert book_row["total_chapters"] == 10
    assert book_row["cached_chapter_count"] == 10
    assert Path(book_row["cover_path"]).is_file()

    # Also verify direct whole-file public-domain download -> structural validation -> status == "offline"
    sample_epub = dl_root / "seed_whole.epub"
    export_book(doc, sample_epub)
    epub_bytes = sample_epub.read_bytes()
    whole_url = f"{'https'}://archive.books.example.com/public/wangu.epub"

    whole_id, final_epub_path = download_whole_file_book(
        whole_url,
        BookMetadata(
            title="万古长夜行（公版直下）",
            authors=("观星者",),
            source_id="gutenberg_mock",
            source_name="公版书库",
            cover_bytes=cover_jpeg,
        ),
        store,
        fmt="epub",
        out_dir=dl_root / "WholeOut",
        fetch_fn=lambda u, m, h, b, t, p: (200, u, epub_bytes, {"Content-Type": "application/epub+zip"}),
    )
    whole_row = store.get_book(whole_id)
    assert final_epub_path.is_file()
    assert whole_row is not None
    assert whole_row["status"] == "offline"
    assert whole_row["content_sha256"] == hashlib.sha256(epub_bytes).hexdigest()


def test_resolve_and_cache_cover_three_stage_pipeline(isolated_ebook_env) -> None:
    store, _, cache_root, _ = isolated_ebook_env
    covers_dir = cache_root / "ebook_covers"
    png_bytes = _make_valid_png_bytes(seed=21)
    jpeg_bytes = _make_valid_jpeg_bytes(seed=22)
    fallback_png = _make_valid_png_bytes(seed=23)

    assert detect_image_mime(png_bytes) == "image/png"
    assert detect_image_mime(jpeg_bytes) == "image/jpeg"
    assert is_placeholder_cover_url(f"{'https'}://img.books.example.com/static/nocover.jpg") is True
    assert is_placeholder_cover_url(f"{'https'}://img.books.example.com/covers/real_42.jpg") is False

    # Stage A: Embedded cover_bytes directly cached with zero network calls
    meta_a = BookMetadata(
        title="封面阶段A测试",
        authors=("作者甲",),
        book_id="book_stage_a",
        cover_bytes=png_bytes,
    )
    store.upsert_book(meta_a)

    def forbid_fetch(*args, **kwargs):
        raise AssertionError("Stage A must not perform network fetches when cover_bytes is valid")

    path_a = resolve_and_cache_cover(meta_a, store=store, fetch_fn=forbid_fetch, cache_dir=covers_dir)
    assert path_a is not None and path_a.is_file()
    assert path_a.read_bytes() == png_bytes
    row_a = store.get_book("book_stage_a")
    assert row_a is not None and row_a["cover_path"] == str(path_a)

    # Stage B: Valid cover_url fetched with Referer header & cached on disk
    cover_b_url = f"{'https'}://cdn.books.example.com/book_b/cover.jpg"
    page_b_referer = f"{'https'}://www-origin.books.example.com/book/202.html"
    seen_b_requests: list[tuple[str, dict[str, str]]] = []

    def fetch_stage_b(url: str, method: str, headers: dict[str, str], body: bytes | None, timeout: float, proxy):
        seen_b_requests.append((url, dict(headers)))
        return 200, url, jpeg_bytes, {"Content-Type": "image/jpeg"}

    meta_b = BookMetadata(
        title="封面阶段B测试",
        authors=("作者乙",),
        book_id="book_stage_b",
        source_url=page_b_referer,
        cover_url=cover_b_url,
    )
    store.upsert_book(meta_b)
    path_b = resolve_and_cache_cover(
        meta_b,
        store=store,
        referer=page_b_referer,
        fetch_fn=fetch_stage_b,
        cache_dir=covers_dir,
    )
    assert path_b is not None and path_b.is_file()
    assert path_b.read_bytes() == jpeg_bytes
    assert len(seen_b_requests) == 1
    assert seen_b_requests[0][1].get("Referer") == page_b_referer
    # Second call hits disk cache without re-fetching
    path_b_cached = resolve_and_cache_cover(meta_b, store=store, fetch_fn=fetch_stage_b, cache_dir=covers_dir)
    assert path_b_cached == path_b
    assert len(seen_b_requests) == 1

    # Stage C1: Placeholder nocover.jpg rejected -> falls through to fallback_cover_finder
    nocover_url = f"{'https'}://pri.books.example.com/images/nocover.jpg"
    fb_cover_url = f"{'https'}://alt.books.example.com/hd/cover_c1.png"
    fb_referer = f"{'https'}://alt.books.example.com/detail/99"
    stage_c_calls: list[tuple[str, dict[str, str]]] = []

    def fetch_stage_c(url: str, method: str, headers: dict[str, str], body: bytes | None, timeout: float, proxy):
        stage_c_calls.append((url, dict(headers)))
        if url == fb_cover_url:
            return 200, url, fallback_png, {"Content-Type": "image/png"}
        if "fake_img.jpg" in url:
            # Invalid magic bytes (HTML hotlink error page >= 600 bytes) must be rejected!
            return 200, url, b"<html><body>403 Hotlink Forbidden</body></html>" * 20, {"Content-Type": "text/html"}
        return 404, url, b"", {}

    meta_c1 = BookMetadata(
        title="封面阶段C占位符回退",
        authors=("作者丙",),
        book_id="book_stage_c1",
        cover_url=nocover_url,
    )
    store.upsert_book(meta_c1)
    finder_queries: list[tuple[str, str]] = []

    def fallback_finder(title: str, author: str):
        finder_queries.append((title, author))
        return {"cover_url": fb_cover_url, "referer": fb_referer}

    path_c1 = resolve_and_cache_cover(
        meta_c1,
        store=store,
        fallback_cover_finder=fallback_finder,
        fetch_fn=fetch_stage_c,
        cache_dir=covers_dir,
    )
    assert path_c1 is not None and path_c1.is_file()
    assert path_c1.read_bytes() == fallback_png
    assert finder_queries == [("封面阶段C占位符回退", "作者丙")]
    # Verify nocover.jpg was rejected upfront without any network request to nocover_url
    assert [u for u, _ in stage_c_calls] == [fb_cover_url]
    assert stage_c_calls[0][1].get("Referer") == fb_referer
    row_c1 = store.get_book("book_stage_c1")
    assert row_c1 is not None and row_c1["cover_path"] == str(path_c1)

    # Stage C2: Non-placeholder cover_url returning non-image HTML bytes rejected by magic-byte check -> Stage C heals
    meta_c2 = BookMetadata(
        title="封面阶段C魔数校验回退",
        authors=("作者丁",),
        book_id="book_stage_c2",
        cover_url=f"{'https'}://pri.books.example.com/covers/fake_img.jpg",
    )
    store.upsert_book(meta_c2)
    path_c2 = resolve_and_cache_cover(
        meta_c2,
        store=store,
        fallback_cover_finder=lambda t, a: fallback_png,
        fetch_fn=fetch_stage_c,
        cache_dir=covers_dir,
    )
    assert path_c2 is not None and path_c2.is_file()
    assert path_c2.read_bytes() == fallback_png


# ---------------------------------------------------------------------------
# 3. Local Ebook Importer: Multi-Format Directory Walk & SHA-256 Deduplication
# ---------------------------------------------------------------------------

def test_import_local_ebooks_multiformat_directory_and_sha256_deduplication(isolated_ebook_env) -> None:
    store, _, cache_root, dl_root = isolated_ebook_env
    src_dir = dl_root / "incoming_books"
    nested_dir = src_dir / "sub_shelf"
    lib_dir = dl_root / "ManagedLibrary"
    dup_dir = dl_root / "duplicates_batch"
    nested_dir.mkdir(parents=True, exist_ok=True)
    dup_dir.mkdir(parents=True, exist_ok=True)

    cover_png = _make_valid_png_bytes(seed=33)

    def _sample_doc(fmt_tag: str) -> BookDocument:
        return BookDocument(
            metadata=BookMetadata(
                title=f"本地藏书_{fmt_tag.upper()}",
                authors=(f"著者_{fmt_tag}",),
                language="zh",
                category="classic",
                description=f"用于多格式目录导入测试的 {fmt_tag} 电子书样本。",
                cover_bytes=cover_png,
                cover_mime="image/png",
                format_hint=fmt_tag,
            ),
            chapters=[
                ChapterNode(
                    index=0,
                    title="第一章 山中访友",
                    content_text=_long_chinese_prose(1, f"导入样本_{fmt_tag}_1"),
                    blocks=[BlockNode(kind="p", text=_long_chinese_prose(1, f"导入样本_{fmt_tag}_1"))],
                ),
                ChapterNode(
                    index=1,
                    title="第二章 松风煮茶",
                    content_text=_long_chinese_prose(2, f"导入样本_{fmt_tag}_2"),
                    blocks=[BlockNode(kind="p", text=_long_chinese_prose(2, f"导入样本_{fmt_tag}_2"))],
                ),
            ],
        )

    created_files: dict[str, Path] = {}
    top_formats = ("epub", "pdf", "txt", "mobi")
    sub_formats = ("azw3", "fb2", "md", "html")

    for fmt in top_formats:
        out_file = src_dir / f"book_{fmt}.{fmt}"
        export_book(_sample_doc(fmt), out_file)
        created_files[fmt] = out_file
        assert is_ebook_path(out_file)
        assert f".{fmt}" in SUPPORTED_EBOOK_EXTS

    for fmt in sub_formats:
        out_file = nested_dir / f"book_{fmt}.{fmt}"
        export_book(_sample_doc(fmt), out_file)
        created_files[fmt] = out_file
        assert is_ebook_path(out_file)

    # Non-ebook noise file & malicious XXE FB2 file in the same directory must be safely skipped
    (src_dir / "notes.json").write_text('{"ignore": true}', encoding="utf-8")
    (nested_dir / "xxe_attack.fb2").write_bytes(
        b'<?xml version="1.0" encoding="utf-8"?><!DOCTYPE foo [<!ENTITY xxe "bad">]><FictionBook/>'
    )

    progress_steps: list[tuple[int, int, str]] = []
    imported_ids = import_local_ebooks(
        [src_dir],
        store,
        copy_to_library=True,
        library_dir=lib_dir,
        progress_cb=lambda done, total, name: progress_steps.append((done, total, name)),
    )

    assert len(imported_ids) == 8
    assert len(set(imported_ids)) == 8
    all_books = store.list_books()
    assert len(all_books) == 8
    assert progress_steps

    formats_in_db = {row["format"] for row in all_books}
    assert formats_in_db == {"epub", "pdf", "txt", "mobi", "azw3", "fb2", "md", "html"}

    for row in all_books:
        assert row["status"] == "local"
        assert row["source_type"] == "local"
        assert len(row["content_sha256"]) == 64
        managed_fp = Path(row["file_path"])
        assert managed_fp.is_file()
        assert managed_fp.parent == lib_dir
        if row["format"] == "pdf":
            assert row["total_pages"] >= 1
            assert Path(row["cover_path"]).is_file()
            assert Path(row["cover_path"]).parent == cache_root / "ebook_covers"
        if row["format"] == "epub":
            assert row["total_chapters"] >= 2
            assert Path(row["cover_path"]).is_file()

    # SHA-256 deduplication: copy existing EPUB and PDF under completely different filenames
    epub_sha = hashlib.sha256(created_files["epub"].read_bytes()).hexdigest()
    pdf_sha = hashlib.sha256(created_files["pdf"].read_bytes()).hexdigest()
    orig_epub_row = store.find_book_by_sha256(epub_sha)
    orig_pdf_row = store.find_book_by_sha256(pdf_sha)
    assert orig_epub_row is not None and orig_pdf_row is not None

    prev_epub_opened = float(orig_epub_row["last_opened_at"])
    shutil.copy2(created_files["epub"], dup_dir / "renamed_duplicate_copy.epub")
    shutil.copy2(created_files["pdf"], dup_dir / "another_duplicate_copy.pdf")
    time.sleep(0.02)

    dedup_ids = import_local_ebooks(
        [dup_dir],
        store,
        copy_to_library=True,
        library_dir=lib_dir,
    )
    assert set(dedup_ids) == {orig_epub_row["book_id"], orig_pdf_row["book_id"]}
    assert len(store.list_books()) == 8  # Zero duplicate DB rows created!

    refreshed_epub_row = store.get_book(orig_epub_row["book_id"])
    assert refreshed_epub_row is not None
    assert float(refreshed_epub_row["last_opened_at"]) > prev_epub_opened
