"""Offline TDD unit tests for JavDB models, HTML classification, catalog & stream parsing."""
from __future__ import annotations

from urllib.parse import parse_qs, urlsplit
import socket

import pytest

from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute


@pytest.fixture(autouse=True)
def _block_live_network(monkeypatch):
    """Guarantee 100% offline execution: forbid real DNS or outbound sockets."""
    def _deny(*args, **kwargs):
        raise AssertionError(f"Offline unit test attempted network call: {args!r}")

    monkeypatch.setattr(socket, "getaddrinfo", _deny)
    monkeypatch.setattr(socket, "create_connection", _deny)


def _unpack_classification(res):
    """Extract (state, authenticated, account_hint) from dataclass or tuple return."""
    if hasattr(res, "state"):
        return (
            res.state,
            bool(getattr(res, "authenticated", False)),
            str(getattr(res, "account_hint", "") or ""),
        )
    if isinstance(res, tuple):
        state = res[0]
        if len(res) >= 3 and isinstance(res[1], bool):
            return state, res[1], str(res[2] or "")
        if len(res) == 2 and isinstance(res[1], bool):
            return state, res[1], ""
        return state, False, ""
    return res, False, ""


def _extract_state(res):
    """Extract JavdbPageState from enum, dataclass, or (state, ...) tuple."""
    if isinstance(res, tuple):
        return res[0]
    if hasattr(res, "state"):
        return res.state
    return res


def _header_ci(headers: dict[str, str], name: str) -> str | None:
    target = name.lower()
    for k, v in headers.items():
        if k.lower() == target:
            return v
    return None


# ---------------------------------------------------------------------------
# Synthetic offline HTML fixtures (zero live network / zero credentials)
# ---------------------------------------------------------------------------

_GEO_BLOCK_EN_HTML = """<!doctype html>
<html><body>
<p>Due to copyright restrictions, access to this site is prohibited in the country where your internet is located.</p>
</body></html>
"""

_GEO_BLOCK_ZH_TW_HTML = """<!doctype html>
<html><body>
<p>由於版權限制，本站禁止了你的網路所在國家的訪問。</p>
</body></html>
"""

_GEO_BLOCK_ZH_CN_HTML = """<!doctype html>
<html><body>
<p>由于版权限制，本站禁止了你的网络所在国家的访问。</p>
</body></html>
"""

_GEO_BLOCK_WITH_PASSIVE_JSD_HTML = """<!doctype html>
<html><body>
<p>Due to copyright restrictions, access to this site is prohibited in the country where your internet is located.</p>
<p>由於版權限制，本站禁止了你的網路所在國家的訪問。</p>
<script>(function(){var a=document.createElement('iframe');a.src='/cdn-cgi/challenge-platform/scripts/jsd/main.js';})();</script>
</body></html>
"""

_TURNSTILE_HTML = """<!doctype html>
<html lang="en">
<head><title>Just a moment...</title></head>
<body>
  <div class="main-wrapper">
    <h1>Checking if the site connection is secure</h1>
    <div class="cf-turnstile" data-sitekey="0x4AAAAAAFixture"></div>
    <script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>
  </div>
</body>
</html>
"""

_AGE_GATE_EN_HTML = """<!doctype html>
<html>
<head><title>JavDB</title></head>
<body>
  <div class="modal is-active over18-modal">
    <div class="modal-card">
      <p>Are you over 18 years old? This site contains adult content.</p>
      <a class="button is-success" href="/over18?respond=1">Yes, I am 18 or older</a>
    </div>
  </div>
</body>
</html>
"""

_AGE_GATE_ZH_HTML = """<!doctype html>
<html>
<head><title>JavDB</title></head>
<body>
  <div class="modal is-active over18-modal">
    <div class="modal-card">
      <p>您是否已滿18歲？本網站包含成人內容。</p>
      <a class="button is-success" href="/over18?respond=1">是，我已滿18歲</a>
    </div>
  </div>
</body>
</html>
"""

_LOGIN_FORM_HTML = """<!doctype html>
<html>
<head><title>Sign in - JavDB</title></head>
<body>
  <section class="section">
    <form action="/user_sessions" accept-charset="UTF-8" method="post">
      <input type="text" name="email" placeholder="Email or username" />
      <input type="password" name="password" placeholder="Password" />
      <button type="submit">Sign in</button>
    </form>
  </section>
</body>
</html>
"""

