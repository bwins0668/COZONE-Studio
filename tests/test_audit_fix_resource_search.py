"""Regression tests for Track 1 audit fixes (Resource Search & BT Pipeline)."""
from __future__ import annotations

import base64
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QItemSelectionModel, QObject, Signal
from PySide6.QtWidgets import QApplication

from cozone.core import bt_policy
from cozone.core import resource_parsers as P
from cozone.core import resource_transport as T
from cozone.core.resource_models import (
    DEFAULT_SLOW_KIB,
    FetchResponse,
    ResourceHit,
    ResourceSource,
)
from cozone.core.settings import Settings
from cozone.core.torrent_meta import bencode, parse_magnet
from cozone.engines import bt_engine as BE
from cozone.engines import bt_session as BS
from cozone.gui import bt_notice
from cozone.gui import resource_search_controller as C
from cozone.gui.mw_resource_search import ResourceSearchMixin
from cozone.gui.resource_search_dialog import ResourceSearchWidget

H1 = "0123456789abcdef0123456789abcdef01234567"
H2 = "abcdef0123456789abcdef0123456789abcdef01"
H3 = "fedcba9876543210fedcba9876543210fedcba98"
B32_H1 = base64.b32encode(bytes.fromhex(H1)).decode("ascii")
BTMH_1 = "1220" + "1234567890abcdef" * 4

SOURCE = ResourceSource(
    "audit-src",
    "Audit Source",
    "https://search.example/search?q={keyword}&page={page}",
    division="<h2>",
    next_page="下一页",
)


@pytest.fixture(scope="module")
def app():
    instance = QApplication.instance() or QApplication([])
    yield instance
    QApplication.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


@pytest.fixture(autouse=True)
def _restore_bt_gate():
    yield
    bt_policy.override_bt_enabled(None)


def _pump(predicate=lambda: True, timeout=5.0):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        QApplication.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        if predicate():
            return True
        time.sleep(0.005)
    return bool(predicate())


@contextmanager
def _http_server(routes):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def do_GET(self):
            seen.append((self.path, dict(self.headers)))
            try:
                routes(self)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}", seen
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(3)


def _reply(handler, status=200, body=b"ok", headers=()):
    handler.send_response(status)
    handler.send_header("Content-Length", str(len(body)))
    for key, value in headers:
        handler.send_header(key, value)
    handler.end_headers()
    handler.wfile.write(body)


# ======================================================================
# 1. Parser: false-positive anti-bot blocking & expanded magnet extraction
# ======================================================================
@pytest.mark.parametrize(
    "wrapper_open,wrapper_close",
    [
        ("<nav>", "</nav>"),
        ("<header>", "</header>"),
        ("<footer>", "</footer>"),
        ("<aside>", "</aside>"),
        ("<template>", "</template>"),
        ("<noscript>", "</noscript>"),
        ("<script>", "</script>"),
        ("<style>", "</style>"),
    ],
)
def test_boilerplate_login_forms_do_not_block_search_or_detail(wrapper_open, wrapper_close):
    login_chrome = f'{wrapper_open}<form action="/login" class="login-box"><input type="password"></form>{wrapper_close}'
    search_html = (
        f"<html><body>{login_chrome}"
        f'<h2><a href="/detail/1">Ubuntu 24.04 ISO</a></h2>'
        f'<a href="magnet:?xt=urn:btih:{H1}">磁力</a></body></html>'
    )
    page = P.parse_page(SOURCE, search_html, url="https://search.example/search")
    assert not page.error and len(page.hits) == 1
    assert page.hits[0].title == "Ubuntu 24.04 ISO" and page.hits[0].info_hash == H1

    detail_html = f"<html><body>{login_chrome}<h1>Ubuntu 24.04 ISO</h1><p>No magnet yet</p></body></html>"
    detail = P.parse_detail(SOURCE, detail_html, url="https://search.example/detail/1")
    assert len(detail) == 1 and detail[0].title == "Ubuntu 24.04 ISO" and not detail[0].downloadable


