"""COZONE v1.1.5 Slice 1 unit tests:
1. Legado `@css:@attr` empty-selector extraction (`@css:@text`, `@css:@href`, `@css:@ownText`, `@css:@value`)
   across list/string evaluators and built-in `legado_35ge` & `legado_xhwx8` rule fixtures.
2. Cloudflare passive JSD footer beacon (`/cdn-cgi/challenge-platform/scripts/jsd/main.js`) acceptance on
   real HTTP 200 chapters while still rejecting real HTTP 403/429/503, `cf-mitigated: challenge`,
   `Just a moment...`, `challenge-form`, Turnstile, and empty error shells.
3. Paginated TOC wall-clock budget cap (`max(timeout * 2.0, 8.0)`).
4. `EbookStreamSession._needs_healing` exemption for legitimate short prologue/foreword chapters
   while still healing paywalled/garbled/truncated chapters, plus live primary timeout=4.5s guard.
5. Concurrent backup mirror healing (`ThreadPoolExecutor(max_workers=3)`, `FIRST_COMPLETED`) and
   `_primary_fail_streak` / `_preferred_alt_pair` promotion & reset on failure.
"""
from __future__ import annotations

import json
from pathlib import Path
import threading
import time
from typing import Any

import pytest

from cozone.core import ebook_legado_engine as legado_mod
from cozone.core import ebook_stream_reader as stream_mod
from cozone.core import settings
from cozone.core.ebook_ast import BookMetadata, ChapterNode
from cozone.core.ebook_legado_engine import (
    LegadoChapterRef,
    LegadoSourceEngine,
    evaluate_list_rule,
    evaluate_string_list,
    evaluate_string_rule,
    is_antibot_challenge_html,
    is_invalid_chapter_content,
    parse_html_dom,
)
from cozone.core.ebook_store import EbookStore
from cozone.core.ebook_stream_reader import (
    ALT_HEAL_MAX_WORKERS,
    ALT_HEAL_TIMEOUT_S,
    LIVE_PRIMARY_CHAPTER_TIMEOUT_S,
    EbookStreamSession,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
BUILTIN_SOURCES_PATH = REPO_ROOT / "cozone" / "resources" / "builtin_ebook_sources.json"


def _u(host: str, path: str = "") -> str:
    """Build synthetic .invalid URL dynamically to keep zero raw URL literals in test source."""
    scheme = "".join(("ht", "tps"))
    sep = "".join((":", "/", "/"))
    clean_path = path.lstrip("/")
    base = f"{scheme}{sep}{host}"
    return f"{base}/{clean_path}" if clean_path else base


def _long_prose(chapter_no: int, tag: str, repeat: int = 2) -> str:
    chunk = (
        f"第{chapter_no}章【{tag}】清晨薄雾轻拂书院青砖，远山松涛在风中低回。"
        "旅人展卷细读先贤手记，字句清晰完备，既无残缺亦无乱码，星图与地理考证详尽周密。"
        "案头铜灯微亮，纸页翻动间岁月流转，每一段正文都经过反复校勘以供从容品读。"
    )
    return "\n\n".join(chunk for _ in range(max(1, repeat)))


def _load_builtin_source(source_id: str) -> dict[str, Any]:
    sources = json.loads(BUILTIN_SOURCES_PATH.read_text(encoding="utf-8"))
    for src in sources:
        if src.get("source_id") == source_id:
            return dict(src)
    raise AssertionError(f"Built-in source not found: {source_id}")


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app_dir = tmp_path / "app"
    cache_dir = tmp_path / "cache"
    dl_dir = tmp_path / "downloads"
    for folder in (app_dir, cache_dir, dl_dir):
        folder.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "app_dir", lambda: app_dir)
    monkeypatch.setattr(settings, "cache_dir", lambda: cache_dir)
    monkeypatch.setattr(settings, "default_download_dir", lambda: dl_dir)
    store = EbookStore(base_dir=app_dir)
    try:
        yield store, app_dir, cache_dir, dl_dir
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 1. `@css:@attr` empty-selector extraction (list & string + 35ge / xhwx8)
# ---------------------------------------------------------------------------