_AUTH_CATALOG_HTML = """<!doctype html>
<html>
<head><title>Censored - JavDB</title></head>
<body>
  <nav class="navbar">
    <div class="navbar-end">
      <a class="navbar-link" href="/users/profile">member_demo</a>
      <a class="navbar-item" href="/logout" data-method="delete">Sign out</a>
    </div>
  </nav>
  <div class="movie-list h cols-4 vcols-8">
    <div class="item">
      <a class="box" href="/v/AbC12" title="ABC-123 Synthetic Cinema Entry">
        <div class="cover">
          <img loading="lazy" src="/assets/placeholder.png" data-src="//c0.jdbstatic.com/covers/ab/AbC12.jpg" />
        </div>
        <div class="video-title"><strong>ABC-123</strong> Synthetic Cinema Entry</div>
        <div class="score">
          <span class="value">&nbsp;4.52分, 由120人評價</span>
        </div>
        <div class="meta">2026-11-15</div>
        <div class="tags has-addons">
          <span class="tag is-warning">含中字磁鏈</span>
          <span class="tag is-success">今日新種</span>
        </div>
      </a>
    </div>
    <div class="item">
      <a class="box" href="/v/XyZ98" title="XYZ-987 Second Synthetic Entry">
        <div class="cover">
          <img loading="lazy" src="https://c0.jdbstatic.com/covers/xy/XyZ98.jpg" />
        </div>
        <div class="video-title"><strong>XYZ-987</strong> Second Synthetic Entry</div>
        <div class="score">
          <span class="value">&nbsp;4.10分, 由35人评价</span>
        </div>
        <div class="meta">2025-08-20</div>
        <div class="tags has-addons">
          <span class="tag is-info">可在线播放</span>
        </div>
      </a>
    </div>
    <div class="item">
      <a class="box" href="https://evil.example/v/Bad99" title="Offsite Injection">
        <div class="video-title"><strong>BAD-999</strong> Should Be Ignored</div>
      </a>
    </div>
  </div>
  <nav class="pagination">
    <a class="pagination-next" rel="next" href="/censored?page=2">下一頁</a>
  </nav>
</body>
</html>
"""

_AUTH_CATALOG_LAST_PAGE_HTML = """<!doctype html>
<html>
<head><title>Censored - JavDB</title></head>
<body>
  <nav class="navbar">
    <a href="/users/profile">tester_01</a>
    <a href="/users/sign_out">登出</a>
  </nav>
  <div class="movie-list">
    <div class="item">
      <a class="box" href="/v/LmN45">
        <div class="cover"><img data-src="https://c0.jdbstatic.com/covers/lm/LmN45.jpg" /></div>
        <div class="video-title"><strong>LMN-045</strong> Last Page Item</div>
        <div class="score"><span class="value">3.95分, 由18人評價</span></div>
        <div class="meta">2024-03-10</div>
      </a>
    </div>
  </div>
</body>
</html>
"""

_DETAIL_FULL_AND_PREVIEW_HTML = """<!doctype html>
<html>
<head><title>ABC-123 Synthetic Detail - JavDB</title></head>
<body>
  <nav class="navbar">
    <a href="/users/profile">member_demo</a>
    <a href="/logout" data-method="delete">Sign out</a>
  </nav>
  <div class="video-meta-panel">
    <h2 class="title is-4"><strong>ABC-123</strong> Synthetic Detail Entry</h2>
    <img class="video-cover" src="https://c0.jdbstatic.com/covers/ab/AbC12.jpg" />
  </div>
  <video id="preview-video" controls>
    <source src="https://cdn.example/preview/a.mp4" type="video/mp4" />
  </video>
  <div class="online-player">
    <video id="full-video" controls>
      <source src="https://cdn.example/stream/full.m3u8" type="application/vnd.apple.mpegurl" />
    </video>
  </div>
</body>
</html>
"""