def test_article_header_preserves_title_extraction():
    src = ResourceSource("art", "Art", "https://search.example/s?q={keyword}", division="<article>")
    html = (
        f'<html><header><form action="/login"><input type="password"></form></header>'
        f'<article><header><h2>Debian ISO</h2></header>'
        f'<a href="magnet:?xt=urn:btih:{H1}">Magnet</a></article></html>'
    )
    page = P.parse_page(src, html, url="https://search.example/s")
    assert not page.error and len(page.hits) == 1
    assert page.hits[0].title == "Debian ISO" and page.hits[0].info_hash == H1


def test_soft_login_allows_valid_results_but_blocks_login_wall_and_hard_challenges():
    # Soft login modal in body + valid search result -> NOT blocked
    search_with_modal = (
        '<html><body><div class="login-modal"><form action="/signin"><input type="password"></form></div>'
        f'<h2><a href="/detail/1">Fedora ISO</a></h2><a href="magnet:?xt=urn:btih:{H1}">Magnet</a></body></html>'
    )
    page = P.parse_page(SOURCE, search_with_modal, url="https://search.example/search")
    assert not page.error and len(page.hits) == 1 and page.hits[0].info_hash == H1

    # Soft login modal in body + valid detail magnet -> NOT blocked
    detail_with_modal = (
        '<html><body><div id="user-login"><input type="password"></div>'
        f'<h1>Fedora ISO</h1><a href="magnet:?xt=urn:btih:{H1}">Magnet</a></body></html>'
    )
    detail = P.parse_detail(SOURCE, detail_with_modal, url="https://search.example/detail/1")
    assert len(detail) == 1 and detail[0].info_hash == H1

    # Soft login wall with zero results / zero magnets -> BLOCKED
    login_wall = '<html><body><h1>请先登录</h1><form action="/login"><input type="password"></form></body></html>'
    assert P.parse_page(SOURCE, login_wall, url="https://search.example/search").error
    assert P.parse_detail(SOURCE, login_wall, url="https://search.example/detail/1") == ()

    # Hard challenges ALWAYS block even if results/magnets appear
    for challenge in (
        '<div class="cf-turnstile"></div>',
        '<div id="cloudflare-challenge"></div>',
        '<iframe src="https://challenges.example/hcaptcha"></iframe>',
        '<div class="g-recaptcha"></div>',
    ):
        blocked_search = f'<html><body>{challenge}<h2><a href="/d/1">Item</a></h2><a href="magnet:?xt=urn:btih:{H1}">m</a></body></html>'
        assert P.parse_page(SOURCE, blocked_search, url="https://search.example/search").error
        blocked_detail = f'<html><body>{challenge}<h1>Item</h1><a href="magnet:?xt=urn:btih:{H1}">m</a></body></html>'
        assert P.parse_detail(SOURCE, blocked_detail, url="https://search.example/detail/1") == ()


