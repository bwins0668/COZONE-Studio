"""COZONE v1.0.0 comic sources offline unit suite (MangaDex & WEBTOON hardening).

Strictly 100% offline: zero public network requests, socket egress blocked by autouse fixture,
synthetic HTML/JSON fixtures modeling live v1.0 structures and markup drift.
"""
from __future__ import annotations

import json
from pathlib import Path
import socket
import struct
import zlib

import pytest

from cozone.core import comic_mangadex as M
from cozone.core import comic_models as C
from cozone.core import comic_webtoon as W

GO = lambda: False  # noqa: E731
MD_ID_1 = "11111111-2222-3333-4444-555555555555"
MD_ID_2 = "22222222-3333-4444-5555-666666666666"
MD_CH_1 = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


@pytest.fixture(autouse=True)
def _block_network_and_isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Guarantee zero real network egress and isolate environment directories."""
    for idx, var in enumerate(("APPDATA", "LOCALAPPDATA", "USERPROFILE", "HOME", "TEMP", "TMP")):
        folder = tmp_path / f"env_{idx}"
        folder.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv(var, str(folder))

    def _deny_socket(*args, **kwargs):
        raise AssertionError(f"Offline test attempted real network connection: {args!r}")

    monkeypatch.setattr(socket, "create_connection", _deny_socket)


def _png(w: int = 8, h: int = 12) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    raw = b"".join(b"\0" + b"\x90" * w for _ in range(h))
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def _err_kind(fn, *args, **kwargs) -> str:
    with pytest.raises(C.ComicError) as exc:
        fn(*args, **kwargs)
    return exc.value.kind


class _FakeClock:
    def __init__(self, start: float = 10_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def sleep(self, sec: float) -> None:
        self.t += max(0.0, float(sec))


class _MdNet:
    def __init__(self, *answers) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, str, bytes | None]] = []

    def __call__(self, method: str, url: str, *, max_bytes: int, cancel=None, body=None, timeout: float = 30.0):
        _ = (max_bytes, cancel, timeout)
        self.calls.append((method, url, body))
        if not self.answers:
            raise AssertionError(f"Unexpected MangaDex request: {method} {url}")
        ans = self.answers.pop(0)
        if isinstance(ans, Exception):
            raise ans
        status, headers, payload = ans
        raw = json.dumps(payload).encode("utf-8") if isinstance(payload, dict) else payload
        return status, headers, raw


class _WtNet:
    def __init__(self, *answers) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, str]] = []

    def __call__(
        self,
        method: str,
        url: str,
        *,
        max_bytes: int,
        cancel=None,
        body=None,
        timeout: float = 30.0,
        referer: str = "",
    ):
        _ = (method, max_bytes, cancel, body, timeout)
        self.calls.append((url, referer))
        if not self.answers:
            raise AssertionError(f"Unexpected WEBTOON request: {url}")
        ans = self.answers.pop(0)
        if isinstance(ans, Exception):
            raise ans
        if isinstance(ans, tuple):
            status, headers, payload = ans
            raw = payload.encode("utf-8") if isinstance(payload, str) else payload
            return status, headers, raw
        raw = ans.encode("utf-8") if isinstance(ans, str) else ans
        return 200, {}, raw


def _md_source(*answers, max_retries: int = 2) -> tuple[M.MangaDexSource, _MdNet, _FakeClock]:
    clock = _FakeClock()
    net = _MdNet(*answers)
    src = M.MangaDexSource(http=net, clock=clock, wall=clock, sleep=clock.sleep, max_retries=max_retries)
    src._report.put = lambda row: src.__dict__.setdefault("reports", []).append(row)
    return src, net, clock


def _wt_source(*answers, retries: int | None = None, fallback: bool | None = None) -> tuple[W.WebtoonSource, _WtNet, _FakeClock]:
    clock = _FakeClock()
    net = _WtNet(*answers)
    src = W.WebtoonSource(
        http=net,
        clock=clock,
        wall=clock,
        sleep=clock.sleep,
        weekday=lambda: 0,
        retries=retries,
        fallback=fallback,
    )
    return src, net, clock


def _md_ok(**payload):
    return 200, {}, {"result": "ok", **payload}


def _md_manga(
    comic_id: str = MD_ID_1,
    *,
    title: dict | str | None = None,
    alt_titles: list[dict] | None = None,
    desc: dict | str | None = None,
    cover_file: str = "poster.jpg",
    tags: list[tuple[str, dict]] | None = None,
) -> dict:
    tag_rows = [
        {"id": tid, "attributes": {"name": names}}
        for tid, names in (tags or [("cdc58593-87dd-415e-bbc0-2ec27bf404cc", {"zh-hans": "奇幻", "en": "Fantasy"})])
    ]
    return {
        "id": comic_id,
        "type": "manga",
        "attributes": {
            "title": {"ja-ro": "Sousou no Frieren"} if title is None else title,
            "altTitles": [{"zh-hans": "葬送的芙莉莲"}] if alt_titles is None else alt_titles,
            "description": {"zh-hant": "勇者一行人的後日談"} if desc is None else desc,
            "contentRating": "safe",
            "year": 2020,
            "tags": tag_rows,
        },
        "relationships": [
            {"type": "cover_art", "attributes": {"fileName": cover_file}},
            {"type": "author", "attributes": {"name": "山田钟人"}},
        ],
    }


def _wt_card(
    slug: str = "fantasy/duzhe/2089",
    title: str = "全知讀者視角",
    *,
    host: str = "https://www.webtoons.com",
    cover: str = "https://webtoon-phinf.pstatic.net/2026/poster.jpg?type=q70",
    genre: str = "奇幻冒險",
) -> str:
    g, name, num = slug.split("/")
    return (
        f'<li class="item"><a class="link" href="{host}/zh-hant/{g}/{name}/list?title_no={num}">'
        f'<div class="image_wrap" data-title-unsuitable-for-children="false">'
        f'<img src="{cover}" alt="{title}"></div>'
        f'<div class="info_text"><strong class="title">{title}</strong>'
        f'<div class="genre">{genre}</div></div></a></li>'
    )


# =========================================================================== 1. MangaDex Discovery & Failover


def test_mangadex_categories_and_genre_tags_are_well_formed() -> None:
    keys = [k for k, _ in M.CATEGORIES]
    assert keys[:3] == ["latest", "popular", "rating"]
    assert len(keys) == len(set(keys))
    assert len(M.GENRE_TAGS) >= 15
    for key, (label, tag_uuid) in M.GENRE_TAGS.items():
        assert key in keys and label
        assert M._UUID.fullmatch(tag_uuid)
        assert tag_uuid not in M.BLOCKED_TAGS


def test_mangadex_browse_popular_rating_and_genre_with_fallback() -> None:
    # 1. Popular catalog uses order[followedCount]=desc and Chinese languages first.
    src, net, _ = _md_source(_md_ok(data=[_md_manga(MD_ID_1)], total=100))
    src.category = "popular"
    res = src.search("", 1, GO)
    assert len(res.items) == 1 and res.items[0].title == "葬送的芙莉莲"
    assert "order%5BfollowedCount%5D=desc" in net.calls[0][1]
    assert "availableTranslatedLanguage%5B%5D=zh" in net.calls[0][1]
    assert "availableTranslatedLanguage%5B%5D=en" not in net.calls[0][1]

    # 2. Popular falls back to _readable (/chapter) if /manga popular fails with network error.
    chap_rel = {"id": MD_CH_1, "attributes": {}, "relationships": [{"type": "manga", "id": MD_ID_2}]}
    src, net, _ = _md_source(
        (503, {}, b""),
        (503, {}, b""),
        _md_ok(data=[chap_rel], total=1),
        _md_ok(data=[_md_manga(MD_ID_2, alt_titles=[{"zh": "迷宫饭"}])], total=1),
        max_retries=1,
    )
    fallback_res = src.browse("popular", 1, GO)
    assert [i.title for i in fallback_res.items] == ["迷宫饭"]
    assert any("/chapter?" in c[1] for c in net.calls)

    # 3. Genre browse applies includedTags[] and falls back to latestUploadedChapter when primary returns empty.
    fantasy_uuid = M.GENRE_TAGS["fantasy"][1]
    src, net, _ = _md_source(
        _md_ok(data=[], total=0),
        _md_ok(data=[_md_manga(MD_ID_1)], total=1),
        max_retries=0,
    )
    genre_res = src.browse("fantasy", 1, GO)
    assert len(genre_res.items) == 1
    assert f"includedTags%5B%5D={fantasy_uuid}" in net.calls[0][1]
    assert "order%5BlatestUploadedChapter%5D=desc" in net.calls[1][1]

    # 4. Latest browse falls back to /manga catalog when /chapter endpoint fails.
    src, net, _ = _md_source((502, {}, b""), _md_ok(data=[_md_manga(MD_ID_1)], total=1), max_retries=0)
    latest_fb = src.browse("latest", 1, GO)
    assert len(latest_fb.items) == 1 and "/manga?" in net.calls[1][1]

    # 5. Rating browse falls back to followedCount on failure; invalid category raises missing.
    src, net, _ = _md_source((504, {}, b""), _md_ok(data=[_md_manga(MD_ID_1)], total=1), max_retries=0)
    assert len(src.browse("rating", 1, GO).items) == 1
    assert _err_kind(src.browse, "unknown-genre", 1, GO) == "missing"


def test_mangadex_transient_429_and_5xx_retry_vs_long_ratelimit() -> None:
    # Short Retry-After (delta seconds) retries and succeeds without blocking source.
    src, net, clock = _md_source(
        (429, {"retry-after": "1.5"}, b""),
        (502, {}, b""),
        _md_ok(data=[_md_manga(MD_ID_1)], total=1),
        max_retries=2,
    )
    t0 = clock.t
    res = src.search("芙莉莲", 1, GO)
    assert len(res.items) == 1 and len(net.calls) == 3
    assert clock.t >= t0 + 1.5

    # Short X-RateLimit-Retry-After (epoch within 5s) also retries cleanly.
    src2, net2, clock2 = _md_source(
        (429, {"x-ratelimit-retry-after": "10002"}, b""),
        _md_ok(data=[_md_manga(MD_ID_1)], total=1),
        max_retries=1,
    )
    assert len(src2.search("x", 1, GO).items) == 1 and len(net2.calls) == 2 and clock2.t >= 10_002.0

    # Long Retry-After (> 5s) blocks immediately without burning retries.
    src3, net3, _ = _md_source(
        (429, {"retry-after": "120"}, b""),
        _md_ok(data=[], total=0),
        max_retries=2,
    )
    assert _err_kind(src3.search, "x", 1, GO) == "limited"
    assert len(net3.calls) == 1

    # Transient network exception from Http is retried once and recovers.
    src4, net4, _ = _md_source(
        C.ComicError("网络连接失败，可检查网络或代理后重试", "network"),
        _md_ok(data=[_md_manga(MD_ID_1)], total=1),
        max_retries=1,
    )
    assert len(src4.search("x", 1, GO).items) == 1 and len(net4.calls) == 2

    # Cancellation during retry sleep stops immediately.
    src5, _, _ = _md_source((503, {}, b""), _md_ok(data=[], total=0), max_retries=2)
    checks = iter([False, False, True])
    assert _err_kind(src5.search, "x", 1, lambda: next(checks, True)) == "cancelled"


def test_mangadex_schema_drift_crisp_covers_and_datasaver_fallback() -> None:
    # Detail resolves zh-hans/zh-hant locales, string descriptions, crisp .512.jpg cover, and localized tags.
    row = _md_manga(
        MD_ID_1,
        title="Plain Fallback Title",
        alt_titles=[{"zh-tw": "鏈鋸人"}],
        desc="純字串簡介",
        cover_file="cov01.png",
        tags=[("391b0423-d847-456f-aff0-8b0cfc03066b", {"zh-hk": "動作", "en": "Action"})],
    )
    src, net, _ = _md_source(
        _md_ok(data=row),
        (503, {}, b""),
        (404, {}, b""),
        (200, {}, _png(12, 16)),
        max_retries=1,
    )
    det = src.detail(MD_ID_1, GO)
    assert det.item.title == "鏈鋸人"
    assert det.description == "純字串簡介"
    assert det.tags == ("動作",)
    assert det.item.cover == f"{M.COVERS}/{MD_ID_1}/cov01.png.512.jpg"

    # Cover fetch upgrades .256.jpg -> .512.jpg, retries 503, then falls back to .256.jpg on 404.
    cover_256 = f"{M.COVERS}/{MD_ID_1}/cov01.png.256.jpg"
    raw_img = src.cover(cover_256, GO)
    assert C.image_size(raw_img) == (12, 16)
    assert [c[1] for c in net.calls[1:]] == [
        f"{M.COVERS}/{MD_ID_1}/cov01.png.512.jpg",
        f"{M.COVERS}/{MD_ID_1}/cov01.png.512.jpg",
        cover_256,
    ]

    # crisp_cover_url validation boundaries.
    assert M.crisp_cover_url(f"{M.COVERS}/{MD_ID_1}/a.jpg") == f"{M.COVERS}/{MD_ID_1}/a.jpg.512.jpg"
    assert M.crisp_cover_url(f"{M.COVERS}/{MD_ID_1}/../a.jpg") == ""
    assert M.crisp_cover_url(f"https://uploads.mangadex.org.evil/covers/{MD_ID_1}/a.jpg") == ""

    # Chapter numeric float/int and /at-home/server dataSaver fallback when data is empty.
    chap_row = {
        "id": MD_CH_1,
        "attributes": {"chapter": 12, "title": "決戰", "translatedLanguage": "zh-hk", "pages": 1, "externalUrl": None},
        "relationships": [],
    }
    saver_home = _md_ok(
        baseUrl="https://uploads.mangadex.org",
        chapter={"hash": "cd" * 16, "data": [], "dataSaver": ["p1.jpg"]},
    )
    src2, net2, _ = _md_source(_md_ok(data=[chap_row], total=1), saver_home, (200, {}, _png(6, 9)))
    ch_page = src2.chapters(MD_ID_1, 1, GO)
    assert ch_page.chapters[0].title == "第 12 话 決戰"
    refs = src2.pages(MD_CH_1, GO)
    assert len(refs) == 1
    assert src2.read(refs[0], GO) == _png(6, 9)
    assert net2.calls[-1][1] == f"https://uploads.mangadex.org/data-saver/{'cd' * 16}/p1.jpg"


# =========================================================================== 2. WEBTOON Catalog, Drift & CDN Referer


def test_webtoon_categories_popular_and_genre_fallback_chains() -> None:
    keys = [k for k, _ in W.CATEGORIES]
    assert keys[0] == "today"
    assert {"popular", "trending", "complete", "fantasy", "romance", "action", "local"}.issubset(keys)

    # 1. Popular shelf retries 503, survives empty primary markup, and falls back to /ranking -> mobile.
    src, net, _ = _wt_source(
        (503, {}, ""),
        (200, {}, "<html><body>empty</body></html>"),
        (302, {"location": "https://m.webtoons.com/zh-hant/ranking"}, ""),
        _wt_card("fantasy/duzhe/2089", "全知讀者視角", host="https://m.webtoons.com"),
        retries=1,
    )
    src.category = "popular"
    res = src.search("", 1, GO)
    assert len(res.items) == 1
    assert res.items[0].id == "fantasy/duzhe/2089"
    assert res.items[0].cover == "https://webtoon-phinf.pstatic.net/2026/poster.jpg?type=q90"
    assert [u for u, _ in net.calls] == [
        "https://www.webtoons.com/zh-hant/ranking/popular",
        "https://www.webtoons.com/zh-hant/ranking/popular",
        "https://www.webtoons.com/zh-hant/ranking",
        "https://m.webtoons.com/zh-hant/ranking",
    ]

    # 2. Genre shelf falls back from failed /genres/fantasy to /genres and filters matching genre works.
    combined_genres_html = (
        _wt_card("romance/love-story/101", "戀愛日記", genre="愛情")
        + _wt_card("fantasy/duzhe/2089", "全知讀者視角", genre="奇幻冒险")
    )
    src2, net2, _ = _wt_source((502, {}, ""), combined_genres_html, retries=0)
    src2.category = "fantasy"
    gres = src2.search("", 1, GO)
    assert [i.id for i in gres.items] == ["fantasy/duzhe/2089"]
    assert [u for u, _ in net2.calls] == [
        "https://www.webtoons.com/zh-hant/genres/fantasy",
        "https://www.webtoons.com/zh-hant/genres",
    ]

    # 3. Weekday fallback (when fallback=True) recovers via /originals on 500.
    src3, net3, _ = _wt_source((500, {}, ""), _wt_card("action/hero/77", "英雄"), retries=0, fallback=True)
    wres = src3.search("", 1, GO)
    assert [i.id for i in wres.items] == ["action/hero/77"]
    assert net3.calls[1][0] == "https://www.webtoons.com/zh-hant/originals"


def test_webtoon_selector_hardening_against_html_and_mobile_drift() -> None:
    # Mixed-case slug (MagicSeven), underscore genre, relative href, lazy cover skipping bg_transparency,
    # <p class="subj"> title, data-genre subtitle, and age-gated card exclusion.
    drifted_catalog = """
    <ul>
      <li data-age-gate="true">
        <a href="/zh-hant/thriller/adult-work/999/list?title_no=999"><p class="subj">限制級</p></a>
      </li>
      <li>
        <a data-genre="FANTASY" href="/zh-hant/local/MagicSeven/list?title_no=406&amp;sortOrder=MANA">
          <img src="https://webtoons-static.pstatic.net/image/bg_transparency.png"
               data-lazy-src="https://swebtoon-phinf.pstatic.net/2026/magic.jpg?type=a92" alt="Magic Seven">
          <p class="subj _title">幻境七號</p>
        </a>
      </li>
      <li>
        <a href="https://m.webtoons.com/zh-hant/western_palace/queen-reborn/list?title_no=512">
          <img data-src="https://mwebtoon-phinf.pstatic.net/2026/queen.jpg?type=f218_218" alt="王妃重生">
        </a>
      </li>
    </ul>
    """
    src, _, _ = _wt_source(drifted_catalog)
    items = src.search("", 1, GO).items
    assert [(i.id, i.title, i.subtitle) for i in items] == [
        ("local/MagicSeven/406", "幻境七號", "奇幻冒险"),
        ("western_palace/queen-reborn/512", "王妃重生", ""),
    ]
    assert items[0].cover == "https://swebtoon-phinf.pstatic.net/2026/magic.jpg?type=q90"
    assert items[1].cover == "https://mwebtoon-phinf.pstatic.net/2026/queen.jpg?type=q90"
    # Uppercase in genre segment remains strictly rejected.
    assert _err_kind(src.detail, "Local/MagicSeven/406", GO) == "missing"

    # Detail & mobile episode list drift: content-first <meta>, JSON authors/tags/lastEpisodeNo, href episode_no.
    drifted_work_html = """
    <html><head>
      <meta content='幻境七號' property='og:title'>
      <meta content="https://swebtoon-phinf.pstatic.net/2026/magic.jpg?type=crop540_540" property="og:image">
      <meta content="冒險故事簡介" name="description">
    </head><body>
      <script>
        window.__STATE__ = {"tag":{"tagList":["奇幻","冒險"]},"episodeMeta":{"lastEpisodeNo":4},
        "authors":[{"name":"甲作家"},{"name":"乙繪師"}]};
      </script>
      <ul>
        <li><a href="/zh-hant/local/MagicSeven/ep4/viewer?title_no=406&amp;episode_no=4">
          <p class="sub_title">第四章 覺醒</p></a></li>
      </ul>
    </body></html>
    """
    # Viewer drift: _thumbnailImages must be ignored; reordered attributes & toonLayer fallback must work.
    drifted_viewer_html = """
    <div class="nav">
      <img data-url="https://webtoon-phinf.pstatic.net/2026/thumb.png" class="_thumbnailImages">
    </div>
    <div id="toonLayer">
      <img src="https://webtoons-static.pstatic.net/image/bg_transparency.png"
           data-src="https://webtoon-phinf.pstatic.net/2026/page_01.png?type=opti" class="lazy _toon_img">
      <img data-url="https://swebtoon-phinf.pstatic.net/2026/page_02.png?type=q90" class="_images">
    </div>
    """
    src2, net2, _ = _wt_source(drifted_work_html, drifted_viewer_html, _png(10, 20), _png(10, 20))
    det = src2.detail("local/MagicSeven/406", GO)
    assert det.item.title == "幻境七號"
    assert det.item.cover == "https://swebtoon-phinf.pstatic.net/2026/magic.jpg?type=q90"
    assert det.description == "冒險故事簡介"
    assert det.authors == ("甲作家", "乙繪師")
    assert det.tags == ("奇幻", "冒險")

    ch_page = src2.chapters("local/MagicSeven/406", 1, GO)
    assert [c.title for c in ch_page.chapters] == ["第 1 话", "第 2 话", "第 3 话", "第四章 覺醒"]

    p_refs = src2.pages("local/MagicSeven/406#4", GO)
    assert len(p_refs) == 2
    assert src2.read(p_refs[0], GO) == _png(10, 20)
    assert src2.read(p_refs[1], GO) == _png(10, 20)
    assert [u for u, _ in net2.calls[2:]] == [
        "https://webtoon-phinf.pstatic.net/2026/page_01.png?type=opti",
        "https://swebtoon-phinf.pstatic.net/2026/page_02.png?type=q90",
    ]
    assert all(ref == "https://www.webtoons.com/" for _, ref in net2.calls[2:])


def test_webtoon_mandatory_cdn_referer_crisp_cover_fallback_and_transient_retry() -> None:
    # 1. Http automatically injects Referer for WEBTOON CDN hosts when omitted, never for unrelated hosts.
    seen_headers: list[dict[str, str]] = []

    class _FakeResp:
        status_code = 200
        headers: dict[str, str] = {}

        @staticmethod
        def iter_content(_n: int):
            yield b"ok"

        @staticmethod
        def close() -> None:
            pass

    class _FakeSess:
        @staticmethod
        def request(_method: str, _url: str, **kw):
            seen_headers.append(dict(kw["headers"]))
            return _FakeResp()

    transport = M.Http()
    transport._get = lambda: _FakeSess()
    transport("GET", "https://webtoon-phinf.pstatic.net/2026/p1.jpg", max_bytes=64)
    transport("GET", "https://mwebtoon-phinf.pstatic.net/2026/p2.jpg", max_bytes=64)
    transport("GET", "https://uploads.mangadex.org/covers/x.jpg", max_bytes=64)
    assert seen_headers[0]["Referer"] == "https://www.webtoons.com/"
    assert seen_headers[1]["Referer"] == "https://www.webtoons.com/"
    assert "Referer" not in seen_headers[2]

    # 2. cdn_referer_for & image_headers extract safe WEBTOON origin and refuse foreign domains.
    assert W.cdn_referer_for("https://m.webtoons.com/zh-hant/fantasy/duzhe/list?title_no=2089") == "https://m.webtoons.com/"
    assert W.cdn_referer_for('<meta property="og:url" content="https://evil.example/x">') == "https://www.webtoons.com/"
    assert W.WebtoonSource.image_headers() == {"Referer": "https://www.webtoons.com/"}

    # 3. WebtoonSource.cover upgrades crop540_540 -> q90, retries short 429/502, and falls back to raw URL on 404.
    src, net, clock = _wt_source(
        (429, {"retry-after": "1"}, b""),
        (404, {}, b""),
        (502, {}, b""),
        _png(16, 24),
        retries=2,
    )
    cropped = "https://swebtoon-phinf.pstatic.net/2026/poster.jpg?type=crop540_540"
    t0 = clock.t
    raw = src.cover(cropped, GO)
    assert C.image_size(raw) == (16, 24) and clock.t >= t0 + 1.0
    assert net.calls == [
        ("https://swebtoon-phinf.pstatic.net/2026/poster.jpg?type=q90", "https://www.webtoons.com/"),
        ("https://swebtoon-phinf.pstatic.net/2026/poster.jpg?type=q90", "https://www.webtoons.com/"),
        (cropped, "https://www.webtoons.com/"),
        (cropped, "https://www.webtoons.com/"),
    ]


def test_webtoon_local_search_includes_cached_genre_shelves_and_genre_subtitle_matches() -> None:
    shelves = [_wt_card(f"drama/work-{i}/{i}", f"作品{i}", genre="劇情") for i in range(1, 9)]
    genre_shelf = _wt_card("fantasy/starlight/808", "星光騎士", genre="奇幻冒險")
    src, net, _ = _wt_source(genre_shelf, *shelves)

    # Pre-warm fantasy genre shelf, then search Simplified Chinese across weekday + cached genre shelves.
    src.category = "fantasy"
    assert len(src.search("", 1, GO).items) == 1
    found_title = src.search("星光骑士", 1, GO)
    assert [i.id for i in found_title.items] == ["fantasy/starlight/808"]
    assert len(net.calls) == 9

    # Searching by 2+ char genre keyword finds matching subtitle works with zero extra network calls.
    found_genre = src.search("奇幻冒险", 1, GO)
    assert [i.id for i in found_genre.items] == ["fantasy/starlight/808"]
    assert len(net.calls) == 9


def test_viewer_container_fallback_and_fail_closed_security_boundaries() -> None:
    # 1. Viewer container id="_imageList" extracts strip URLs even if class="_images" is removed upstream.
    container_only_html = """
    <div id="_imageList">
      <img class="_thumbnailCheckVisible" data-src="https://webtoon-phinf.pstatic.net/2026/skip_thumb.png">
      <img src="https://webtoon-phinf.pstatic.net/2026/strip_a.jpg?type=opti">
      <img data-url="https://swebtoon-phinf.pstatic.net/2026/strip_b.jpg?type=opti">
    </div>
    """
    src, net, _ = _wt_source(container_only_html, _png(6, 12))
    refs = src.pages("fantasy/duzhe/2089#1", GO)
    assert len(refs) == 2
    assert src.read(refs[1], GO) == _png(6, 12)
    assert net.calls[-1] == ("https://swebtoon-phinf.pstatic.net/2026/strip_b.jpg?type=opti", "https://www.webtoons.com/")

    # 2. _work falls back to m.webtoons.com on 503 when fallback=True, but never swallows 404 or ageGate.
    mobile_work_html = '<h1 class="subj">行動版作品</h1><p class="summary">行動版簡介</p>'
    src_mob, net_mob, _ = _wt_source((503, {}, ""), mobile_work_html, retries=0, fallback=True)
    det_mob = src_mob.detail("fantasy/duzhe/2089", GO)
    assert (det_mob.item.title, det_mob.description) == ("行動版作品", "行動版簡介")
    assert [u for u, _ in net_mob.calls] == [
        "https://www.webtoons.com/zh-hant/fantasy/duzhe/list?title_no=2089",
        "https://m.webtoons.com/zh-hant/fantasy/duzhe/list?title_no=2089",
    ]

    src_404, net_404, _ = _wt_source((404, {}, ""), retries=0, fallback=True)
    assert _err_kind(src_404.detail, "fantasy/duzhe/2089", GO) == "missing" and len(net_404.calls) == 1

    # 3. Rate-limit (403/limited) and unsafe redirect errors are NEVER swallowed by category fallback.
    src_lim, net_lim, _ = _wt_source((403, {}, ""), retries=0, fallback=True)
    src_lim.category = "popular"
    assert _err_kind(src_lim.search, "", 1, GO) == "limited" and len(net_lim.calls) == 1

    src_unsafe, net_unsafe, _ = _wt_source((302, {"location": "https://evil.example/zh-hant/x"}, ""), retries=0)
    src_unsafe.category = "popular"
    assert _err_kind(src_unsafe.search, "", 1, GO) == "unsafe" and len(net_unsafe.calls) == 1

    md_lim, md_net, _ = _md_source((403, {}, b""), max_retries=0)
    assert _err_kind(md_lim.browse, "popular", 1, GO) == "limited" and len(md_net.calls) == 1