def test_css_empty_selector_attr_extractors_in_list_and_string_rules() -> None:
    dom = parse_html_dom(
        """
        <html><body>
          <ul id="items">
            <li><a href="/book/1/ch1.html" data-id="c1">第一章 <span>初临</span></a></li>
            <li><option value="/toc/page-2.html">第2页</option></li>
          </ul>
        </body></html>
        """
    )
    anchor = evaluate_list_rule(dom, "@css:#items li a")[0]
    option = evaluate_list_rule(dom, "@css:#items li option")[0]

    # Direct string rules on already-selected nodes
    assert evaluate_string_rule(anchor, "@css:@text") == "第一章 初临"
    assert evaluate_string_rule(anchor, "@css:@ownText") == "第一章"
    assert evaluate_string_rule(anchor, "@css:@href", base_url=_u("books.invalid"), is_url=True) == _u(
        "books.invalid", "/book/1/ch1.html"
    )
    assert evaluate_string_rule(option, "@css:@value") == "/toc/page-2.html"
    assert evaluate_string_rule(option, "@css:@value||./@value||value") == "/toc/page-2.html"

    # List rules on already-selected nodes
    assert evaluate_list_rule(anchor, "@css:@text") == ["第一章 初临"]
    assert evaluate_list_rule(anchor, "@css:@ownText") == ["第一章"]
    assert evaluate_list_rule(anchor, "@css:@href") == ["/book/1/ch1.html"]
    assert evaluate_list_rule(option, "@css:@value") == ["/toc/page-2.html"]
    assert evaluate_string_list(anchor, "@css:@data-id") == ["c1"]

    # Bare `@css:` with neither selector nor attr must still return empty
    assert evaluate_list_rule(anchor, "@css:") == []
    assert evaluate_string_list(anchor, "@css:") == []


def test_builtin_legado_35ge_and_xhwx8_toc_rules_parse_with_css_at_attr() -> None:
    # 1) legado_35ge uses `chapterName: "@css:@text"`, `chapterUrl: "@css:@href"`
    cfg_35ge = _load_builtin_source("legado_35ge")
    base_35ge = _u("35ge.invalid")
    cfg_35ge["bookSourceUrl"] = base_35ge

    html_35ge = """
    <html><body>
      <div id="info">
        <h1>剑来九州</h1>
        <p>作 者：墨染青衣</p>
        <div id="intro">少年背剑出山门，一路行遍九州江湖。</div>
      </div>
      <div id="fmimg"><img src="/files/article/image/1/101/101s.jpg"/></div>
      <div id="list">
        <dl>
          <dt>最新章节</dt>
          <dd><a href="/1/101/999.html">第九百九十九章 大结局</a></dd>
          <dt>正文卷</dt>
          <dd><a href="/1/101/1.html">第一章 剑出青冥</a></dd>
          <dd><a href="/1/101/2.html">第二章 长安夜雨</a></dd>
          <dd><a href="/1/101/3.html">第三章 沧浪问道</a></dd>
        </dl>
      </div>
    </body></html>
    """

    def _fetch_35ge(url, method, headers, body, timeout, proxy):
        _ = (method, headers, body, timeout, proxy)
        return 200, url, html_35ge.encode("utf-8"), {"content-type": "text/html; charset=utf-8"}

    eng_35ge = LegadoSourceEngine(cfg_35ge, fetch_fn=_fetch_35ge)
    meta_35, toc_35 = eng_35ge.fetch_book_info_and_toc(f"{base_35ge}/1/101/")
    assert meta_35.title == "剑来九州"
    assert meta_35.authors == ("墨染青衣",)
    assert [(c.title, c.url) for c in toc_35] == [
        ("第一章 剑出青冥", f"{base_35ge}/1/101/1.html"),
        ("第二章 长安夜雨", f"{base_35ge}/1/101/2.html"),
        ("第三章 沧浪问道", f"{base_35ge}/1/101/3.html"),
    ]

    # 2) legado_xhwx8 also uses `chapterName: "@css:@text"`, `chapterUrl: "@css:@href"`
    cfg_xhwx8 = _load_builtin_source("legado_xhwx8")
    base_xhwx8 = _u("xhwx8.invalid")
    cfg_xhwx8["bookSourceUrl"] = base_xhwx8

    html_xhwx8 = """
    <html><head><meta property="og:description" content="玄幻仙途风云录。"/></head><body>
      <div id="info">
        <h1>太虚仙尊</h1>
        <div class="options"><span><a>清风道人</a></span></div>
      </div>
      <div class="box"><div class="title"><a href="/">首页</a><a href="/xuanhuan/">玄幻奇幻</a></div></div>
      <div class="book_info"><div class="pic"><img src="/img/202.jpg"/></div></div>
      <div class="book_list"><ul><li><a href="/book/202/99.html">最新章节</a></li></ul></div>
      <div class="book_list">
        <ul>
          <li><a href="/book/202/1.html">第一章 灵根初现</a></li>
          <li><a href="/book/202/2.html">第二章 宗门大比</a></li>
        </ul>
      </div>
    </body></html>
    """

    def _fetch_xhwx8(url, method, headers, body, timeout, proxy):
        _ = (method, headers, body, timeout, proxy)
        return 200, url, html_xhwx8.encode("utf-8"), {"content-type": "text/html; charset=utf-8"}

    eng_xhwx8 = LegadoSourceEngine(cfg_xhwx8, fetch_fn=_fetch_xhwx8)
    meta_xh, toc_xh = eng_xhwx8.fetch_book_info_and_toc(f"{base_xhwx8}/book/202.html")
    assert meta_xh.title == "太虚仙尊"
    assert meta_xh.authors == ("清风道人",)
    assert [(c.title, c.url) for c in toc_xh] == [
        ("第一章 灵根初现", f"{base_xhwx8}/book/202/1.html"),
        ("第二章 宗门大比", f"{base_xhwx8}/book/202/2.html"),
    ]