def test_expanded_magnet_extraction_inputs_textarea_attrs_plaintext_base32_and_btmh():
    # 1. <input value="magnet:...">
    detail_input = f'<h1>Input Magnet</h1><input type="text" value="magnet:?xt=urn:btih:{H1}&amp;dn=InputTest">'
    hits = P.parse_detail(SOURCE, detail_input, url="https://search.example/detail/1")
    assert len(hits) == 1 and hits[0].info_hash == H1

    # 2. <textarea>magnet:...</textarea>
    detail_textarea = f"<h1>Textarea Magnet</h1><textarea>magnet:?xt=urn:btih:{H2}</textarea>"
    hits = P.parse_detail(SOURCE, detail_textarea, url="https://search.example/detail/2")
    assert len(hits) == 1 and hits[0].info_hash == H2

    # 3. data-* clipboard/magnet/url/link/href attributes
    for attr in ("data-clipboard-text", "data-magnet", "data-url", "data-link", "data-href"):
        html = f'<h1>Attr {attr}</h1><button {attr}="magnet:?xt=urn:btih:{H1}">Copy</button>'
        hits = P.parse_detail(SOURCE, html, url="https://search.example/detail/attr")
        assert len(hits) == 1 and hits[0].info_hash == H1, attr

    # 4. Plain text nodes: 40-hex, 32-char Base32, and v2 btmh
    plain_html = (
        f"<h1>Plain Magnets</h1>"
        f"<p>线路一：magnet:?xt=urn:btih:{B32_H1}，请复制</p>"
        f"<p>线路二：magnet:?xt=urn:btmh:{BTMH_1}&amp;dn=V2Item</p>"
    )
    hits = P.parse_detail(SOURCE, plain_html, url="https://search.example/detail/plain")
    assert {h.info_hash for h in hits} == {H1, "m" + BTMH_1[4:]}

    # 5. Base32 hash in data-hash and Hash: label, plus search page extraction from input/data-clipboard-text
    b32_label = f"<h1>Base32 Label</h1><p>Info Hash: {B32_H1}</p>"
    hits = P.parse_detail(SOURCE, b32_label, url="https://search.example/detail/b32")
    assert len(hits) == 1 and hits[0].info_hash == H1

    search_html = (
        f'<h2><a href="/d/1">Card One</a></h2><button data-clipboard-text="magnet:?xt=urn:btih:{B32_H1}">Copy</button>'
        f'<h2><a href="/d/2">Card Two</a></h2><input value="magnet:?xt=urn:btih:{H2}">'
        f'<h2><a href="/d/3">Card Three</a></h2><p>磁力：magnet:?xt=urn:btih:{H3}</p>'
    )
    page = P.parse_page(SOURCE, search_html, url="https://search.example/search")
    assert not page.error and [h.info_hash for h in page.hits] == [H1, H2, H3]

    # 6. Excluded boilerplate magnets must still be ignored
    excluded_html = (
        f'<h1>Clean Title</h1><nav><input value="magnet:?xt=urn:btih:{H3}"></nav>'
        f'<div class="related"><textarea>magnet:?xt=urn:btih:{H2}</textarea></div>'
        f'<script>var x = "magnet:?xt=urn:btih:{H1}";</script>'
    )
    hits = P.parse_detail(SOURCE, excluded_html, url="https://search.example/detail/clean")
    assert len(hits) == 1 and not hits[0].downloadable


def test_parse_detail_url_infohash_fallback_only_when_safe():
    # Detail URL contains 40-hex hash
    hits = P.parse_detail(SOURCE, "<h1>Hash In Path</h1><p>Size 1.2 GiB</p>", url=f"https://search.example/hash/{H1}.html")
    assert len(hits) == 1 and hits[0].info_hash == H1

    # Canonical link contains 40-hex hash
    canonical_html = f'<head><link rel="canonical" href="https://search.example/torrent/{H2}"></head><h1>Canonical Hash</h1>'
    hits = P.parse_detail(SOURCE, canonical_html, url="https://search.example/detail/999")
    assert len(hits) == 1 and hits[0].info_hash == H2

    # Blocked or empty page must NOT synthesize hash from URL
    assert P.parse_detail(SOURCE, '<form action="/login"><input type="password"></form><h1>Login</h1>',
                          url=f"https://search.example/hash/{H1}.html") == ()
    assert P.parse_detail(SOURCE, '<div class="cf-turnstile"></div><h1>Check</h1>',
                          url=f"https://search.example/hash/{H1}.html") == ()
    assert P.parse_detail(SOURCE, "<div></div>", url=f"https://search.example/hash/{H1}.html") == ()


