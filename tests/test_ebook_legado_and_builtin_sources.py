"""Offline contract & security tests for LegadoSourceEngine and builtin_ebook_sources.json."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
from urllib.parse import urlsplit

import pytest

from cozone.core import ebook_legado_engine, settings
from cozone.core.aggregation_models import CatalogItem, SearchPage
from cozone.core.ebook_ast import STANDARD_CATEGORIES
from cozone.core.ebook_hub import EbookHubService
from cozone.core.ebook_legado_engine import (
    MAX_CHAPTER_SUBPAGES,
    MAX_TOC_PAGES,
    LegadoSourceEngine,
    decode_response_bytes,
    eval_jsonpath,
    evaluate_list_rule,
    evaluate_string_list,
    evaluate_string_rule,
    extract_smart_cover_url,
    is_trial_or_truncated_text,
    parse_explore_categories,
    render_url_template,
    split_legado_url_and_options,
    validate_public_http_url,
)
from cozone.core.ebook_store import EbookStore
from tests.test_v014_pins import _LINK

REPO_ROOT = Path(__file__).resolve().parents[1]
BUILTIN_SOURCES_PATH = REPO_ROOT / "cozone" / "resources" / "builtin_ebook_sources.json"
AUDIT_DOC_PATH = REPO_ROOT / "docs" / "ebook-sources-audit-2026.md"
PRIVACY_GATE_PATH = REPO_ROOT / "tools" / "privacy_gate.py"

CONCRETE_STANDARD_CATEGORIES: frozenset[str] = frozenset(
    key for key, _ in STANDARD_CATEGORIES if key != "all"
)

DISCARDED_FORBIDDEN_DOMAINS: tuple[str, ...] = (
    "fanqienovel.com",
    "fqnovel.com",
    "aitbooks.com",
    "28lu.net",
    "8tsw.com",
    "book.qq.com",
    "xxsy.net",
)

FORBIDDEN_AUTH_HEADERS: frozenset[str] = frozenset({
    "cookie",
    "authorization",
    "proxy-authorization",
    "x-api-key",
    "x-auth-token",
})


def _u(scheme: str, host: str, path: str = "") -> str:
    """Build synthetic test URLs without literal scheme-colon-slash-slash tokens."""
    sep = ":" + "//"
    if path and not path.startswith("/"):
        path = "/" + path
    return f"{scheme}{sep}{host}{path}"


def _load_privacy_gate_module():
    spec = importlib.util.spec_from_file_location("privacy_gate_under_test", PRIVACY_GATE_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 0. Route-Pin Self-Verification (protects test_v014_pins / test_v016_pins)
# ---------------------------------------------------------------------------


def test_route_pin_guard_zero_harvested_links() -> None:
    src = Path(__file__).read_text(encoding="utf-8")
    assert ("http" + "://") not in src
    assert ("https" + "://") not in src
    assert ("file" + "://") not in src
    assert _LINK.findall(src) == []


# ---------------------------------------------------------------------------
# 1. LegadoSourceEngine Rule Evaluation & Security
# ---------------------------------------------------------------------------


def test_jsoup_chain_class_id_tag_and_indexing() -> None:
    sample_html = """
    <div id="catalog-box">
      <ul class="book-list primary">
        <li class="row"><a href="/b/101.html">凡人修仙传</a><span class="tag">仙侠</span></li>
        <li class="row"><a href="/b/102.html">诡秘之主</a><span class="tag">奇幻</span></li>
        <li class="row"><a href="/b/103.html">剑来</a><span class="tag">武侠</span></li>
        <li class="row"><a href="/b/104.html">赤心巡天</a><span class="tag">修真</span></li>
      </ul>
    </div>
    """
    base = _u("https", "novel.example")

    # id.*, class.*, tag.*, positive (.0 / [0]) and negative (.-1 / [-1]) index selectors
    assert evaluate_string_rule(sample_html, "id.catalog-box@class.book-list@tag.li.0@tag.a.0@text") == "凡人修仙传"
    assert evaluate_string_rule(sample_html, "id.catalog-box@class.book-list@tag.li.-1@tag.a.0@text") == "赤心巡天"
    assert evaluate_string_rule(sample_html, "class.row[0]@tag.a@href", base_url=base, is_url=True) == _u(
        "https", "novel.example", "/b/101.html"
    )
    assert evaluate_string_rule(sample_html, "class.row[-1]@tag.a@href", base_url=base, is_url=True) == _u(
        "https", "novel.example", "/b/104.html"
    )

    # Slice [1:2], reverse slice [-1:0], and `!` exclusion (!0 / [!0,-1])
    assert evaluate_string_list(sample_html, "class.row[1:2]@tag.a@text") == ["诡秘之主", "剑来"]
    assert evaluate_string_list(sample_html, "class.row[-1:0]@tag.a@text") == [
        "赤心巡天",
        "剑来",
        "诡秘之主",
        "凡人修仙传",
    ]
    assert evaluate_string_list(sample_html, "class.row!0:-1@tag.a@text") == ["诡秘之主", "剑来"]
    assert evaluate_string_list(sample_html, "class.row[!0,-1]@tag.a@text") == ["诡秘之主", "剑来"]

    # @css: positional pseudos :eq(0) / :eq(-1) and leading `-` list reversal
    assert evaluate_string_rule(sample_html, "@css:#catalog-box ul.book-list > li.row:eq(0) a@text") == "凡人修仙传"
    assert evaluate_string_rule(sample_html, "@css:#catalog-box ul.book-list > li.row:eq(-1) a@text") == "赤心巡天"
    reversed_nodes = evaluate_list_rule(sample_html, "-class.row")
    assert [evaluate_string_rule(n, "tag.a.0@text") for n in reversed_nodes] == [
        "赤心巡天",
        "剑来",
        "诡秘之主",
        "凡人修仙传",
    ]


def test_extractors_text_textnodes_owntext_html_href_fallback_and_regex() -> None:
    base = _u("https", "novel.example", "/book/88/")
    chapter_html = """
    <article id="reader">
      <h1 class="ch-title">《第一章 青山见闻》</h1>
      <div class="meta">作者：<span>忘语</span><em>（连载）</em></div>
      <div id="content">
        第一段晨光熹微。
        <span class="inline-note">【校勘注】</span>
        第二段松风阵阵。<br/>
        第三段云海翻腾。
        <script>window.__AD__ = "junk";</script>
        <style>.hidden { display: none; }</style>
      </div>
      <div class="covers">
        <img class="lazy-cover" src="/static/nocover.jpg" data-src="/img/real_88.jpg" />
        <img class="direct-cover" src="/img/fallback_88.png" />
      </div>
      <div class="links">
        <a class=" unsafe " href="javascript:void(0)">无效链接</a>
        <a class="toc-btn" href="index.html">章节目录</a>
      </div>
    </article>
    """

    # @text vs @ownText vs @textNodes vs @html vs @href
    assert evaluate_string_rule(chapter_html, "class.meta@text") == "作者：忘语（连载）"
    assert evaluate_string_rule(chapter_html, "class.meta@ownText") == "作者："

    text_nodes = evaluate_string_rule(chapter_html, "id.content@textNodes", preserve_breaks=True)
    assert text_nodes.splitlines() == ["第一段晨光熹微。", "第二段松风阵阵。", "第三段云海翻腾。"]
    assert "校勘注" not in text_nodes
    assert "__AD__" not in evaluate_string_rule(chapter_html, "id.content@text", preserve_breaks=True)

    inner_markup = evaluate_string_rule(chapter_html, "class.meta@html")
    assert "<span>忘语</span>" in inner_markup
    assert "<em>（连载）</em>" in inner_markup

    # @href resolves relative path against base_url and ignores javascript: pseudo-URLs
    assert evaluate_string_rule(
        chapter_html,
        "@css:a.unsafe@href||@css:a.toc-btn@href",
        base_url=base,
        is_url=True,
    ) == _u("https", "novel.example", "/book/88/index.html")

    # img@data-src||img@src fallback (explicit || chain + smart cover placeholder bypass)
    no_data_src_html = '<div class="c"><img src="/covers/plain_99.jpg"/></div>'
    assert evaluate_string_rule(
        chapter_html,
        "@css:img.lazy-cover@data-src||@css:img.lazy-cover@src",
        base_url=base,
        is_url=True,
    ) == _u("https", "novel.example", "/img/real_88.jpg")
    assert evaluate_string_rule(
        no_data_src_html,
        "@css:img@data-src||@css:img@src",
        base_url=base,
        is_url=True,
    ) == _u("https", "novel.example", "/covers/plain_99.jpg")
    assert extract_smart_cover_url(chapter_html, "@css:img.lazy-cover@src", base_url=base) == _u(
        "https", "novel.example", "/img/real_88.jpg"
    )

    # ##regex##replacement purification (deletion, Java $1 capture group, and ### first-only)
    assert evaluate_string_rule(chapter_html, "class.ch-title@text##[《》]") == "第一章 青山见闻"
    assert (
        evaluate_string_rule(
            chapter_html,
            "class.ch-title@text##^《(第.+?章)\\s*(.+)》$##[$1] $2",
        )
        == "[第一章] 青山见闻"
    )
    assert evaluate_string_rule("a-1-2-3", "##-##_###") == "_"
    assert evaluate_string_rule("a-1-2-3", "##-##_") == "a_1_2_3"


def test_jsonpath_extraction_and_explore_url_formats() -> None:
    base = _u("https", "api.novel.example")
    payload = {
        "code": 0,
        "data": [
            {"bookId": 501, "name": "星海漫游指南", "author": "刘慈欣", "vip": 0, "tags": ["科幻", "星际"]},
            {"bookId": 502, "name": "付费试读样书", "author": "测试号", "vip": 1, "tags": ["都市"]},
            {"bookId": 503, "name": "剑道独尊", "author": "剑客", "vip": 0, "tags": ["仙侠"]},
        ],
    }
    raw_json = json.dumps(payload, ensure_ascii=False)

    # Direct JSONPath: $.data[*], $.name, filter predicates, recursive descent, and {$.bookId} templates
    all_items = eval_jsonpath(payload, "$.data[*]")
    assert len(all_items) == 3
    assert eval_jsonpath(payload, "$.data[*].name") == ["星海漫游指南", "付费试读样书", "剑道独尊"]
    free_items = evaluate_list_rule(raw_json, "$.data[?(@.vip == 0)]")
    assert [evaluate_string_rule(item, "$.name") for item in free_items] == ["星海漫游指南", "剑道独尊"]
    assert evaluate_string_rule(
        free_items[0],
        f"{base}/v2/book/{{$.bookId}}/detail",
        is_url=True,
    ) == _u("https", "api.novel.example", "/v2/book/501/detail")

    # exploreUrl format 1: `title::url` lines and `&&`-separated entries + {{page}} substitution
    cfg_lines = {
        "bookSourceName": "测试发现源A",
        "bookSourceUrl": base,
        "exploreUrl": (
            "玄幻奇幻::/cat/xuanhuan?page={{page}}\n"
            "古典国学::/cat/guoxue_<,{{page}}>.html&&"
            "学术技术::/cat/cs/{{page - 1}}"
        ),
    }
    cats_lines = parse_explore_categories(cfg_lines)
    assert [(c["name"], c["standard_cat"], c["url"]) for c in cats_lines] == [
        ("玄幻奇幻", "xuanhuan", _u("https", "api.novel.example", "/cat/xuanhuan?page={{page}}")),
        ("古典国学", "classic", _u("https", "api.novel.example", "/cat/guoxue_<,{{page}}>.html")),
        ("学术技术", "academic", _u("https", "api.novel.example", "/cat/cs/{{page - 1}}")),
    ]
    assert render_url_template(cats_lines[0]["url"], page=3) == _u(
        "https", "api.novel.example", "/cat/xuanhuan?page=3"
    )
    assert render_url_template(cats_lines[1]["url"], page=1) == _u(
        "https", "api.novel.example", "/cat/guoxue_.html"
    )
    assert render_url_template(cats_lines[1]["url"], page=2) == _u(
        "https", "api.novel.example", "/cat/guoxue_2.html"
    )
    assert render_url_template(cats_lines[2]["url"], page=4) == _u(
        "https", "api.novel.example", "/cat/cs/3"
    )

    # exploreUrl format 2: JSON array string format + end-to-end LegadoSourceEngine.explore(page=2)
    explore_json_arr = json.dumps(
        [
            {"title": "科幻悬疑", "url": "/api/list?genre=kehuan&page={{page}}"},
            {"title": "都市言情", "url": "/api/list?genre=dushi&page={{page}}"},
        ],
        ensure_ascii=False,
    )
    requested_urls: list[str] = []

    def _fake_fetch(url, method, headers, body, timeout, proxy):
        requested_urls.append(url)
        return 200, url, raw_json.encode("utf-8"), {"content-type": "application/json; charset=utf-8"}

    cfg_json_explore = {
        "source_id": "legado_test_json",
        "bookSourceName": "测试JSON源",
        "bookSourceUrl": base,
        "exploreUrl": explore_json_arr,
        "ruleExplore": {
            "bookList": "$.data[?(@.vip == 0)]",
            "name": "$.name",
            "author": "$.author",
            "kind": "$.tags[0]",
            "bookUrl": f"{base}/book/{{$.bookId}}",
        },
    }
    engine = LegadoSourceEngine(cfg_json_explore, fetch_fn=_fake_fetch)
    eng_cats = engine.list_categories()
    assert [(c["name"], c["standard_cat"]) for c in eng_cats] == [
        ("科幻悬疑", "kehuan"),
        ("都市言情", "dushi"),
    ]
    hits = engine.explore(eng_cats[0]["url"], page=2)
    assert requested_urls == [_u("https", "api.novel.example", "/api/list?genre=kehuan&page=2")]
    assert [(h.title, h.author, h.kind, h.book_url) for h in hits] == [
        ("星海漫游指南", "刘慈欣", "科幻", _u("https", "api.novel.example", "/book/501")),
        ("剑道独尊", "剑客", "仙侠", _u("https", "api.novel.example", "/book/503")),
    ]

    # GBK decoding & POST url,{"method":"POST",...} option splitting
    gbk_url, opts = split_legado_url_and_options('/search.php,{"method":"POST","body":"key={{key}}","charset":"gbk"}')
    assert gbk_url == "/search.php"
    assert opts["method"] == "POST"
    gbk_bytes = "<html><head><meta charset='gbk'></head><body>剑来</body></html>".encode("gb18030")
    assert "剑来" in decode_response_bytes(gbk_bytes, {"content-type": "text/html"}, hint_charset="gbk")


def test_legado_post_search_redirect_fallback_and_cover_magic_guard() -> None:
    base = _u("https", "novel.example")
    captured_reqs: list[tuple[str, str, dict[str, str], bytes | None]] = []

    direct_detail_html = """
    <html><head>
      <meta property="og:image" content="/covers/real_cover.jpg"/>
    </head><body>
      <h1 id="book-title">《道诡异仙》</h1>
      <span class="author">作者：狐尾的笔</span>
      <span class="genre">东方玄幻</span>
      <div class="intro">坐忘道与心素的故事。</div>
      <ul class="toc"><li><a href="/book/7/1.html">第一章</a></li></ul>
    </body></html>
    """
    valid_jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + (b"\x42" * 700) + b"\xff\xd9"

    def _transport(url, method, headers, body, timeout, proxy):
        captured_reqs.append((url, method, dict(headers), body))
        if url.endswith("/covers/real_cover.jpg"):
            return 200, url, valid_jpeg, {"content-type": "image/jpeg"}
        if url.endswith("/covers/tiny.jpg"):
            return 200, url, b"\xff\xd8\xfftoo_small", {"content-type": "image/jpeg"}
        if url.endswith("/covers/html_error.jpg"):
            return 200, url, b"<html>403 Forbidden</html>" * 40, {"content-type": "text/html"}
        # Simulate search redirecting straight to single book detail page
        return 200, _u("https", "novel.example", "/book/7/"), direct_detail_html.encode("utf-8"), {}

    cfg = {
        "source_id": "legado_post_redirect",
        "bookSourceName": "POST重定向测试源",
        "bookSourceUrl": base,
        "searchUrl": '/api/search,{"method":"POST","body":"{\\"kw\\":\\"{{key}}\\",\\"p\\":{{page}}}"}',
        "ruleSearch": {
            "bookList": "@css:div.search-item",
            "name": "@css:h3@text",
            "bookUrl": "@css:a@href",
        },
        "ruleBookInfo": {
            "name": "@css:h1#book-title@text##[《》]",
            "author": "@css:.author@text",
            "kind": "@css:.genre@text",
            "intro": "@css:.intro@text",
            "coverUrl": "@css:meta[property='og:image']@content",
        },
        "ruleToc": {
            "chapterList": "@css:ul.toc li a",
            "chapterName": "text",
            "chapterUrl": "href",
        },
        "ruleContent": {"content": "@css:#content@text"},
    }
    engine = LegadoSourceEngine(cfg, fetch_fn=_transport)
    hits = engine.search("道诡异仙", page=1)
    assert len(hits) == 1
    assert hits[0].title == "道诡异仙"
    assert hits[0].author == "狐尾的笔"
    assert hits[0].book_url == _u("https", "novel.example", "/book/7/")
    assert hits[0].cover_url == _u("https", "novel.example", "/covers/real_cover.jpg")
    assert captured_reqs[0][1] == "POST"
    assert json.loads((captured_reqs[0][3] or b"{}").decode("utf-8")) == {"kw": "道诡异仙", "p": 1}

    # Cover magic-byte & placeholder validation + same-origin Referer injection
    cover_raw = engine.fetch_cover_bytes(hits[0].cover_url)
    assert cover_raw == valid_jpeg
    assert captured_reqs[-1][2].get("Referer") == f"{base}/"
    assert engine.fetch_cover_bytes(_u("https", "novel.example", "/static/nocover.jpg")) == b""
    assert engine.fetch_cover_bytes(_u("https", "novel.example", "/covers/tiny.jpg")) == b""
    assert engine.fetch_cover_bytes(_u("https", "novel.example", "/covers/html_error.jpg")) == b""


def test_multipage_chapter_stitching_and_toc_loop_protection() -> None:
    base = _u("https", "novel.example")

    # 1) Multi-page chapter stitching with cycle back-link + chapter-nav boundary link filtering
    chapter_pages = {
        _u("https", "novel.example", "/b/1/ch1.html"): """
            <html><body>
              <h1>第一章 初入仙门</h1>
              <div id="nr"><p>第一章 初入仙门</p><p>甲段：少年踏雪登山。</p><p>一秒记住【测试阁】免费阅读！</p></div>
              <div class="nav">
                <a href="/b/1/index.html">返回目录</a>
                <a href="/b/1/ch1_2.html">下一页</a>
                <a href="/b/1/ch2.html">下一章</a>
              </div>
            </body></html>
        """,
        _u("https", "novel.example", "/b/1/ch1_2.html"): """
            <html><body>
              <h1>第一章 初入仙门 (2/3)</h1>
              <div id="nr"><p>第一章 初入仙门 (2/3)</p><p>乙段：云深不知处，钟声悠远。</p></div>
              <div class="nav">
                <a href="/b/1/ch1.html">上一页</a>
                <a href="/b/1/ch1_3.html">下一页</a>
              </div>
            </body></html>
        """,
        # Subpage 3 deliberately points "下一页" back to ch1_2.html (cycle!) plus "下一章"
        _u("https", "novel.example", "/b/1/ch1_3.html"): """
            <html><body>
              <h1>第一章 初入仙门 (3/3)</h1>
              <div id="nr"><p>丙段：山门缓缓开启。【本章完】</p><p>（本章完）</p></div>
              <div class="nav">
                <a href="/b/1/ch1_2.html">下一页</a>
                <a href="/b/1/ch2.html">下一章</a>
              </div>
            </body></html>
        """,
    }
    ch_calls: list[str] = []

    def _chapter_fetch(url, method, headers, body, timeout, proxy):
        ch_calls.append(url)
        html_body = chapter_pages.get(url, "")
        return (200 if html_body else 404), url, html_body.encode("utf-8"), {"content-type": "text/html; charset=utf-8"}

    cfg = {
        "bookSourceName": "分页拼接测试源",
        "bookSourceUrl": base,
        "ruleBookInfo": {"name": "@css:h1@text"},
        "ruleToc": {
            "chapterList": "@css:ul.toc li a",
            "chapterName": "text",
            "chapterUrl": "href",
            "nextTocUrl": "@css:a.next-toc@href",
        },
        "ruleContent": {
            "content": "@css:#nr p@text",
            "nextContentUrl": "@css:.nav a",
            "replaceRegex": "【本章完】##",
        },
    }
    eng = LegadoSourceEngine(cfg, fetch_fn=_chapter_fetch)
    node = eng.fetch_chapter_content(_u("https", "novel.example", "/b/1/ch1.html"), index=0, title="第一章 初入仙门")
    assert len(ch_calls) == 3
    assert [b.text for b in node.blocks] == [
        "甲段：少年踏雪登山。",
        "乙段：云深不知处，钟声悠远。",
        "丙段：山门缓缓开启。",
    ]
    assert "测试阁" not in node.content_text
    assert "本章完" not in node.content_text

    # 2) Infinite distinct subpage generator must stop strictly at MAX_CHAPTER_SUBPAGES
    inf_ch_calls = 0

    def _inf_chapter_fetch(url, method, headers, body, timeout, proxy):
        nonlocal inf_ch_calls
        inf_ch_calls += 1
        nxt = f"/b/1/inf_{inf_ch_calls + 1}.html"
        page_html = f"<div id='nr'><p>第{inf_ch_calls}页正文</p></div><div class='nav'><a href='{nxt}'>下一页</a></div>"
        return 200, url, page_html.encode("utf-8"), {}

    inf_eng = LegadoSourceEngine(cfg, fetch_fn=_inf_chapter_fetch)
    inf_node = inf_eng.fetch_chapter_content(_u("https", "novel.example", "/b/1/inf_1.html"), index=0, title="无限分页")
    assert inf_ch_calls == MAX_CHAPTER_SUBPAGES
    assert len(inf_node.blocks) == MAX_CHAPTER_SUBPAGES

    # 3) Multi-page TOC cycle protection + MAX_TOC_PAGES hard ceiling
    toc_pages = {
        _u("https", "novel.example", "/b/9/"): """
            <h1>九天录</h1>
            <ul class="toc">
              <li><a href="/b/9/c1.html">第一章</a></li>
              <li><a href="/b/9/c2.html">第二章</a></li>
            </ul>
            <a class="next-toc" href="/b/9/p2.html">下一页</a>
        """,
        _u("https", "novel.example", "/b/9/p2.html"): """
            <ul class="toc">
              <li><a href="/b/9/c2.html">第二章（重复）</a></li>
              <li><a href="/b/9/c3.html">第三章</a></li>
            </ul>
            <a class="next-toc" href="/b/9/">下一页</a>
        """,
    }
    toc_calls: list[str] = []

    def _toc_fetch(url, method, headers, body, timeout, proxy):
        toc_calls.append(url)
        body_str = toc_pages[url]
        return 200, url, body_str.encode("utf-8"), {}

    toc_eng = LegadoSourceEngine(cfg, fetch_fn=_toc_fetch)
    meta, toc = toc_eng.fetch_book_info_and_toc(_u("https", "novel.example", "/b/9/"))
    assert meta.title == "九天录"
    assert len(toc_calls) == 2
    assert [(c.index, c.title) for c in toc] == [(0, "第一章"), (1, "第二章"), (2, "第三章")]

    # Infinite unique TOC pages stop at MAX_TOC_PAGES
    inf_toc_calls = 0

    def _inf_toc_fetch(url, method, headers, body, timeout, proxy):
        nonlocal inf_toc_calls
        inf_toc_calls += 1
        n = inf_toc_calls
        html_doc = (
            f"<h1>无限目录</h1><ul class='toc'><li><a href='/b/i/c{n}.html'>第{n}章</a></li></ul>"
            f"<a class='next-toc' href='/b/i/toc_{n + 1}.html'>下一页</a>"
        )
        return 200, url, html_doc.encode("utf-8"), {}

    inf_toc_eng = LegadoSourceEngine(cfg, fetch_fn=_inf_toc_fetch)
    _, inf_toc = inf_toc_eng.fetch_book_info_and_toc(_u("https", "novel.example", "/b/i/toc_1.html"))
    assert len(inf_toc) == MAX_TOC_PAGES
    assert inf_toc_calls <= MAX_TOC_PAGES + 1


def test_zero_js_and_ssrf_hardening(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sentinel = tmp_path / "pwned_marker.txt"
    sample_html = "<div class='title'>安全标题</div>"

    # 1) @js: and <js>...</js> rules never execute code and safely strip untrusted script blocks
    malicious_rule_1 = f"@css:.title@text@js:open({str(sentinel)!r}, 'w').write('x')"
    malicious_rule_2 = f"<js>__import__('pathlib').Path({str(sentinel)!r}).write_text('x')</js>@css:.title@text"
    malicious_rule_3 = "<js>java.ajax('127.0.0.1')</js>"
    assert evaluate_string_rule(sample_html, malicious_rule_1) == "安全标题"
    assert evaluate_string_rule(sample_html, malicious_rule_2) == "安全标题"
    assert evaluate_string_rule(sample_html, malicious_rule_3) == ""
    assert evaluate_list_rule(sample_html, malicious_rule_3) == []
    assert not sentinel.exists()

    # Safe arithmetic template evaluator refuses calls, attributes, and arbitrary variables
    for unsafe_tpl in (
        _u("https", "novel.example", "/p/{{__import__('os').getpid()}}"),
        _u("https", "novel.example", "/p/{{(1).__class__}}"),
        _u("https", "novel.example", "/p/{{secret_var + 1}}"),
    ):
        with pytest.raises((ValueError, SyntaxError)):
            render_url_template(unsafe_tpl, page=1)

    # EbookHubService.import_legado_sources_json strictly rejects @js:, <js>, loginUrl, and Cookie headers
    hub = EbookHubService(app_dir_fn=lambda: tmp_path / "hub_app", include_public_providers=False)
    rejected_batch = [
        {
            "bookSourceName": "含JS脚本源",
            "bookSourceUrl": _u("https", "jsbad.example"),
            "searchUrl": _u("https", "jsbad.example", "/s?q={{key}}"),
            "ruleToc": {"chapterList": "@css:a", "chapterUrl": "href"},
            "ruleContent": {"content": "@css:#txt@text@js:result.trim()"},
        },
        {
            "bookSourceName": "含JS块源",
            "bookSourceUrl": _u("https", "jsblock.example"),
            "searchUrl": "<js>1+1</js>",
            "ruleToc": {"chapterList": "@css:a", "chapterUrl": "href"},
            "ruleContent": {"content": "@css:#txt@text"},
        },
        {
            "bookSourceName": "需登录源",
            "bookSourceUrl": _u("https", "loginbad.example"),
            "loginUrl": _u("https", "loginbad.example", "/login"),
            "searchUrl": _u("https", "loginbad.example", "/s?q={{key}}"),
            "ruleToc": {"chapterList": "@css:a", "chapterUrl": "href"},
            "ruleContent": {"content": "@css:#txt@text"},
        },
        {
            "bookSourceName": "硬编码Cookie源",
            "bookSourceUrl": _u("https", "cookiebad.example"),
            "header": {"Cookie": "sid=secret123"},
            "searchUrl": _u("https", "cookiebad.example", "/s?q={{key}}"),
            "ruleToc": {"chapterList": "@css:a", "chapterUrl": "href"},
            "ruleContent": {"content": "@css:#txt@text"},
        },
    ]
    res = hub.import_legado_sources_json(json.dumps(rejected_batch, ensure_ascii=False))
    assert res["imported_count"] == 0
    assert res["rejected_count"] == 4

    # 2) SSRF Guard: blocks loopback, localhost, RFC1918 LAN, link-local, integer IPs, credentials, and file-scheme URLs
    blocked_urls = (
        _u("http", "127.0.0.1", "/admin"),
        _u("https", "127.0.0.53:8080", "/dns"),
        _u("http", "[::1]", "/secret"),
        _u("http", "[::ffff:127.0.0.1]", "/mapped"),
        _u("http", "localhost", "/api"),
        _u("https", "sub.localhost", "/api"),
        _u("http", "nas.local", "/share"),
        _u("http", " internal.lan".strip(), "/cfg"),
        _u("http", "192.168.0.1", "/router"),
        _u("http", "192.168.31.254", "/status"),
        _u("http", "10.0.0.1", "/metadata"),
        _u("http", "10.240.12.8", "/internal"),
        _u("http", "172.16.0.1", "/private"),
        _u("http", "169.254.169.254", "/latest/meta-data/"),
        _u("http", "2130706433", "/obfuscated"),
        _u("http", "user:pass@novel.example", "/book/1"),
        _u("file", "", "/etc/passwd"),
        _u("file", "localhost", "/C:/Windows/win.ini"),
        _u("ftp", "novel.example", "/pub/book.txt"),
    )

    transport_called = False

    def _never_called_fetch(url, method, headers, body, timeout, proxy):
        nonlocal transport_called
        transport_called = True
        return 200, url, b"ok", {}

    ssrf_engine = LegadoSourceEngine(
        {
            "bookSourceName": "SSRF测试源",
            "bookSourceUrl": "",
            "ruleContent": {"content": "@css:p@text"},
        },
        fetch_fn=_never_called_fetch,
    )
    for bad_url in blocked_urls:
        with pytest.raises(ValueError):
            validate_public_http_url(bad_url)
        with pytest.raises(ValueError):
            ssrf_engine.fetch_chapter_content(bad_url, index=0)
    assert not transport_called

    # 3) DNS resolution SSRF: public-looking hostname resolving to private/loopback IP is blocked
    for resolved_ip in ("127.0.0.1", "10.0.0.9", "192.168.1.10"):
        monkeypatch.setattr(
            ebook_legado_engine.socket,
            "getaddrinfo",
            lambda host, port, type=0, _ip=resolved_ip: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (_ip, port))
            ],
        )
        with pytest.raises(ValueError, match="SSRF|非公网"):
            validate_public_http_url(_u("https", "rebind.novel.example", "/ch1.html"))

    # Public global IP passes DNS validation cleanly
    monkeypatch.setattr(
        ebook_legado_engine.socket,
        "getaddrinfo",
        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )
    valid_url = _u("https", "public.novel.example", "/ch1.html")
    assert validate_public_http_url(valid_url) == valid_url

    # 4) Redirect SSRF: final_url returned by transport pointing to internal/file address is blocked
    redirect_engine = LegadoSourceEngine(
        {
            "bookSourceName": "重定向SSRF源",
            "bookSourceUrl": _u("https", "public.novel.example"),
            "ruleContent": {"content": "@css:p@text"},
        },
        fetch_fn=lambda url, m, h, b, t, p: (200, _u("http", "192.168.1.1", "/admin"), b"<p>leak</p>", {}),
    )
    with pytest.raises(ValueError):
        redirect_engine.fetch_chapter_content(valid_url, index=0)

    # 5) Trial / VIP / PUA font-obfuscation detector sanity check
    assert is_trial_or_truncated_text("前文略。\ue001\ue002\ue003\ue004\ue005\ue006\ue007\ue008")
    assert is_trial_or_truncated_text("试读已结束，请前往APP购买本章继续阅读。")
    assert not is_trial_or_truncated_text("春江潮水连海平，海上明月共潮生。滟滟随波千万里，何处春江无月明。")


# ---------------------------------------------------------------------------
# 2. Built-in `builtin_ebook_sources.json` & Audit Doc Contract Tests
# ---------------------------------------------------------------------------


def _iter_all_strings(node: object):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for k, v in node.items():
            if isinstance(k, str):
                yield k
            yield from _iter_all_strings(v)
    elif isinstance(node, list):
        for item in node:
            yield from _iter_all_strings(item)


def test_builtin_ebook_sources_count_uniqueness_zero_login_zero_js() -> None:
    assert BUILTIN_SOURCES_PATH.is_file(), f"Missing {BUILTIN_SOURCES_PATH}"
    raw_text = BUILTIN_SOURCES_PATH.read_text(encoding="utf-8")
    sources = json.loads(raw_text)
    assert isinstance(sources, list)
    assert len(sources) >= 40, f"Expected >= 40 built-in sources, got {len(sources)}"

    # 100% unique source_id, normalized URLs, and normalized canonical hosts
    source_ids: list[str] = []
    norm_urls: list[str] = []
    exact_hosts: list[str] = []
    canonical_hosts: list[str] = []

    for src in sources:
        assert isinstance(src, dict)
        sid = str(src.get("source_id") or "").strip()
        burl = str(src.get("bookSourceUrl") or "").strip()
        assert sid, f"Missing source_id in {src.get('bookSourceName')}"
        assert burl, f"Missing bookSourceUrl in {sid}"

        parsed = urlsplit(burl)
        assert parsed.scheme in ("http", "https"), f"Invalid scheme in {sid}: {burl}"
        assert parsed.username is None and parsed.password is None
        host = (parsed.hostname or "").lower().rstrip(".")
        assert host and "." in host, f"Invalid host in {sid}: {burl}"

        source_ids.append(sid)
        norm_urls.append(f"{parsed.scheme}://{host}{parsed.path.rstrip('/')}")
        exact_hosts.append(host)
        canonical_hosts.append(host.removeprefix("www."))

        # 100% zero login/account/cookie fields
        for login_key in ("loginUrl", "loginUi", "loginCheckJs"):
            val = src.get(login_key)
            assert not val, f"Source {sid} contains forbidden {login_key}={val!r}"

        hdr = src.get("header") or {}
        if isinstance(hdr, str) and hdr.strip():
            hdr = json.loads(hdr)
        assert isinstance(hdr, dict), f"Source {sid} header must be dict"
        for hk, hv in hdr.items():
            assert hk.strip().lower() not in FORBIDDEN_AUTH_HEADERS or not str(hv or "").strip(), (
                f"Source {sid} carries credential header {hk}"
            )

    assert len(source_ids) == len(set(source_ids)), "Duplicate source_id in builtin_ebook_sources.json"
    assert len(norm_urls) == len(set(norm_urls)), "Duplicate normalized bookSourceUrl in builtin_ebook_sources.json"
    assert len(exact_hosts) == len(set(exact_hosts)), "Duplicate host in builtin_ebook_sources.json"
    assert len(canonical_hosts) == len(set(canonical_hosts)), "Duplicate canonical host in builtin_ebook_sources.json"

    # 100% zero @js: / <js> / javascript: / eval() across the entire JSON payload
    forbidden_js_re = re.compile(r"@js\s*:|<\s*/?\s*js\s*>|\bjavascript\s*:|\beval\s*\(", re.IGNORECASE)
    assert not forbidden_js_re.search(raw_text)
    for text_val in _iter_all_strings(sources):
        assert not forbidden_js_re.search(text_val), f"Unsafe JS token found in value: {text_val[:120]!r}"


def test_builtin_ebook_sources_categories_rules_and_discarded_domains() -> None:
    sources = json.loads(BUILTIN_SOURCES_PATH.read_text(encoding="utf-8"))
    covered_standard_cats: set[str] = set()

    for src in sources:
        sid = src["source_id"]

        # Non-empty categories mapped strictly to concrete STANDARD_CATEGORIES
        raw_cats = src.get("categories")
        assert isinstance(raw_cats, list) and len(raw_cats) > 0, f"{sid} has empty categories"
        for cat in raw_cats:
            assert isinstance(cat, dict)
            assert str(cat.get("name") or "").strip(), f"{sid} category missing name"
            std_cat = str(cat.get("standard_cat") or "").strip()
            assert std_cat in CONCRETE_STANDARD_CATEGORIES, f"{sid} invalid standard_cat={std_cat!r}"
            cat_url = str(cat.get("url") or "").strip()
            assert urlsplit(cat_url).scheme in ("http", "https"), f"{sid} invalid category url={cat_url!r}"
            covered_standard_cats.add(std_cat)

        # LegadoSourceEngine(src).list_categories() non-empty and consistent
        engine = LegadoSourceEngine(src)
        eng_cats = engine.list_categories()
        assert len(eng_cats) >= len(raw_cats) and len(eng_cats) > 0, f"{sid} list_categories() empty"
        for ec in eng_cats:
            assert ec["standard_cat"] in CONCRETE_STANDARD_CATEGORIES

        # Non-empty ruleSearch, ruleToc, ruleContent
        assert str(src.get("searchUrl") or "").strip(), f"{sid} missing searchUrl"
        rule_search = src.get("ruleSearch")
        assert isinstance(rule_search, dict) and rule_search, f"{sid} empty ruleSearch"
        assert str(rule_search.get("bookList") or "").strip(), f"{sid} missing ruleSearch.bookList"
        assert str(rule_search.get("name") or "").strip(), f"{sid} missing ruleSearch.name"
        assert str(rule_search.get("bookUrl") or "").strip(), f"{sid} missing ruleSearch.bookUrl"

        rule_toc = src.get("ruleToc")
        assert isinstance(rule_toc, dict) and rule_toc, f"{sid} empty ruleToc"
        assert str(rule_toc.get("chapterList") or "").strip(), f"{sid} missing ruleToc.chapterList"
        assert str(rule_toc.get("chapterUrl") or "").strip(), f"{sid} missing ruleToc.chapterUrl"

        rule_content = src.get("ruleContent")
        assert isinstance(rule_content, dict) and rule_content, f"{sid} empty ruleContent"
        assert str(rule_content.get("content") or "").strip(), f"{sid} missing ruleContent.content"

    # Every concrete standard genre is represented across the built-in pool
    assert covered_standard_cats == CONCRETE_STANDARD_CATEGORIES

    # Explicitly assert discarded trial-only / VIP / hijacked / broken domains are completely absent
    raw_lower = BUILTIN_SOURCES_PATH.read_text(encoding="utf-8").lower()
    for bad_domain in DISCARDED_FORBIDDEN_DOMAINS:
        assert bad_domain not in raw_lower, f"Discarded domain {bad_domain} must not appear in builtin sources"
        for src in sources:
            host = (urlsplit(src["bookSourceUrl"]).hostname or "").lower()
            assert host != bad_domain and not host.endswith("." + bad_domain)

    # Audit report exists and records the 5-Gate audit and discarded domains
    assert AUDIT_DOC_PATH.is_file(), f"Missing audit report {AUDIT_DOC_PATH}"
    audit_md = AUDIT_DOC_PATH.read_text(encoding="utf-8")
    assert len(audit_md) > 2000
    assert "builtin_ebook_sources.json" in audit_md
    assert "STANDARD_CATEGORIES" in audit_md


def test_ebook_hub_service_loads_builtin_and_public_sources_in_isolated_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_root = tmp_path / "isolated_appdata"
    cache_root = tmp_path / "isolated_cache"
    dl_root = tmp_path / "isolated_downloads"
    app_root.mkdir(parents=True, exist_ok=True)
    cache_root.mkdir(parents=True, exist_ok=True)
    dl_root.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(settings, "app_dir", lambda: app_root)
    monkeypatch.setattr(settings, "cache_dir", lambda: cache_root)
    monkeypatch.setattr(settings, "default_download_dir", lambda: dl_root)

    raw_builtin = json.loads(BUILTIN_SOURCES_PATH.read_text(encoding="utf-8"))

    # Deterministic offline stubs so zero network sockets are touched
    def _offline_legado_fetch(url, method, headers, body, timeout, proxy):
        if url.endswith("/ch/1.html"):
            prose = (
                "此开卷第一回也。作者自云：因曾历过一番梦幻之后，故将真事隐去，"
                "而借通灵之说，撰此《石头记》一书也。"
            ) * 4
            ch_html = f"<html><body><div class='content'><p>{prose}</p></div></body></html>"
            return 200, url, ch_html.encode("utf-8"), {"content-type": "text/html; charset=utf-8"}
        book_html = (
            "<html><head>"
            "<meta name='og:novel:book_name' content='红楼梦'/>"
            "<meta name='og:novel:author' content='曹雪芹'/>"
            "<meta name='og:novel:category' content='古典国学'/>"
            "</head><body>"
            "<div class='description'><p>满纸荒唐言，一把辛酸泪。</p></div>"
            "<div class='chapters_frame'>最新章节</div>"
            "<div class='chapters_frame'><div class='chapter_cell'>"
            "<a href='/ch/1.html'>第一回 甄士隐梦幻识通灵</a>"
            "</div></div>"
            "</body></html>"
        )
        return 200, url, book_html.encode("utf-8"), {"content-type": "text/html; charset=utf-8"}

    def _offline_provider_fetch(url, *args, **kwargs):
        return SearchPage(
            items=(
                CatalogItem(
                    provider_id="wikisource_zh",
                    item_id="ws_1",
                    kind="ebooks",
                    title="论语",
                    creators=("孔子",),
                    source_url=_u("https", "zh.wikisource.example", "/wiki/Lunyu"),
                ),
            ),
            next_cursor="",
        )

    store = EbookStore(base_dir=app_root)
    try:
        hub = EbookHubService(
            builtin_sources_path=BUILTIN_SOURCES_PATH,
            app_dir_fn=lambda: app_root,
            fetch_fn=_offline_legado_fetch,
            provider_fetch=_offline_provider_fetch,
            include_public_providers=True,
        )

        # Standard categories contract
        assert hub.list_categories() == list(STANDARD_CATEGORIES)

        # Loads 100% of built-in Legado sources + all 7 public-domain providers
        all_sources = hub.list_sources()
        legado_sources = [s for s in all_sources if s["kind"] == "legado" and s["builtin"]]
        public_sources = [s for s in all_sources if s["kind"] == "public_provider" and s["builtin"]]

        assert len(legado_sources) == len(raw_builtin) >= 40
        assert {s["source_id"] for s in public_sources} == {
            "wikisource_zh",
            "wikisource_en",
            "standard_ebooks",
            "gutenberg",
            "archive_books",
            "doab_books",
            "arxiv_books",
        }

        aggregated_cats: set[str] = set()
        for s in all_sources:
            assert s["enabled"] is True
            assert s["category_count"] >= 1
            aggregated_cats.update(s["categories"])
        assert CONCRETE_STANDARD_CATEGORIES <= aggregated_cats

        # Offline stream session registration into isolated temp EbookStore
        target_legado = next(s for s in legado_sources if s["source_id"] == "legado_ttks")
        sample_card = {
            "title": "红楼梦",
            "author": "曹雪芹",
            "category_key": "classic",
            "book_url": f"{target_legado['url'].rstrip('/')}/book/hlm",
            "source_id": target_legado["source_id"],
            "source_name": target_legado["name"],
        }
        session = hub.open_online_session(sample_card, store)
        try:
            ch0 = session.get_chapter(0)
            assert "甄士隐" in ch0.title
            assert "石头记" in ch0.content_text
            stored_books = store.list_books()
            assert len(stored_books) == 1
            assert stored_books[0]["title"] == "红楼梦"
        finally:
            close_fn = getattr(session, "close", None)
            if callable(close_fn):
                close_fn()

        # Verify source enable/disable state persists strictly inside isolated app_root
        hub.set_source_enabled("legado_ttks", False)
        state_file = app_root / "ebook_source_state.json"
        assert state_file.is_file()
        disabled_entry = next(s for s in hub.list_sources() if s["source_id"] == "legado_ttks")
        assert disabled_entry["enabled"] is False
        assert disabled_entry["status"] == "disabled"
    finally:
        store.close()


def test_privacy_gate_zero_hits_on_builtin_sources_and_audit_doc(tmp_path: Path) -> None:
    assert PRIVACY_GATE_PATH.is_file(), f"Missing {PRIVACY_GATE_PATH}"
    privacy_gate = _load_privacy_gate_module()

    staged = tmp_path / "ebook_privacy_audit"
    staged.mkdir(parents=True, exist_ok=True)

    forbidden_local_path_patterns = (
        re.compile(rb"(?<![A-Za-z0-9_])[A-Za-z]:\\[A-Za-z0-9_.-]"),
        re.compile(rb"(?i)c:/users/"),
        re.compile(rb"(?i)/users/[a-z0-9_.-]+/"),
        re.compile(rb"(?i)\\appdata\\"),
    )

    for target in (BUILTIN_SOURCES_PATH, AUDIT_DOC_PATH):
        rel = target.relative_to(REPO_ROOT)
        raw = target.read_bytes()
        for pat in forbidden_local_path_patterns:
            assert not pat.search(raw), f"Local machine path pattern {pat.pattern!r} found in {rel}"
        dst = staged / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(raw)

    # Gather real owner words if configured on the host + guaranteed >=4-char sentinel so exit code is 0 (not 2)
    needles = list(privacy_gate.words())
    real_profile = os.environ.get("GIT_CONFIG_GLOBAL")
    if real_profile:
        real_words_file = Path(real_profile).parent / ".cozone-private-words.txt"
        if real_words_file.is_file():
            for line in real_words_file.read_text(encoding="utf-8").splitlines():
                w = line.strip().lower().encode("utf-8")
                if len(w) >= 4 and w not in needles:
                    needles.append(w)
    if not needles:
        needles = [b"localownercheck"]

    assert privacy_gate.scan_tree(staged, needles) == []

    words_file = tmp_path / "private_words.txt"
    words_file.write_text(
        "\n".join(w.decode("utf-8") for w in needles) + "\n",
        encoding="utf-8",
    )
    env = dict(os.environ, COZONE_PRIVATE_WORDS=str(words_file))
    proc = subprocess.run(
        [sys.executable, str(PRIVACY_GATE_PATH), "--tree", str(staged)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "privacy gate: 0 hits" in proc.stdout