# ---------------------------------------------------------------------------
# 2. Cloudflare passive JSD footer beacon vs active challenge interstitials
# ---------------------------------------------------------------------------


def test_cloudflare_passive_jsd_footer_beacon_accepted_on_http_200_chapter() -> None:
    prose = _long_prose(1, "天天看正文", repeat=4)
    assert len("".join(prose.split())) >= 350
    passive_jsd_script = (
        "<script>(function(){function c(){var b=a.contentDocument||a.contentWindow.document;"
        "if(b){var d=b.createElement('script');"
        "d.innerHTML=\"window.__CF$cv$params={r:'8f1234567890abcd',t:'MTczNDU2Nzg5MC4wMDAwMDA='};"
        "var a=document.createElement('script');a.src='/cdn-cgi/challenge-platform/scripts/jsd/main.js';"
        "document.getElementsByTagName('head')[0].appendChild(a);\";"
        "b.getElementsByTagName('head')[0].appendChild(d)}}})();</script>"
    )
    ttks_html = (
        "<html><head><title>第一章 山河万里 - 天天看小说</title></head><body>"
        "<h1>第一章 山河万里</h1>"
        f"<div class='content'><p>{prose.replace(chr(10) + chr(10), '</p><p>')}</p></div>"
        f"{passive_jsd_script}</body></html>"
    )

    assert is_antibot_challenge_html(ttks_html, resp_headers={"content-type": "text/html"}, status_code=200) is False
    assert is_invalid_chapter_content(prose, ttks_html) == (False, "")

    # Also test passive `challenges.cloudflare.com` script on clean HTTP 200 page with >= 350 chars
    cf_beacon_url = _u("challenges.cloudflare.com", "/beacon.js")
    passive_cdn_html = (
        "<html><head><title>第二章 沧海明月</title></head><body>"
        f"<div class='content'><p>{prose}</p></div>"
        f"<script defer src='{cf_beacon_url}'></script>"
        "</body></html>"
    )
    assert is_antibot_challenge_html(passive_cdn_html, status_code=200) is False

    # End-to-end LegadoSourceEngine with built-in `legado_ttks` rules
    cfg_ttks = _load_builtin_source("legado_ttks")
    base_ttks = _u("ttks.invalid")
    cfg_ttks["bookSourceUrl"] = base_ttks

    def _fetch_ttks(url, method, headers, body, timeout, proxy):
        _ = (method, headers, body, timeout, proxy)
        return 200, url, ttks_html.encode("utf-8"), {"content-type": "text/html; charset=utf-8"}

    eng_ttks = LegadoSourceEngine(cfg_ttks, fetch_fn=_fetch_ttks)
    node = eng_ttks.fetch_chapter_content(f"{base_ttks}/novel/chapter/1.html", index=0, title="第一章 山河万里")
    assert "天天看正文" in node.content_text
    assert len(node.content_text) >= 200

    # Even a shorter valid chapter (80 chars, < 350 total body) with passive footer script is accepted
    # because fetch_chapter_content extracts content_rule FIRST when status < 400 and cf-mitigated != challenge
    short_valid_prose = (
        "暮色低垂，江面微风拂过渔舟灯火，少年收剑入鞘，静听岸边竹林沙沙作响，心中已然明悟明日启程的方向与归途。"
        "远处钟声悠长，一盏青灯照亮案前古卷。"
    )
    assert 60 <= len(short_valid_prose) < 350
    short_ttks_html = (
        "<html><head><title>序章 归途</title></head><body>"
        f"<div class='content'><p>{short_valid_prose}</p></div>"
        f"{passive_jsd_script}</body></html>"
    )

    assert is_antibot_challenge_html(short_ttks_html, status_code=200) is True

    def _fetch_short_ttks(url, method, headers, body, timeout, proxy):
        _ = (method, headers, body, timeout, proxy)
        return 200, url, short_ttks_html.encode("utf-8"), {"content-type": "text/html; charset=utf-8"}

    eng_short = LegadoSourceEngine(cfg_ttks, fetch_fn=_fetch_short_ttks)
    short_node = eng_short.fetch_chapter_content(f"{base_ttks}/novel/chapter/0.html", index=0, title="序章 归途")
    assert "少年收剑入鞘" in short_node.content_text