# ======================================================================
# 2. Transport: origin canonicalization, Brotli, Accept-Encoding, UA
# ======================================================================
def test_origin_allowed_same_site_upgrade_and_www_canonicalization():
    # http -> https upgrade + bare <-> www.
    assert T.origin_allowed("https://example.com/a", ("http://example.com",))
    assert T.origin_allowed("http://www.example.com/a", ("http://example.com",))
    assert T.origin_allowed("https://www.example.com/a", ("http://example.com",))
    assert T.origin_allowed("https://example.com/a", ("https://www.example.com",))
    assert T.origin_allowed("https://www.example.com/a", ("https://example.com",))

    # HTTPS -> HTTP downgrade MUST be refused
    assert not T.origin_allowed("http://example.com/a", ("https://example.com",))
    assert not T.origin_allowed("http://www.example.com/a", ("https://example.com",))
    assert not T.origin_allowed("http://example.com/a", ("https://www.example.com",))

    # Cross-domain / subdomain / IP / port mismatch MUST be refused
    assert not T.origin_allowed("https://blocked.example.invalid/", ("https://example.com",))
    assert not T.origin_allowed("https://sub.example.com/", ("https://example.com",))
    assert not T.origin_allowed("https://www.www.example.com/", ("https://example.com",))
    assert not T.origin_allowed("http://www.127.0.0.1/", ("http://127.0.0.1",))
    assert not T.origin_allowed("https://example.com/", ("http://example.com:8080",))
    assert not T.origin_allowed("http://example.com:9/", ("http://example.com",))


def test_controller_request_source_origin_policy():
    http_source = ResourceSource("s1", "HTTP Source", "http://site.example/search?q={keyword}")
    seen_origins = []

    def ok_fetch(url, **kwargs):
        seen_origins.append((url, kwargs["allowed_origins"]))
        return FetchResponse("https://www.site.example/detail/1", 200, b"ok")

    resp = C._request_source(
        http_source,
        "https://www.site.example/detail/1",
        ok_fetch,
        None,
        lambda: False,
        time.monotonic() + 5,
    )
    assert resp.status == 200
    assert seen_origins == [("https://www.site.example/detail/1", ("http://site.example",))]

    # HTTPS source refuses HTTP downgrade and foreign origin
    https_source = ResourceSource("s2", "HTTPS Source", "https://site.example/search?q={keyword}")
    with pytest.raises(T.ResourceFetchError):
        C._request_source(https_source, "http://site.example/detail/1", ok_fetch, None, lambda: False, time.monotonic() + 5)
    with pytest.raises(T.ResourceFetchError):
        C._request_source(https_source, "https://blocked.example.invalid/detail/1", ok_fetch, None, lambda: False, time.monotonic() + 5)


def test_transport_ua_accept_encoding_and_brotli_decoding(monkeypatch):
    # Without brotli: Accept-Encoding excludes br, UA is realistic browser, br response rejected
    monkeypatch.setattr(T, "_brotli_module", lambda: None)
    with _http_server(lambda h: _reply(h, body=b"hello")) as (url, seen):
        resp = T._fetch_in_process(url, allow_loopback=True)
        assert resp.body == b"hello"
        req_headers = {k.lower(): v for k, v in seen[0][1].items()}
        assert "Mozilla/5.0" in req_headers["user-agent"] and "ResourceSearch" not in req_headers["user-agent"]
        assert req_headers["accept-encoding"] == "gzip, deflate"

    with _http_server(lambda h: _reply(h, body=b"BR:hello", headers=(("Content-Encoding", "br"),))) as (url, _):
        with pytest.raises(T.ResourceFetchError, match="不受支持"):
            T._fetch_in_process(url, allow_loopback=True)

    # With a brotli-compatible module: Accept-Encoding advertises br and _body decodes + enforces bounds
    class FakeBrotliError(Exception):
        pass

    class FakeDecompressor:
        def __init__(self):
            self._finished = False
            self._can_more = True

        def process(self, data, output_buffer_limit=None):
            if data == b"BAD":
                raise FakeBrotliError("corrupt")
            if data == b"TRUNC":
                self._finished = False
                return b"part"
            if data == b"BOMB":
                self._can_more = False
                return b"x" * ((output_buffer_limit or 10) + 1)
            self._finished = True
            return data[3:] if data.startswith(b"BR:") else data

        def can_accept_more_data(self):
            return self._can_more

        def is_finished(self):
            return self._finished

    fake_br = SimpleNamespace(Decompressor=FakeDecompressor, error=FakeBrotliError)
    monkeypatch.setattr(T, "_brotli_module", lambda: fake_br)

    with _http_server(lambda h: _reply(h, body=b"BR:decoded-ok", headers=(("Content-Encoding", "br"),))) as (url, seen):
        resp = T._fetch_in_process(url, allow_loopback=True)
        assert resp.body == b"decoded-ok"
        assert {k.lower(): v for k, v in seen[0][1].items()}["accept-encoding"] == "gzip, deflate, br"

    for bad_body in (b"BAD", b"TRUNC", b"BOMB"):
        with _http_server(lambda h, b=bad_body: _reply(h, body=b, headers=(("Content-Encoding", "br"),))) as (url, _):
            with pytest.raises(T.ResourceFetchError):
                T._fetch_in_process(url, allow_loopback=True)