_DETAIL_PREVIEW_ONLY_HTML = """<!doctype html>
<html>
<head><title>ABC-456 Preview Only - JavDB</title></head>
<body>
  <nav class="navbar">
    <a href="/users/profile">member_demo</a>
    <a href="/logout" data-method="delete">Sign out</a>
  </nav>
  <h2 class="title is-4"><strong>ABC-456</strong> Trailer Only Entry</h2>
  <img class="video-cover" src="//c0.jdbstatic.com/covers/ab/AbC456.jpg" />
  <video id="preview-video" controls>
    <source src="https://cdn.example/preview/a.mp4" type="video/mp4" />
  </video>
  <div id="magnets-content">
    <a href="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567">ABC-456-UC.torrent</a>
    <a href="magnet:?xt=urn:btih:fedcba9876543210fedcba9876543210fedcba98">ABC-456.torrent</a>
  </div>
</body>
</html>
"""

_DETAIL_VIP_TW_HTML = """<!doctype html>
<html>
<head><title>VIP-001 - JavDB</title></head>
<body>
  <nav class="navbar"><a href="/users/profile">member_demo</a></nav>
  <h2 class="title is-4"><strong>VIP-001</strong> Members Only Entry</h2>
  <div class="message is-warning">
    <div class="message-body">VIP會員專享，請開通VIP後觀看完整正片。</div>
  </div>
  <video id="preview-video" controls>
    <source src="https://cdn.example/preview/vip.mp4" type="video/mp4" />
  </video>
</body>
</html>
"""

_DETAIL_VIP_CN_HTML = """<!doctype html>
<html>
<head><title>VIP-002 - JavDB</title></head>
<body>
  <nav class="navbar"><a href="/users/profile">member_demo</a></nav>
  <h2 class="title is-4"><strong>VIP-002</strong> Members Only Simplified</h2>
  <div class="vip-banner">开通VIP即可解锁在线完整观看权限</div>
</body>
</html>
"""