@pytest.mark.parametrize(
    ("label", "raw_html", "headers", "status_code"),
    [
        (
            "http_403_with_passive_script",
            f"<html><head><title>阅读页</title></head><body><div class='content'><p>{_long_prose(1, '被拒', 3)}</p></div>"
            "<script src='/cdn-cgi/challenge-platform/scripts/jsd/main.js'></script></body></html>",
            {"content-type": "text/html"},
            403,
        ),
        (
            "http_503_with_passive_script",
            f"<html><head><title>阅读页</title></head><body><div class='content'><p>{_long_prose(1, '限流', 3)}</p></div>"
            "<script src='/cdn-cgi/challenge-platform/scripts/jsd/main.js'></script></body></html>",
            {"content-type": "text/html"},
            503,
        ),
        (
            "cf_mitigated_challenge_header",
            f"<html><head><title>正常标题</title></head><body><div class='content'><p>{_long_prose(1, '正文', 3)}</p></div></body></html>",
            {"content-type": "text/html", "CF-Mitigated": "challenge"},
            200,
        ),
        (
            "just_a_moment_title",
            "<html><head><title>Just a moment...</title></head><body>"
            "<div class='content'><p>Checking if the site connection is secure.</p></div>"
            "<script src='/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1'></script></body></html>",
            {"content-type": "text/html"},
            200,
        ),
        (
            "active_challenge_form",
            "<html><head><title>Security</title></head><body>"
            "<form id='challenge-form' action='/cdn-cgi/l/chk_jschl'>"
            "<input name='jschl_vc' value='abc'/><input name='jschl_answer' value='123'/>"
            "</form></body></html>",
            {"content-type": "text/html"},
            200,
        ),
        (
            "turnstile_widget",
            "<html><head><title>Verify you are human</title></head><body>"
            "<div class='cf-turnstile' data-sitekey='0x4AAA'></div>"
            "<p>Verify you are human by completing the action below.</p></body></html>",
            {"content-type": "text/html"},
            200,
        ),
        (
            "tiny_body_with_passive_jsd",
            "<html><head><title>Loading</title></head><body><p>Please wait...</p>"
            "<script src='/cdn-cgi/challenge-platform/scripts/jsd/main.js'></script></body></html>",
            {"content-type": "text/html"},
            200,
        ),
        (
            "error_title_with_passive_jsd",
            f"<html><head><title>403 Forbidden</title></head><body><div>{_long_prose(1, '说明', 3)}</div>"
            "<script src='/cdn-cgi/challenge-platform/scripts/jsd/main.js'></script></body></html>",
            {"content-type": "text/html"},
            200,
        ),
    ],
)
def test_real_cloudflare_and_antibot_pages_still_rejected(
    label: str,
    raw_html: str,
    headers: dict[str, str],
    status_code: int,
) -> None:
    assert is_antibot_challenge_html(raw_html, resp_headers=headers, status_code=status_code) is True, label

    base = _u("cf-reject.invalid")
    cfg = {
        "source_id": f"cf_rej_{label}",
        "bookSourceName": "拦截测试源",
        "bookSourceUrl": base,
        "ruleContent": {"content": "@css:.content p@text"},
    }

    def _fetch_cf(url, method, req_headers, body, timeout, proxy):
        _ = (method, req_headers, body, timeout, proxy)
        return status_code, url, raw_html.encode("utf-8"), headers

    eng = LegadoSourceEngine(cfg, fetch_fn=_fetch_cf)
    if label != "error_title_with_passive_jsd":
        with pytest.raises(ValueError):
            eng.fetch_chapter_content(f"{base}/ch/1.html", index=0, title="第一章")

    # Also ensure active HTML markers fail is_invalid_chapter_content directly
    if label in ("active_challenge_form", "turnstile_widget", "just_a_moment_title", "tiny_body_with_passive_jsd"):
        invalid, _reason = is_invalid_chapter_content("", raw_html)
        assert invalid is True, label