# ======================================================================
# 3. GUI UX: external handoff, BT toggle, button enable, full-speed, batch, notice
# ======================================================================
class _DummyStore:
    def sources(self):
        return (SOURCE,)


class _DummyController(QObject):
    changed = Signal(object)
    page_ready = Signal(object)
    finished = Signal()

    def __init__(self, hits=()):
        super().__init__()
        self.sources = (SOURCE,)
        self.hits = tuple(hits)
        self.state = "finished"
        self.generation = 1
        self.detail_results = {}
        self.detail_errors = {}

    def resolve_source_links(self, keys):
        self.generation += 1
        return self.generation

    def close(self):
        self.state = "closed"

    def shutdown(self, timeout_ms=0):
        self.close()
        return True


def _select_rows(widget, rows):
    sm = widget.table.selectionModel()
    sm.clearSelection()
    for row in rows:
        idx = widget.model.index(row, 0)
        sm.select(idx, QItemSelectionModel.Select | QItemSelectionModel.Rows)
        sm.setCurrentIndex(idx, QItemSelectionModel.NoUpdate)
    _pump()


def test_external_bt_handoff_available_even_when_builtin_bt_disabled(app):
    bt_policy.override_bt_enabled(False)
    hit_ok = ResourceHit(SOURCE.id, "Ubuntu ISO", magnet=f"magnet:?xt=urn:btih:{H1}")
    hit_no_mag = ResourceHit(SOURCE.id, "Detail Only", detail_url="https://search.example/detail/2")
    ctrl = _DummyController((hit_ok, hit_no_mag))
    widget = ResourceSearchWidget(store=_DummyStore(), controller=ctrl)
    try:
        assert widget.download_queue_button is None
        opened = []
        widget.external_open_selected.connect(opened.append)

        _select_rows(widget, (0,))
        menu = widget.build_context_menu()
        try:
            texts = [a.text() for a in menu.actions()]
            assert "用外部 BT 客户端打开" in texts
            assert not any(any(w in t for w in ("下载", "限速", "种子")) for t in texts)
            ext_ctx = next(a for a in menu.actions() if a.text() == "用外部 BT 客户端打开")
            assert ext_ctx.isEnabled()
            assert widget.external_open_action.isEnabled()
            ext_ctx.trigger()
            assert len(opened) == 1 and opened[0].magnet == hit_ok.magnet and opened[0].title == hit_ok.title
            widget.external_open_action.trigger()
            assert len(opened) == 2 and opened[1].magnet == hit_ok.magnet
        finally:
            menu.deleteLater()

        # Non-downloadable row disables external open
        _select_rows(widget, (1,))
        assert not widget.external_open_action.isEnabled()
    finally:
        widget.shutdown()
        widget.deleteLater()
        _pump()