_DETAIL_UNSAFE_URLS_HTML = """<!doctype html>
<html>
<head><title>SEC-001 - JavDB</title></head>
<body>
  <nav class="navbar"><a href="/users/profile">member_demo</a></nav>
  <h2 class="title is-4"><strong>SEC-001</strong> Unsafe Stream URLs</h2>
  <video id="player-http">
    <source src="http://cdn.example/stream/insecure.m3u8" type="application/vnd.apple.mpegurl" />
  </video>
  <video id="player-loopback">
    <source src="https://127.0.0.1/a.m3u8" type="application/vnd.apple.mpegurl" />
  </video>
  <video id="player-lan">
    <source src="https://192.168.1.50/private.m3u8" type="application/vnd.apple.mpegurl" />
  </video>
  <video id="player-rfc1918">
    <source src="https://10.0.0.8/internal.mp4" type="video/mp4" />
  </video>
  <video id="player-localhost">
    <source src="https://localhost/local.m3u8" type="application/vnd.apple.mpegurl" />
  </video>
  <video id="preview-video">
    <source src="http://cdn.example/preview/insecure.mp4" type="video/mp4" />
  </video>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# 1. cozone.core.javdb_models: candidates_to_routes
# ---------------------------------------------------------------------------


def test_candidates_to_routes_orders_full_first_and_preview_second():
    from cozone.core.javdb_models import JavdbStreamCandidate, candidates_to_routes

    # Pass preview BEFORE full to prove deterministic ordering places full first.
    preview = JavdbStreamCandidate(
        url="https://cdn.example/preview/a.mp4",
        label="官方预告片",
        kind="preview",
        mime="video/mp4",
        quality="预告",
    )
    full = JavdbStreamCandidate(
        url="https://cdn.example/stream/full.m3u8",
        label="高清正片",
        kind="full",
        mime="application/vnd.apple.mpegurl",
        quality="1080P",
    )

    routes = candidates_to_routes([preview, full])
    assert len(routes) == 2
    assert all(isinstance(rt, PlayRoute) for rt in routes)

    assert routes[0].source_id == "javdb_full"
    assert routes[0].is_direct_stream is True
    assert len(routes[0].episodes) == 1
    assert isinstance(routes[0].episodes[0], PlayEpisode)
    assert routes[0].episodes[0].url == "https://cdn.example/stream/full.m3u8"

    assert routes[1].source_id == "javdb_preview"
    assert routes[1].quality == "预告"
    assert routes[1].is_direct_stream is True
    assert len(routes[1].episodes) == 1
    assert routes[1].episodes[0].url == "https://cdn.example/preview/a.mp4"


def test_candidates_to_routes_include_preview_false_and_empty():
    from cozone.core.javdb_models import JavdbStreamCandidate, candidates_to_routes

    preview = JavdbStreamCandidate(
        url="https://cdn.example/preview/a.mp4",
        label="预告",
        kind="preview",
    )
    full = JavdbStreamCandidate(
        url="https://cdn.example/stream/full.m3u8",
        label="正片",
        kind="full",
    )

    only_full = candidates_to_routes([preview, full], include_preview=False)
    assert len(only_full) == 1
    assert only_full[0].source_id == "javdb_full"
    assert only_full[0].episodes[0].url == "https://cdn.example/stream/full.m3u8"

    assert len(candidates_to_routes([preview], include_preview=False)) == 0
    assert len(candidates_to_routes([])) == 0

    only_preview = candidates_to_routes([preview], include_preview=True)
    assert len(only_preview) == 1
    assert only_preview[0].source_id == "javdb_preview"
    assert only_preview[0].quality == "预告"


# ---------------------------------------------------------------------------
# 2. cozone.core.javdb_catalog: build_catalog_url
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("category_id", "expected_path", "expected_params"),
    [
        ("home", "/", {}),
        ("censored", "/censored", {}),
        ("uncensored", "/uncensored", {}),
        ("rankings", "/rankings/movies", {"p": ["daily"], "t": ["censored"]}),
        ("watched", "/users/watched_videos", {}),
        ("want", "/users/want_watch_videos", {}),
    ],
)
def test_build_catalog_url_for_all_categories(category_id, expected_path, expected_params):
    from cozone.core.javdb_catalog import build_catalog_url

    url_p1 = build_catalog_url(category_id)
    sp1 = urlsplit(url_p1)
    assert sp1.scheme == "https"
    assert sp1.netloc == "javdb.com"
    assert sp1.path == expected_path
    qs1 = parse_qs(sp1.query)
    for k, v in expected_params.items():
        assert qs1.get(k) == v

    url_p2 = build_catalog_url(category_id, page=2)
    sp2 = urlsplit(url_p2)
    assert sp2.scheme == "https"
    assert sp2.netloc == "javdb.com"
    assert sp2.path == expected_path
    qs2 = parse_qs(sp2.query)
    for k, v in expected_params.items():
        assert qs2.get(k) == v
    assert qs2.get("page") == ["2"]


def test_build_catalog_url_keyword_search_and_fallbacks():
    from cozone.core.javdb_catalog import build_catalog_url

    search_url = build_catalog_url("home", keyword="ABC-123", page=2)
    sp = urlsplit(search_url)
    qs = parse_qs(sp.query)
    assert sp.scheme == "https"
    assert sp.netloc == "javdb.com"
    assert sp.path == "/search"
    assert qs.get("q") == ["ABC-123"]
    assert qs.get("f") == ["all"]
    assert qs.get("page") == ["2"]

    cjk_url = build_catalog_url("censored", keyword="测试 关键词", page=2)
    sp_cjk = urlsplit(cjk_url)
    qs_cjk = parse_qs(sp_cjk.query)
    assert sp_cjk.path == "/search"
    assert qs_cjk.get("q") == ["测试 关键词"]
    assert qs_cjk.get("f") == ["all"]
    assert qs_cjk.get("page") == ["2"]

    # Whitespace-only keyword falls back to category path; invalid category falls back to home.
    assert urlsplit(build_catalog_url("censored", keyword="   ")).path == "/censored"
    fallback = urlsplit(build_catalog_url("unknown_category", page=0))
    assert fallback.scheme == "https"
    assert fallback.netloc == "javdb.com"
    assert fallback.path == "/"
    assert "page" not in parse_qs(fallback.query)


# ---------------------------------------------------------------------------
# 3. cozone.core.javdb_catalog: classify_html_response
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "html_text",
    [
        _GEO_BLOCK_EN_HTML,
        _GEO_BLOCK_ZH_TW_HTML,
        _GEO_BLOCK_ZH_CN_HTML,
        _GEO_BLOCK_WITH_PASSIVE_JSD_HTML,
    ],
)
def test_classify_html_response_region_blocked_http_200_never_ok(html_text):
    from cozone.core.javdb_catalog import classify_html_response
    from cozone.core.javdb_models import JavdbPageState

    state, authenticated, _hint = _unpack_classification(
        classify_html_response(200, "https://javdb.com/", html_text)
    )
    assert state == JavdbPageState.REGION_BLOCKED
    assert state != JavdbPageState.OK
    assert authenticated is False


@pytest.mark.parametrize("status_code", [200, 403, 503])
def test_classify_html_response_cloudflare_turnstile_challenge(status_code):
    from cozone.core.javdb_catalog import classify_html_response
    from cozone.core.javdb_models import JavdbPageState

    state, authenticated, _hint = _unpack_classification(
        classify_html_response(status_code, "https://javdb.com/", _TURNSTILE_HTML)
    )
    assert state == JavdbPageState.HUMAN_CHALLENGE_REQUIRED
    assert authenticated is False


@pytest.mark.parametrize("html_text", [_AGE_GATE_EN_HTML, _AGE_GATE_ZH_HTML])
def test_classify_html_response_age_gate_modal(html_text):
    from cozone.core.javdb_catalog import classify_html_response
    from cozone.core.javdb_models import JavdbPageState

    state, authenticated, _hint = _unpack_classification(
        classify_html_response(200, "https://javdb.com/", html_text)
    )
    assert state == JavdbPageState.AGE_GATE_REQUIRED
    assert authenticated is False


def test_classify_html_response_login_form_and_login_url():
    from cozone.core.javdb_catalog import classify_html_response
    from cozone.core.javdb_models import JavdbPageState

    st_unauth, auth1, _ = _unpack_classification(
        classify_html_response(
            200,
            "https://javdb.com/login?locale=en",
            _LOGIN_FORM_HTML,
            requested_auth_page=False,
        )
    )
    assert st_unauth == JavdbPageState.UNAUTHENTICATED
    assert auth1 is False

    st_expired, auth2, _ = _unpack_classification(
        classify_html_response(
            200,
            "https://javdb.com/login?locale=en",
            _LOGIN_FORM_HTML,
            requested_auth_page=True,
        )
    )
    assert st_expired == JavdbPageState.SESSION_EXPIRED
    assert auth2 is False

    # Login URL alone without form also distinguishes UNAUTHENTICATED vs SESSION_EXPIRED.
    st_url_unauth, _, _ = _unpack_classification(
        classify_html_response(200, "https://javdb.com/login", "<html><body>Sign in</body></html>", requested_auth_page=False)
    )
    st_url_exp, _, _ = _unpack_classification(
        classify_html_response(200, "https://javdb.com/login", "<html><body>Sign in</body></html>", requested_auth_page=True)
    )
    assert st_url_unauth == JavdbPageState.UNAUTHENTICATED
    assert st_url_exp == JavdbPageState.SESSION_EXPIRED


def test_classify_html_response_http_error_statuses():
    from cozone.core.javdb_catalog import classify_html_response
    from cozone.core.javdb_models import JavdbPageState

    st_401_new, _, _ = _unpack_classification(
        classify_html_response(401, "https://javdb.com/users/watched_videos", "Unauthorized", requested_auth_page=False)
    )
    st_401_exp, _, _ = _unpack_classification(
        classify_html_response(401, "https://javdb.com/users/watched_videos", "Unauthorized", requested_auth_page=True)
    )
    st_403, _, _ = _unpack_classification(
        classify_html_response(403, "https://javdb.com/v/AbC12", "<html><body>403 Forbidden</body></html>")
    )
    st_502, _, _ = _unpack_classification(
        classify_html_response(502, "https://javdb.com/", "<html><body>502 Bad Gateway</body></html>")
    )

    assert st_401_new == JavdbPageState.UNAUTHENTICATED
    assert st_401_exp == JavdbPageState.SESSION_EXPIRED
    assert st_403 == JavdbPageState.PERMISSION_DENIED
    assert st_502 == JavdbPageState.NETWORK_ERROR


def test_classify_html_response_authenticated_page_extracts_account_hint():
    from cozone.core.javdb_catalog import classify_html_response
    from cozone.core.javdb_models import JavdbPageState

    state, authenticated, account_hint = _unpack_classification(
        classify_html_response(200, "https://javdb.com/censored", _AUTH_CATALOG_HTML, requested_auth_page=True)
    )
    assert state == JavdbPageState.OK
    assert authenticated is True
    assert "member_demo" in account_hint

    state2, authenticated2, account_hint2 = _unpack_classification(
        classify_html_response(200, "https://javdb.com/censored?page=9", _AUTH_CATALOG_LAST_PAGE_HTML)
    )
    assert state2 == JavdbPageState.OK
    assert authenticated2 is True
    assert "tester_01" in account_hint2


# ---------------------------------------------------------------------------
# 4. cozone.core.javdb_catalog: parse_catalog_html
# ---------------------------------------------------------------------------


def test_parse_catalog_html_parses_cards_posters_metadata_and_pagination():
    from cozone.core.javdb_catalog import parse_catalog_html
    from cozone.core.javdb_models import JavdbCatalogResult, JavdbPageState

    res = parse_catalog_html(_AUTH_CATALOG_HTML, status_code=200, final_url="https://javdb.com/censored")
    assert isinstance(res, JavdbCatalogResult)
    assert res.state == JavdbPageState.OK
    assert res.authenticated is True
    assert "member_demo" in res.account_hint
    assert res.has_next_page is True
    assert len(res.items) == 2

    first, second = res.items
    assert isinstance(first, CinemaItem)
    assert first.key == "javdb:AbC12"
    assert first.detail_url == "https://javdb.com/v/AbC12"
    assert first.poster_url == "https://c0.jdbstatic.com/covers/ab/AbC12.jpg"
    assert "ABC-123" in first.title
    assert "Synthetic Cinema Entry" in first.title
    assert first.year == "2026"
    assert "4.52" in first.remarks
    assert "含中字磁鏈" in f"{first.remarks} {first.category} {first.summary}"

    assert isinstance(second, CinemaItem)
    assert second.key == "javdb:XyZ98"
    assert second.detail_url == "https://javdb.com/v/XyZ98"
    assert second.poster_url == "https://c0.jdbstatic.com/covers/xy/XyZ98.jpg"
    assert "XYZ-987" in second.title
    assert second.year == "2025"
    assert "4.10" in second.remarks

    # Last page without rel="next" reports has_next_page=False.
    last_res = parse_catalog_html(_AUTH_CATALOG_LAST_PAGE_HTML, status_code=200, final_url="https://javdb.com/censored?page=9")
    assert last_res.state == JavdbPageState.OK
    assert last_res.has_next_page is False
    assert len(last_res.items) == 1
    assert last_res.items[0].key == "javdb:LmN45"


def test_parse_catalog_html_region_block_returns_empty_items_and_region_blocked():
    from cozone.core.javdb_catalog import parse_catalog_html
    from cozone.core.javdb_models import JavdbPageState

    for html_text in (_GEO_BLOCK_EN_HTML, _GEO_BLOCK_ZH_TW_HTML, _GEO_BLOCK_WITH_PASSIVE_JSD_HTML):
        res = parse_catalog_html(html_text, status_code=200, final_url="https://javdb.com/")
        assert res.state == JavdbPageState.REGION_BLOCKED
        assert len(res.items) == 0
        assert res.authenticated is False
        assert res.has_next_page is False


# ---------------------------------------------------------------------------
# 5. cozone.core.javdb_streams: parse_detail_html, merge_dynamic_stream_url,
#    build_stream_headers, classify_playback_error
# ---------------------------------------------------------------------------


def test_parse_detail_html_with_full_and_preview_streams():
    from cozone.core.javdb_models import JavdbDetailResult, JavdbPageState
    from cozone.core.javdb_streams import parse_detail_html

    res = parse_detail_html(
        _DETAIL_FULL_AND_PREVIEW_HTML,
        status_code=200,
        final_url="https://javdb.com/v/AbC12",
    )
    assert isinstance(res, JavdbDetailResult)
    assert res.state == JavdbPageState.OK
    assert res.has_full_stream is True
    assert res.has_preview_only is False
    assert res.item is not None
    assert isinstance(res.item, CinemaItem)
    assert len(res.item.routes) >= 2

    assert res.item.routes[0].source_id == "javdb_full"
    assert res.item.routes[0].episodes[0].url == "https://cdn.example/stream/full.m3u8"
    assert res.item.routes[1].source_id == "javdb_preview"
    assert res.item.routes[1].quality == "预告"
    assert res.item.routes[1].episodes[0].url == "https://cdn.example/preview/a.mp4"


def test_parse_detail_html_preview_only_never_reports_ok_or_full_stream():
    from cozone.core.javdb_models import JavdbPageState
    from cozone.core.javdb_streams import parse_detail_html

    res = parse_detail_html(
        _DETAIL_PREVIEW_ONLY_HTML,
        status_code=200,
        final_url="https://javdb.com/v/AbC456",
    )
    assert res.state == JavdbPageState.NO_ONLINE_SOURCE
    assert res.state != JavdbPageState.OK
    assert res.has_full_stream is False
    assert res.has_preview_only is True
    assert any(c.kind == "preview" and c.url == "https://cdn.example/preview/a.mp4" for c in res.streams)
    assert not any(c.kind == "full" for c in res.streams)
    if res.item is not None:
        assert all(rt.source_id != "javdb_full" for rt in res.item.routes)


@pytest.mark.parametrize("html_text", [_DETAIL_VIP_TW_HTML, _DETAIL_VIP_CN_HTML])
def test_parse_detail_html_vip_locked_returns_permission_denied(html_text):
    from cozone.core.javdb_models import JavdbPageState
    from cozone.core.javdb_streams import parse_detail_html

    res = parse_detail_html(html_text, status_code=200, final_url="https://javdb.com/v/Vip01")
    assert res.state == JavdbPageState.PERMISSION_DENIED
    assert res.has_full_stream is False


def test_parse_detail_html_rejects_insecure_http_and_private_ip_streams():
    from cozone.core.javdb_models import JavdbPageState
    from cozone.core.javdb_streams import parse_detail_html

    res = parse_detail_html(
        _DETAIL_UNSAFE_URLS_HTML,
        status_code=200,
        final_url="https://javdb.com/v/Sec01",
    )
    assert res.state == JavdbPageState.NO_ONLINE_SOURCE
    assert res.has_full_stream is False
    assert len(res.streams) == 0
    if res.item is not None:
        assert len(res.item.routes) == 0


def test_parse_detail_html_propagates_region_blocked_and_unauthenticated():
    from cozone.core.javdb_models import JavdbPageState
    from cozone.core.javdb_streams import parse_detail_html

    geo = parse_detail_html(_GEO_BLOCK_EN_HTML, status_code=200, final_url="https://javdb.com/v/AbC12")
    assert geo.state == JavdbPageState.REGION_BLOCKED
    assert geo.has_full_stream is False
    assert len(geo.streams) == 0

    login = parse_detail_html(_LOGIN_FORM_HTML, status_code=200, final_url="https://javdb.com/login?locale=en")
    assert login.state == JavdbPageState.UNAUTHENTICATED
    assert login.has_full_stream is False
    assert len(login.streams) == 0


def test_merge_dynamic_stream_url_promotes_full_and_rejects_unsafe():
    from cozone.core.javdb_models import JavdbPageState
    from cozone.core.javdb_streams import merge_dynamic_stream_url, parse_detail_html

    preview_detail = parse_detail_html(
        _DETAIL_PREVIEW_ONLY_HTML,
        status_code=200,
        final_url="https://javdb.com/v/AbC456",
    )
    assert preview_detail.state == JavdbPageState.NO_ONLINE_SOURCE
    assert preview_detail.has_full_stream is False
    assert preview_detail.has_preview_only is True

    # Adding another preview stream must NEVER falsely promote to OK / has_full_stream.
    still_preview = merge_dynamic_stream_url(
        preview_detail,
        "https://cdn.example/preview/alt_trailer.mp4",
        is_preview=True,
    )
    assert still_preview.has_full_stream is False
    assert still_preview.has_preview_only is True
    assert still_preview.state != JavdbPageState.OK

    # Promoting a valid HTTPS public full .m3u8 transitions state to OK + has_full_stream=True.
    promoted = merge_dynamic_stream_url(
        preview_detail,
        "https://cdn.example/live/full_stream.m3u8",
        is_preview=False,
    )
    assert promoted.state == JavdbPageState.OK
    assert promoted.has_full_stream is True
    assert promoted.has_preview_only is False
    assert promoted.item is not None
    assert promoted.item.routes[0].source_id == "javdb_full"
    assert promoted.item.routes[0].episodes[0].url == "https://cdn.example/live/full_stream.m3u8"
    assert any(rt.source_id == "javdb_preview" for rt in promoted.item.routes)

    # Works even when starting from detail=None with a fallback_item.
    fallback = CinemaItem(
        key="javdb:AbC456",
        title="ABC-456 Fallback",
        source_id="javdb",
        source_name="JavDB",
        detail_url="https://javdb.com/v/AbC456",
    )
    from_none = merge_dynamic_stream_url(
        None,
        "https://cdn.example/live/master.m3u8",
        is_preview=False,
        fallback_item=fallback,
    )
    assert from_none.state == JavdbPageState.OK
    assert from_none.has_full_stream is True
    assert from_none.item is not None
    assert from_none.item.routes[0].source_id == "javdb_full"

    # Unsafe non-HTTPS / private / loopback URLs must be rejected without promoting state.
    for bad_url in (
        "http://cdn.example/stream/full.m3u8",
        "https://127.0.0.1/a.m3u8",
        "https://192.168.0.10/a.m3u8",
        "https://10.0.0.1/a.m3u8",
        "https://localhost/a.m3u8",
        "file:///C:/Windows/win.ini",
    ):
        rejected = merge_dynamic_stream_url(preview_detail, bad_url, is_preview=False)
        assert rejected.has_full_stream is False, bad_url
        assert rejected.state != JavdbPageState.OK, bad_url
        assert all(c.url != bad_url for c in rejected.streams), bad_url


def test_build_stream_headers_scopes_cookie_strictly_to_official_site():
    from cozone.core.javdb_session import JavdbSessionStore
    from cozone.core.javdb_streams import build_stream_headers

    store = JavdbSessionStore()
    store.set_cookie("_jdb_session", "fixture_session_token_value", domain="javdb.com")

    referer = "https://javdb.com/v/AbC12"

    # Official site hosts receive Cookie + Referer + User-Agent.
    for official_url in (
        "https://javdb.com/stream/master.m3u8",
        "https://www.javdb.com/stream/master.m3u8",
    ):
        hdrs = build_stream_headers(store, official_url, referer=referer)
        cookie_val = _header_ci(hdrs, "Cookie")
        assert cookie_val is not None and "_jdb_session=fixture_session_token_value" in cookie_val
        assert _header_ci(hdrs, "Referer") == referer
        assert bool(_header_ci(hdrs, "User-Agent"))

    # Third-party CDN and lookalike hosts must NEVER receive Cookie, while keeping Referer & User-Agent.
    for third_party_url in (
        "https://cdn.example/stream/full.m3u8",
        "https://c0.jdbstatic.com/stream/full.m3u8",
        "https://javdb.com.evil.example/stream/full.m3u8",
    ):
        hdrs = build_stream_headers(store, third_party_url, referer=referer)
        assert _header_ci(hdrs, "Cookie") is None, third_party_url
        assert _header_ci(hdrs, "Referer") == referer, third_party_url
        assert bool(_header_ci(hdrs, "User-Agent")), third_party_url


@pytest.mark.parametrize(
    ("error_text", "expected_attr"),
    [
        ("HTTP 422 Unprocessable Entity", "UNSUPPORTED_DRM_OR_CODEC"),
        ("Widevine CDM license acquisition failed", "UNSUPPORTED_DRM_OR_CODEC"),
        ("FairPlay Streaming certificate missing", "UNSUPPORTED_DRM_OR_CODEC"),
        ("PlayReady DRM protected content cannot be played", "UNSUPPORTED_DRM_OR_CODEC"),
        ("Unsupported video codec hvc1 / decoder error", "UNSUPPORTED_DRM_OR_CODEC"),
        ("HTTP 401 Unauthorized", "SESSION_EXPIRED"),
        ("Server returned 401 session expired", "SESSION_EXPIRED"),
        ("HTTP 403 Forbidden", "PERMISSION_DENIED"),
        ("Connection timed out waiting for segment", "NETWORK_ERROR"),
        ("Read timeout while fetching playlist", "NETWORK_ERROR"),
    ],
)
def test_classify_playback_error_mappings(error_text, expected_attr):
    from cozone.core.javdb_models import JavdbPageState
    from cozone.core.javdb_streams import classify_playback_error

    expected = getattr(JavdbPageState, expected_attr)
    got = _extract_state(classify_playback_error(error_text))
    assert got == expected