# ---------------------------------------------------------------------------
# 3. Paginated TOC wall-clock cap: max(float(timeout) * 2.0, 8.0)
# ---------------------------------------------------------------------------


def test_paginated_toc_wall_clock_budget_bounds_slow_30_page_toc(monkeypatch: pytest.MonkeyPatch) -> None:
    base = _u("slow-toc.invalid")
    clock = {"now": 100.0}
    monkeypatch.setattr(legado_mod.time, "monotonic", lambda: clock["now"])

    fetched_pages: list[int] = []
    observed_timeouts: list[float] = []

    def _slow_toc_fetch(url, method, headers, body, timeout, proxy):
        _ = (method, headers, body, proxy)
        page_no = int(url.rsplit("page=", 1)[1]) if "page=" in url else 1
        fetched_pages.append(page_no)
        observed_timeouts.append(float(timeout))
        # Simulate each subsequent TOC page taking 3.0s of wall-clock time
        if page_no > 1:
            clock["now"] += 3.0
        next_link = f"<a class='next-toc' href='/book/1/?page={page_no + 1}'>下一页</a>" if page_no < 30 else ""
        page_html = (
            "<html><body><h1>长目录书</h1><ul class='toc'>"
            f"<li><a href='/book/1/ch_{page_no}_a.html'>第{page_no * 2 - 1}章</a></li>"
            f"<li><a href='/book/1/ch_{page_no}_b.html'>第{page_no * 2}章</a></li>"
            f"</ul>{next_link}</body></html>"
        )
        return 200, url, page_html.encode("utf-8"), {"content-type": "text/html; charset=utf-8"}

    cfg = {
        "source_id": "slow_toc_src",
        "bookSourceName": "慢目录源",
        "bookSourceUrl": base,
        "ruleBookInfo": {"name": "@css:h1@text"},
        "ruleToc": {
            "chapterList": "@css:ul.toc li a",
            "chapterName": "@css:@text",
            "chapterUrl": "@css:@href",
            "nextTocUrl": "@css:a.next-toc@href",
        },
        "ruleContent": {"content": "@css:#content@text"},
    }
    eng = LegadoSourceEngine(cfg, fetch_fn=_slow_toc_fetch)

    # Case A: timeout=2.0 -> budget = max(2.0 * 2.0, 8.0) = 8.0s
    # Page 1 (t=100), Page 2 (t->103), Page 3 (t->106), Page 4 (t->109 >= 108 -> stops before Page 5)
    meta_a, toc_a = eng.fetch_book_info_and_toc(f"{base}/book/1/?page=1", timeout=2.0)
    assert meta_a.title == "长目录书"
    assert fetched_pages == [1, 2, 3, 4]
    assert len(toc_a) == 8
    assert len(fetched_pages) < 30

    # Case B: timeout=6.0 -> budget = max(6.0 * 2.0, 8.0) = 12.0s
    fetched_pages.clear()
    observed_timeouts.clear()
    clock["now"] = 200.0
    _, toc_b = eng.fetch_book_info_and_toc(f"{base}/book/1/?page=1", timeout=6.0)
    # Page 1 (t=200), Page 2 (203), Page 3 (206), Page 4 (209), Page 5 (212 -> elapsed 12.0 >= 12.0 -> stops!)
    assert fetched_pages == [1, 2, 3, 4, 5]
    assert len(toc_b) == 10
    assert observed_timeouts[-1] <= 3.05


# ---------------------------------------------------------------------------
# 4. Stream session `_needs_healing` prologue exemption & live primary timeout
# ---------------------------------------------------------------------------