def test_download_queue_button_state_and_builtin_bt_toggle_persistence(app, fresh_appdata):
    bt_policy.override_bt_enabled(None)
    s = Settings()
    s.bt_enabled = True
    s.save()

    hit_ok = ResourceHit(SOURCE.id, "Ready", magnet=f"magnet:?xt=urn:btih:{H1}")
    hit_detail = ResourceHit(SOURCE.id, "Pending", detail_url="https://search.example/detail/2")
    hit_bare = ResourceHit(SOURCE.id, "Unusable")
    ctrl = _DummyController((hit_ok, hit_detail, hit_bare))
    widget = ResourceSearchWidget(store=_DummyStore(), controller=ctrl)
    try:
        assert widget.download_queue_button is not None
        assert not widget.download_queue_button.isEnabled()  # nothing selected

        _select_rows(widget, (2,))
        assert not widget.download_queue_button.isEnabled()  # neither magnet nor detail_url

        _select_rows(widget, (1,))
        assert widget.download_queue_button.isEnabled()  # has detail_url

        _select_rows(widget, (0,))
        assert widget.download_queue_button.isEnabled()  # has magnet

        # Fault disables download_queue_button
        ctrl.state = "fault"
        widget._update_actions()
        assert not widget.download_queue_button.isEnabled()
        ctrl.state = "finished"
        widget._update_actions()
        assert widget.download_queue_button.isEnabled()

        # Toggle built-in BT off via more_menu action -> persists to settings.json and hides button
        assert widget.bt_toggle_action.isCheckable() and widget.bt_toggle_action.isChecked()
        widget.bt_toggle_action.trigger()
        assert not widget.bt_toggle_action.isChecked()
        assert Settings.load().bt_enabled is False
        assert bt_policy.bt_enabled() is False
        assert widget.download_queue_button.isHidden()

        # Toggle built-in BT back on -> persists True and restores button
        widget.bt_toggle_action.trigger()
        assert widget.bt_toggle_action.isChecked()
        assert Settings.load().bt_enabled is True
        assert bt_policy.bt_enabled() is True
        assert not widget.download_queue_button.isHidden()
        assert widget.download_queue_button.isEnabled()
    finally:
        widget.shutdown()
        widget.deleteLater()
        _pump()


def test_context_menu_full_speed_and_slow_speed_options_and_default_cap(app):
    bt_policy.override_bt_enabled(True)
    hit = ResourceHit(SOURCE.id, "Release", magnet=f"magnet:?xt=urn:btih:{H1}")
    ctrl = _DummyController((hit,))
    widget = ResourceSearchWidget(store=_DummyStore(), controller=ctrl)
    try:
        emitted = []
        widget.download_requested.connect(lambda hits, cap: emitted.append((hits, cap)))
        _select_rows(widget, (0,))

        menu = widget.build_context_menu()
        try:
            full = next(a for a in menu.actions() if "不限速" in a.text())
            slow = next(a for a in menu.actions() if "限速下载" in a.text())
            assert full.isEnabled() and slow.isEnabled()
            full.trigger()
            slow.trigger()
        finally:
            menu.deleteLater()

        # Direct call and simulated Qt button clicked(False) keep DEFAULT_SLOW_KIB
        widget.queue_selected()
        widget.download_queue_button.click()
        assert [cap for _, cap in emitted] == [0, DEFAULT_SLOW_KIB, DEFAULT_SLOW_KIB, DEFAULT_SLOW_KIB]
    finally:
        widget.shutdown()
        widget.deleteLater()
        _pump()