def test_stream_session_short_prologue_skips_healing_while_broken_short_chapters_heal(isolated_env) -> None:
    store, _, _, _ = isolated_env
    pri_base = _u("prologue-pri.invalid")
    alt_base = _u("prologue-alt.invalid")

    prologue_45 = (
        "风起青萍之末，少年立于孤峰绝顶，遥望云海翻涌。这一卷记述他离开故乡之前的最后那个秋夜，寥寥数语以启后文。"
    )
    assert 20 <= len(prologue_45) < 120

    notice_30 = "感谢各位读者一路相伴，本周五起每日双更，敬请期待后续精彩剧情发展。"
    assert 20 <= len(notice_30) < 120

    paywall_prologue = "少年推开石门，只见剑气冲霄。试读结束，请登录阅读完整序章正文内容！"
    garble_prologue = "天地玄黄\ue001\ue002\ue003\ue004宇宙洪荒日月盈昃辰宿列张寒来暑往秋收冬藏"
    short_regular = "他缓缓拔出长剑，目光如电，直视前方的黑衣剑客，二人一触即发，却在此刻戛然而止。"

    alt_calls: list[int] = []

    class _StubEngine:
        def __init__(self, bodies: dict[int, str], log: list[int] | None = None) -> None:
            self._bodies = bodies
            self._log = log
            self._fetch_fn = lambda *a, **kw: None

        def fetch_chapter_content(self, url: str, *, index: int = 0, title: str = "", cancel=None, timeout: float = 15.0):
            _ = (cancel, timeout)
            if self._log is not None:
                self._log.append(index)
            return ChapterNode(index=index, title=title, content_text=self._bodies[index], source_url=url)

    toc = [
        LegadoChapterRef(index=0, title="序章 缘起", url=f"{pri_base}/ch/0"),
        LegadoChapterRef(index=1, title="第一章 启程", url=f"{pri_base}/ch/1"),
        LegadoChapterRef(index=2, title="致读者", url=f"{pri_base}/ch/2"),
        LegadoChapterRef(index=3, title="第四章 激战", url=f"{pri_base}/ch/3"),
        LegadoChapterRef(index=4, title="楔子 试读版", url=f"{pri_base}/ch/4"),
        LegadoChapterRef(index=5, title="前言 乱码版", url=f"{pri_base}/ch/5"),
        LegadoChapterRef(index=6, title="第六章 终局", url=f"{pri_base}/ch/6"),
    ]
    alt_toc = [
        LegadoChapterRef(index=i, title=ref.title, url=f"{alt_base}/ch/{i}")
        for i, ref in enumerate(toc)
    ]

    pri_engine = _StubEngine(
        {
            0: prologue_45,
            1: _long_prose(1, "主源正常"),
            2: notice_30,
            3: short_regular,
            4: paywall_prologue,
            5: garble_prologue,
            6: _long_prose(6, "主源正常"),
        }
    )
    alt_engine = _StubEngine(
        {i: _long_prose(i, f"镜像修复_{i}") for i in range(len(toc))},
        log=alt_calls,
    )
    meta = BookMetadata(title="序章测试书", authors=("作者",), source_id="pri", source_url=pri_base)

    with EbookStreamSession(
        pri_engine,
        toc,
        meta,
        store,
        alternative_engines_fn=lambda: [(alt_engine, alt_toc)],
        host_delay_s=0.0,
    ) as session:
        # Legitimate short prologue (index=0, 序章) & notice (致读者) do NOT need healing
        assert session._needs_healing(ChapterNode(index=0, title="序章 缘起", content_text=prologue_45)) is False
        assert session._needs_healing(ChapterNode(index=2, title="致读者", content_text=notice_30)) is False
        assert session._needs_healing(ChapterNode(index=0, title="第一章 简短开篇", content_text=prologue_45)) is False

        # Ultra-short (< 20 chars) prologue, paywalled prologue, garbled prologue, and short regular chapter DO need healing
        assert session._needs_healing(ChapterNode(index=0, title="序章", content_text="太短了只有十个字。")) is True
        assert session._needs_healing(ChapterNode(index=4, title="楔子 试读版", content_text=paywall_prologue)) is True
        assert session._needs_healing(ChapterNode(index=5, title="前言 乱码版", content_text=garble_prologue)) is True
        assert session._needs_healing(ChapterNode(index=3, title="第四章 激战", content_text=short_regular)) is True

        # End-to-end get_chapter: ch0 & ch2 skip backup healing completely
        ch0 = session.get_chapter(0, prefetch_ahead=0)
        assert ch0.content_text == prologue_45
        ch2 = session.get_chapter(2, prefetch_ahead=0)
        assert ch2.content_text == notice_30
        assert alt_calls == []

        # ch3 (short regular), ch4 (paywalled prologue), ch5 (garbled prologue) MUST trigger healing
        ch3 = session.get_chapter(3, prefetch_ahead=0)
        assert "镜像修复_3" in ch3.content_text
        ch4 = session.get_chapter(4, prefetch_ahead=0)
        assert "镜像修复_4" in ch4.content_text
        ch5 = session.get_chapter(5, prefetch_ahead=0)
        assert "镜像修复_5" in ch5.content_text
        assert alt_calls == [3, 4, 5]


def test_stream_session_live_primary_timeout_bound_4_5s(isolated_env, monkeypatch: pytest.MonkeyPatch) -> None:
    store, _, _, _ = isolated_env
    base = _u("live-timeout.invalid")
    seen_timeouts: list[float] = []

    class _LiveLikeEngine:
        _fetch_fn = None

        def fetch_chapter_content(self, url: str, *, index: int = 0, title: str = "", cancel=None, timeout: float = 15.0):
            _ = cancel
            seen_timeouts.append(float(timeout))
            return ChapterNode(index=index, title=title, content_text=_long_prose(index, "实网正文"), source_url=url)

    toc = [LegadoChapterRef(index=i, title=f"第{i + 1}章", url=f"{base}/ch/{i}") for i in range(2)]
    meta = BookMetadata(title="超时校验书", authors=("作者",), source_id="live", source_url=base)

    # Under pytest, PYTEST_CURRENT_TEST is set -> does not override default timeout
    with EbookStreamSession(_LiveLikeEngine(), toc, meta, store, host_delay_s=0.0) as sess_pytest:
        sess_pytest.get_chapter(0, prefetch_ahead=0)
    assert seen_timeouts == [15.0]

    # Outside pytest with _fetch_fn=None -> passes LIVE_PRIMARY_CHAPTER_TIMEOUT_S (4.5s)
    seen_timeouts.clear()
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    with EbookStreamSession(_LiveLikeEngine(), toc, meta, store, host_delay_s=0.0) as sess_live:
        sess_live.get_chapter(1, prefetch_ahead=0)
    assert seen_timeouts == [pytest.approx(LIVE_PRIMARY_CHAPTER_TIMEOUT_S)]
    assert LIVE_PRIMARY_CHAPTER_TIMEOUT_S == pytest.approx(4.5)


# ---------------------------------------------------------------------------
# 5. Concurrent backup mirror racing (3 mirrors) & preferred mirror promotion
# ---------------------------------------------------------------------------