def test_batch_download_enqueues_valid_items_on_partial_detail_failure(app):
    bt_policy.override_bt_enabled(True)
    ready_hit = ResourceHit(SOURCE.id, "Already Ready", magnet=f"magnet:?xt=urn:btih:{H1}")
    ok_detail = ResourceHit(SOURCE.id, "Detail OK", detail_url="https://search.example/detail/ok")
    bad_detail = ResourceHit(SOURCE.id, "Detail Fail", detail_url="https://search.example/detail/bad")
    ctrl = _DummyController((ready_hit, ok_detail, bad_detail))
    widget = ResourceSearchWidget(store=_DummyStore(), controller=ctrl)
    try:
        emitted = []
        widget.download_requested.connect(lambda hits, cap: emitted.append((hits, cap)))
        _select_rows(widget, (0, 1, 2))
        widget.queue_selected(cap_kib=0)
        assert widget._pending_details is not None and widget._download_intent is not None

        # Simulate detail completion: ok_detail resolved to H2, bad_detail failed
        resolved_ok = ResourceHit(
            SOURCE.id,
            "Detail OK",
            magnet=f"magnet:?xt=urn:btih:{H2}",
            detail_url=ok_detail.detail_url,
            origin_keys=(ok_detail.key,),
        )
        ctrl.hits = (ready_hit, resolved_ok, bad_detail)
        widget._generation = ctrl.generation
        widget.model.set_hits(ctrl.hits)
        intent = widget._pending_details
        widget._consume_details(
            intent,
            {ok_detail.key: (resolved_ok,)},
            {bad_detail.key: "详情页超时"},
        )
        assert len(emitted) == 1
        enqueued_hits, cap = emitted[0]
        assert cap == 0
        assert {h.info_hash for h in enqueued_hits} == {H1, H2}
        assert "Detail Fail" in widget.status.text() and "详情页超时" in widget.status.text()

        # When ALL selected items fail detail resolution, nothing is emitted
        emitted.clear()
        _select_rows(widget, (2,))
        widget.queue_selected(cap_kib=0)
        widget._generation = ctrl.generation
        widget._consume_details(widget._pending_details, {}, {bad_detail.key: "详情页超时"})
        assert emitted == [] and "下载未开始" in widget.status.text()
    finally:
        widget.shutdown()
        widget.deleteLater()
        _pump()


def test_bt_notice_and_mw_resource_search_do_not_reference_removed_bt_settings_tab(app, fresh_appdata, monkeypatch):
    assert "设置 → BT 下载" not in bt_notice.FOOT
    s = Settings()
    dlg = bt_notice.BtNoticeDialog(s)
    try:
        assert dlg.btn_settings.isHidden()
        assert not any(b.isDefault() or b.autoDefault() for b in (dlg.btn_go, dlg.btn_settings, dlg.btn_cancel))
    finally:
        dlg.deleteLater()
        _pump()

    bt_policy.override_bt_enabled(True)
    monkeypatch.setattr(bt_notice, "need_notice", lambda _s: True)
    monkeypatch.setattr(bt_notice, "ask_notice", lambda _w, _s: bt_notice.SETTINGS)
    notices = []
    owner = SimpleNamespace(
        s=s,
        _quitting=False,
        notify=lambda text, **kw: notices.append(text),
    )
    hit = ResourceHit(SOURCE.id, "Test", magnet=f"magnet:?xt=urn:btih:{H1}")
    ResourceSearchMixin._resource_search_download(owner, (hit,), cap_kib=0)
    assert notices and all("设置 → BT 下载" not in msg for msg in notices)