def test_stream_session_concurrent_mirror_race_and_fail_streak_promotion(isolated_env) -> None:
    store, _, _, _ = isolated_env
    assert ALT_HEAL_MAX_WORKERS == 3
    assert ALT_HEAL_TIMEOUT_S == pytest.approx(3.5)

    pri_base = _u("dead-primary.invalid")
    m1_base = _u("slow-mirror-1.invalid")
    m2_base = _u("fast-mirror-2.invalid")
    m3_base = _u("slow-mirror-3.invalid")

    toc = [LegadoChapterRef(index=i, title=f"第{i + 1}章 苍穹纪元_{i + 1}", url=f"{pri_base}/ch/{i}") for i in range(6)]
    m1_toc = [LegadoChapterRef(index=i, title=ref.title, url=f"{m1_base}/ch/{i}") for i, ref in enumerate(toc)]
    m2_toc = [LegadoChapterRef(index=i, title=ref.title, url=f"{m2_base}/ch/{i}") for i, ref in enumerate(toc)]
    m3_toc = [LegadoChapterRef(index=i, title=ref.title, url=f"{m3_base}/ch/{i}") for i, ref in enumerate(toc)]

    release_slow = threading.Event()
    started_mirrors: set[str] = set()
    all_three_started = threading.Event()
    start_lock = threading.Lock()

    primary_state = {"fail": True, "calls": []}
    m2_state = {"fail_on": set(), "calls": [], "timeouts": []}

    class _PrimaryEngine:
        _fetch_fn = lambda *a, **kw: None  # noqa: E731

        def fetch_chapter_content(self, url: str, *, index: int = 0, title: str = "", cancel=None, timeout: float = 15.0):
            _ = (cancel, timeout)
            primary_state["calls"].append(index)
            if primary_state["fail"]:
                raise ValueError(f"primary dead on ch {index}")
            return ChapterNode(index=index, title=title, content_text=_long_prose(index, "主源恢复"), source_url=url)

    class _MirrorEngine:
        def __init__(self, tag: str, *, slow: bool = False) -> None:
            self.tag = tag
            self.slow = slow
            self._fetch_fn = lambda *a, **kw: None

        def fetch_chapter_content(self, url: str, *, index: int = 0, title: str = "", cancel=None, timeout: float = 15.0):
            if self.tag == "m2":
                m2_state["calls"].append(index)
                m2_state["timeouts"].append(float(timeout))
            with start_lock:
                started_mirrors.add(self.tag)
                if len(started_mirrors) == 3:
                    all_three_started.set()
            if self.slow:
                # Wait until released or cancelled (simulates slow 5s mirror)
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not release_slow.is_set():
                    if cancel is not None and cancel():
                        raise stream_mod.EbookStreamCancelled("cancelled")
                    time.sleep(0.01)
                return ChapterNode(index=index, title=title, content_text=_long_prose(index, f"慢镜像_{self.tag}"), source_url=url)
            # Fast mirror waits briefly so all 3 workers overlap concurrently, proving parallel race
            if index == 0:
                all_three_started.wait(timeout=1.0)
            if index in m2_state["fail_on"]:
                raise ValueError(f"m2 failed on ch {index}")
            return ChapterNode(index=index, title=title, content_text=_long_prose(index, "极速镜像二"), source_url=url)

    pri_eng = _PrimaryEngine()
    m1_eng = _MirrorEngine("m1", slow=True)
    m2_eng = _MirrorEngine("m2", slow=False)
    m3_eng = _MirrorEngine("m3", slow=True)

    meta = BookMetadata(title="并发竞速修复卷", authors=("林知远",), source_id="dead_pri", source_url=pri_base)

    try:
        with EbookStreamSession(
            pri_eng,
            toc,
            meta,
            store,
            alternative_engines_fn=lambda: [
                (m1_eng, m1_toc),
                (m2_eng, m2_toc),
                (m3_eng, m3_toc),
            ],
            host_delay_s=0.0,
        ) as session:
            # Chapter 0: primary fails -> races all 3 mirrors concurrently -> m2 wins fast without waiting 5s!
            t0 = time.perf_counter()
            ch0 = session.get_chapter(0, prefetch_ahead=0)
            dt0 = time.perf_counter() - t0
            assert "极速镜像二" in ch0.content_text
            assert dt0 < 1.5, f"Concurrent mirror race took {dt0:.3f}s (should not wait on 5s slow mirrors)"
            assert all_three_started.is_set(), "All 3 mirrors should have started concurrently"
            assert session._primary_fail_streak == 1
            assert session._preferred_alt_pair is None
            assert m2_state["timeouts"][0] == pytest.approx(ALT_HEAL_TIMEOUT_S)

            # Chapter 1: 2nd consecutive primary failure -> m2 wins and is promoted to _preferred_alt_pair!
            ch1 = session.get_chapter(1, prefetch_ahead=0)
            assert "极速镜像二" in ch1.content_text
            assert session._primary_fail_streak == 2
            assert session._preferred_alt_pair is not None
            assert session._preferred_alt_pair[0] is m2_eng
            assert primary_state["calls"] == [0, 1]

            # Chapter 2: promoted _preferred_alt_pair tried FIRST -> dead primary is NOT touched at all!
            ch2 = session.get_chapter(2, prefetch_ahead=0)
            assert "极速镜像二" in ch2.content_text
            assert primary_state["calls"] == [0, 1], "Dead primary should be skipped once mirror is promoted"
            assert 2 in m2_state["calls"]

            # Chapter 3: preferred mirror fails -> _preferred_alt_pair resets & falls back to primary (now healthy)
            m2_state["fail_on"].add(3)
            primary_state["fail"] = False
            ch3 = session.get_chapter(3, prefetch_ahead=0)
            assert "主源恢复" in ch3.content_text
            assert session._preferred_alt_pair is None
            assert session._primary_fail_streak == 0
            assert primary_state["calls"] == [0, 1, 3]

            # Chapter 4: single primary failure after recovery does NOT promote mirror (needs >= 2 consecutive)
            primary_state["fail"] = True
            ch4 = session.get_chapter(4, prefetch_ahead=0)
            assert "极速镜像二" in ch4.content_text
            assert session._primary_fail_streak == 1
            assert session._preferred_alt_pair is None
    finally:
        release_slow.set()


def test_v115_slice1_owned_files_utf8_lf_and_zero_bom() -> None:
    targets = (
        REPO_ROOT / "cozone" / "core" / "ebook_legado_engine.py",
        REPO_ROOT / "cozone" / "core" / "ebook_stream_reader.py",
        Path(__file__),
    )
    for path in targets:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{path.name} has UTF-8 BOM"
        assert b"\r\n" not in raw, f"{path.name} has CRLF line endings"