# ======================================================================
# 4. Private torrent magnet tracker leak
# ======================================================================
def test_private_magnet_strips_injected_public_trackers_on_metadata(fresh_appdata, og_tmp, monkeypatch):
    bt_policy.override_bt_enabled(True)
    monkeypatch.setattr(bt_policy, "require_bt_available", lambda: None)
    s = Settings()
    s.bt_extra_trackers = True
    s.save()

    private_tracker = "https://private-pt.example/announce?passkey=secret"
    session = BS.BtSession(None, None, BS.options({}), loopback=False)
    atp = SimpleNamespace(trackers=[private_tracker], ti=None, flags=0)
    session._extra_trackers(atp)
    assert private_tracker in atp.trackers
    assert set(BS.PUBLIC_TRACKERS) <= set(atp.trackers)
    assert session._injected_trackers == set(BS.PUBLIC_TRACKERS)

    # Build a minimal valid BEP 27 private torrent info dict
    info_dict = {
        b"name": b"private.bin",
        b"piece length": 16384,
        b"length": 16,
        b"pieces": b"\x11" * 20,
        b"private": 1,
    }
    info_bytes = bencode(info_dict)
    import hashlib
    ident = hashlib.sha1(info_bytes).hexdigest()

    class FakeFileStorage:
        flag_pad_file = 1

        def num_files(self):
            return 1

        def file_flags(self, idx):
            return 0

        def file_size(self, idx):
            return 16

        def file_path(self, idx):
            return "private.bin"

    class FakeTorrentInfo:
        def __init__(self, priv):
            self._priv = priv

        def priv(self):
            return self._priv

        def trackers(self):
            return []

        def info_section(self):
            return info_bytes

        def files(self):
            return FakeFileStorage()

    class FakeHandle:
        def __init__(self, ti, initial_trackers):
            self._ti = ti
            self._trackers = [{"url": u, "tier": 0} for u in initial_trackers]
            self.replaced = []

        def torrent_file(self):
            return self._ti

        def trackers(self):
            return list(self._trackers)

        def replace_trackers(self, entries):
            self._trackers = list(entries)
            self.replaced.append(list(entries))

        def rename_file(self, j, p):
            pass

        def prioritize_files(self, prios):
            pass

        def get_file_priorities(self):
            return [4]

    logs = []
    fake_em = SimpleNamespace(log=lambda text, level="info": logs.append((level, text)))
    spec_magnet = f"magnet:?xt=urn:btih:{ident}&tr=https%3A%2F%2Fprivate-pt.example%2Fannounce%3Fpasskey%3Dsecret"

    # Case A: private torrent metadata arrives -> injected PUBLIC_TRACKERS are stripped, private tracker stays
    run = object.__new__(BE._Run)
    run.ident = ident
    run.magnet = parse_magnet(spec_magnet)
    run.root = str(og_tmp / "bt_root")
    run.incomplete = str(og_tmp / "bt_root" / ".incomplete" / ident[:16])
    run.reserve = 0
    run.selection = None
    run.name = "private.bin"
    run.info = None
    run.map = {}
    run.layout = None
    run.wanted = []
    run.fetch = []
    run.metadata_upload_mode = False
    run.em = fake_em
    run.session = session
    run.handle = FakeHandle(FakeTorrentInfo(priv=True), atp.trackers)

    run.on_metadata()
    remaining_urls = [entry["url"] for entry in run.handle.trackers()]
    assert remaining_urls == [private_tracker]
    assert run.handle.replaced and not (set(remaining_urls) & set(BS.PUBLIC_TRACKERS))

    # Case B: public torrent metadata arrives -> PUBLIC_TRACKERS are kept intact
    pub_info_dict = dict(info_dict)
    del pub_info_dict[b"private"]
    pub_info_bytes = bencode(pub_info_dict)
    pub_ident = hashlib.sha1(pub_info_bytes).hexdigest()

    pub_ti = FakeTorrentInfo(priv=False)
    pub_ti.info_section = lambda: pub_info_bytes
    pub_run = object.__new__(BE._Run)
    pub_run.ident = pub_ident
    pub_run.magnet = parse_magnet(f"magnet:?xt=urn:btih:{pub_ident}")
    pub_run.root = str(og_tmp / "bt_root_pub")
    pub_run.incomplete = str(og_tmp / "bt_root_pub" / ".incomplete" / pub_ident[:16])
    pub_run.reserve = 0
    pub_run.selection = None
    pub_run.name = "private.bin"
    pub_run.info = None
    pub_run.map = {}
    pub_run.layout = None
    pub_run.wanted = []
    pub_run.fetch = []
    pub_run.metadata_upload_mode = False
    pub_run.em = fake_em
    pub_run.session = session
    pub_run.handle = FakeHandle(pub_ti, atp.trackers)

    pub_run.on_metadata()
    assert not pub_run.handle.replaced
    assert set(BS.PUBLIC_TRACKERS) <= {entry["url"] for entry in pub_run.handle.trackers()}
