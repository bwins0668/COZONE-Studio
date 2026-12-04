"""Synthetic protocol regressions; real Shuge network evidence is separate."""
from dataclasses import replace
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from cozone.core.aggregation_models import CatalogItem
from cozone.core.collection_admission import create_collection_spec
from cozone.core.media_transport import MediaCancelled
from cozone.core.ebook_validation import MAX_FILE_BYTES
from cozone.core.shuge_provider import MAX_BODY, ShugeProvider

PAGE = "https://www.shuge.org/view/fixture-poem/"
SHORT = "https://s.shuge.org/fixture"
PDF = b"%PDF-1.5\npublic probe bytes"


def item():
    return CatalogItem("shuge", "42", "ebooks", "公开古籍", language="zh", source_url=PAGE)


def post(*, number=42, link=PAGE, download=SHORT, content=None):
    return {"id": number, "link": link, "content": {"rendered": content if content is not None else (
        '<p>公开作品</p><a href="https://creativecommons.org/licenses/by/4.0/deed.zh">CC BY 4.0</a>'
        f'<a href="{download}">下载链接</a>')}}


class Fetch:
    def __init__(self, *, results=None, post_value=None, choice=None, headers=None, after=None):
        self.results = results if results is not None else [dict(id=42, title="<b>公开古籍</b>",
            url=PAGE, type="post", subtype="portfolio")]
        self.post = post_value if post_value is not None else post()
        self.choice = choice or "https://f.shuge.org/dl/3/?yun=Public42&sj=Light42"
        self.headers = headers or {}
        self.calls = []
        self.after = after

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.after:
            self.after(url)
        if "/wp-json/wp/v2/search?" in url:
            body, final, mime = self.results, url, "application/json"
        elif "/wp-json/wp/v2/portfolio/" in url:
            body, final, mime = self.post, url, "application/json"
        elif url == SHORT:
            body, final, mime = b"<html>published choice, scripts are not executed</html>", self.choice, "text/html"
        else:
            raise AssertionError("unexpected metadata request")
        raw = json.dumps(body, ensure_ascii=False).encode() if not isinstance(body, bytes) else body
        return SimpleNamespace(url=final, body=raw, content_type=mime, headers=self.headers,
                               body_truncated=False, status=200)


class Probe:
    def __init__(self, *, fail=None, mime="application/pdf", prefix=PDF, status=200, size=12345):
        self.calls = []
        self.fail = fail
        self.mime, self.prefix, self.status, self.size = mime, prefix, status, size

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.fail:
            self.fail(url)
        return SimpleNamespace(url=url, content_type=self.mime, prefix=self.prefix,
                               total_bytes=self.size, status=self.status, headers={})


def test_constructor_and_empty_search_are_inert():
    fetch, probe = Fetch(), Probe()
    provider = ShugeProvider(fetch, probe=probe)
    assert provider.info.enabled and provider.info.kind == "ebooks"
    assert provider.search("").items == ()
    assert fetch.calls == probe.calls == []


def test_search_binds_chinese_query_portfolio_and_plain_title():
    fetch = Fetch()
    page = ShugeProvider(fetch, probe=Probe()).search("古籍 & 诗", limit=7)
    assert len(page.items) == 1 and page.items[0].title == "公开古籍"
    query = parse_qs(urlsplit(fetch.calls[0][0]).query)
    assert query == {"search": ["古籍 & 诗"], "type": ["post"], "subtype": ["portfolio"],
                     "per_page": ["7"], "page": ["1"]}
    assert page.items[0].item_id == "42" and page.items[0].formats == ()


def test_search_does_not_advertise_guessed_pagination():
    fetch = Fetch()
    page = ShugeProvider(fetch, probe=Probe()).search("古籍", limit=1)
    assert page.next_cursor == "" and page.truncated is True
    assert "总页数" in page.warnings[0]


def test_advertised_pagination_is_bound_to_query_and_limit():
    fetch = Fetch(headers={"X-WP-TotalPages": "3"})
    provider = ShugeProvider(fetch, probe=Probe())
    first = provider.search("诗", limit=1)
    assert first.next_cursor
    provider.search("诗", limit=1, cursor=first.next_cursor)
    assert parse_qs(urlsplit(fetch.calls[-1][0]).query)["page"] == ["2"]
    before = len(fetch.calls)
    with pytest.raises(ValueError):
        provider.search("别的诗", limit=1, cursor=first.next_cursor)
    with pytest.raises(ValueError):
        provider.search("诗", limit=2, cursor=first.next_cursor)
    assert len(fetch.calls) == before


def test_maximum_legal_quoted_query_has_a_usable_compact_cursor():
    fetch = Fetch(headers={"x-wp-totalpages": "3"})
    provider = ShugeProvider(fetch, probe=Probe())
    query = '"' * 1024
    first = provider.search(query, limit=1)
    assert first.next_cursor and len(first.next_cursor.encode()) < 1400
    provider.search(query, limit=1, cursor=first.next_cursor)
    assert len(fetch.calls) == 2


@pytest.mark.parametrize("cursor", [None, True, "[\"shuge-v1\",\"诗\",true,2]", "[\"shuge-v1\",\"诗\",1,true]",
                                     "[\"shuge-v1\",\"诗\",1,10001]"])
def test_bad_cursor_is_rejected_before_network(cursor):
    fetch = Fetch()
    with pytest.raises(ValueError):
        ShugeProvider(fetch, probe=Probe()).search("诗", limit=1, cursor=cursor)
    assert not fetch.calls


@pytest.mark.parametrize("query,limit,timeout", [("x\n", 1, 25), ("x"*1025, 1, 25), ("x", True, 25),
                                                  ("x", 51, 25), ("x", 1, True), ("x", 1, float("inf"))])
def test_bad_search_arguments_do_not_fetch(query, limit, timeout):
    fetch = Fetch()
    with pytest.raises(ValueError):
        ShugeProvider(fetch, probe=Probe()).search(query, limit=limit, timeout=timeout)
    assert not fetch.calls


def test_invalid_search_rows_are_skipped_without_claiming_formats():
    rows = [dict(id=True, title="wrong", url=PAGE, subtype="portfolio"),
            dict(id=10**12, title="unreadable identity", url=PAGE, subtype="portfolio"),
            dict(id=43, title="wrong", url="https://evil.invalid/view/x", subtype="portfolio"),
            dict(id=44, title="comment", url=PAGE, subtype="post"),
            dict(id=42, title="公开古籍", url=PAGE, subtype="portfolio"),
            dict(id=42, title="duplicate", url=PAGE, subtype="portfolio")]
    page = ShugeProvider(Fetch(results=rows), probe=Probe()).search("诗")
    assert [r.item_id for r in page.items] == ["42"]
    assert page.warnings and page.items[0].formats == ()


def test_real_pdf_probe_is_required_before_public_options_and_admission():
    fetch, probe = Fetch(), Probe()
    options = ShugeProvider(fetch, probe=probe).detail(item(), proxy="http://127.0.0.1:7890")
    assert len(options) == 2 and all(option.downloadable for option in options)
    assert [option.url for option in options] == ["https://yun.shuge.org/sd/Public42", "https://du.shuge.org/sd/Light42"]
    assert options[0].is_original and not options[1].is_original
    assert all(o.mime == "application/pdf" and o.size_bytes == 12345 for o in options)
    assert options[0].license == "https://creativecommons.org/licenses/by/4.0/deed.zh"
    assert all(kwargs["io_timeout"] <= 10 and kwargs["proxy"] == "http://127.0.0.1:7890" for _, kwargs in probe.calls)
    spec = create_collection_spec(item(), options[0], "C:/isolated-new-output", selected=True)
    assert spec.cookies is None and spec.options.media["collection"]["format"] == "pdf"
    assert spec.options.media["collection"]["provider_id"] == "shuge"
    assert not any(".js" in url for url, _ in fetch.calls)


@pytest.mark.parametrize("mime,prefix,status,size", [("text/html", b"<form>login</form>", 200, 200),
    ("application/pdf", b"<html>not PDF</html>", 200, 200), ("application/pdf", PDF, 206, 123),
    ("application/pdf", PDF, 200, True), ("application/pdf", PDF, 200, -1),
    ("application/pdf", b"x"*4097, 200, 5000)])
def test_html_or_bad_binary_facts_do_not_become_public(mime, prefix, status, size):
    options = ShugeProvider(Fetch(), probe=Probe(mime=mime, prefix=prefix, status=status, size=size)).detail(item())
    assert len(options) == 2 and all(not o.downloadable and o.url == "" for o in options)


def test_octet_stream_requires_actual_pdf_prefix_and_unknown_size_stays_unknown():
    option = ShugeProvider(Fetch(choice="https://f.shuge.org/dl/3/?yun=Public42"),
        probe=Probe(mime="application/octet-stream", size=None)).detail(item())[0]
    assert option.downloadable and option.mime == "application/pdf" and option.size_bytes is None


def test_oversized_source_pdf_is_not_offered_as_a_download_that_must_fail():
    class Sizes(Probe):
        def __call__(self, url, **kwargs):
            result = super().__call__(url, **kwargs)
            result.total_bytes = MAX_FILE_BYTES + 1 if "yun.shuge.org" in url else 12345
            return result
    options = ShugeProvider(Fetch(), probe=Sizes()).detail(item())
    assert options[0].availability == "unavailable" and not options[0].downloadable
    assert options[0].url == "" and options[0].size_bytes == MAX_FILE_BYTES + 1
    assert "结构核验上限" in options[0].note and "授权" not in options[0].note
    assert options[1].downloadable


def test_one_failed_mirror_does_not_hide_other_actual_public_pdf():
    def fail(url):
        if "yun.shuge.org" in url:
            raise OSError("connection failed")
    options = ShugeProvider(Fetch(), probe=Probe(fail=fail)).detail(item())
    assert not options[0].downloadable and options[1].downloadable
    assert "mirror" not in options[0].note


@pytest.mark.parametrize("failed_host", ["yun.shuge.org", "all"])
def test_explicit_retry_reprobes_failed_mirrors_instead_of_caching_failure(failed_host):
    failure = [True]
    def fail(url):
        if failure[0] and (failed_host == "all" or failed_host in url):
            raise OSError("temporary network error")
    fetch, probe = Fetch(), Probe(fail=fail)
    provider = ShugeProvider(fetch, probe=probe)
    initial = provider.detail(item())
    assert any(not option.downloadable for option in initial)
    failure[0] = False
    retry = provider.detail(item())
    assert all(option.downloadable for option in retry)
    assert len(probe.calls) == 4 and len(fetch.calls) == 4


def test_script_and_comments_cannot_advertise_downloads():
    content = ('<script><a href="https://s.shuge.org/fixture">下载链接</a></script>'
               '<!-- <a href="https://s.shuge.org/fixture">下载链接</a> -->')
    fetch, probe = Fetch(post_value=post(content=content)), Probe()
    options = ShugeProvider(fetch, probe=probe).detail(item())
    assert len(options) == 1 and not options[0].downloadable
    assert len(fetch.calls) == 1 and not probe.calls


@pytest.mark.parametrize("url", ["http://s.shuge.org/fixture", "https://evil.invalid/fixture", "https://s.shuge.org/fixture?q=x",
                                  "https://s.shuge.org:444/fixture", "https://user@s.shuge.org/fixture"])
def test_untrusted_download_anchor_is_not_followed(url):
    fetch, probe = Fetch(post_value=post(download=url)), Probe()
    options = ShugeProvider(fetch, probe=probe).detail(item())
    assert not options[0].downloadable and len(fetch.calls) == 1 and not probe.calls


@pytest.mark.parametrize("choice", ["https://evil.invalid/dl/3/?yun=Public42", "http://f.shuge.org/dl/3/?yun=Public42",
    "https://f.shuge.org/dl/9/?yun=Public42", "https://user@f.shuge.org/dl/3/?yun=Public42"])
def test_untrusted_choice_origin_or_protocol_does_not_probe(choice):
    probe = Probe()
    with pytest.raises(ValueError):
        ShugeProvider(Fetch(choice=choice), probe=probe).detail(item())
    assert not probe.calls


@pytest.mark.parametrize("query", ["yun=Public42&yun=Other42", "yun=../secret", "yun=https://evil.invalid/file",
                                 "yun=Public%2fsecret", "bd=Public42&dou=Public42"])
def test_share_identifiers_are_not_arbitrary_paths_or_cloud_download_guesses(query):
    probe = Probe()
    options = ShugeProvider(Fetch(choice="https://f.shuge.org/dl/3/?"+query), probe=probe).detail(item())
    assert not probe.calls and not options[0].downloadable


@pytest.mark.parametrize("selected", [replace(item(), provider_id="other"), replace(item(), redacted=True),
    replace(item(), kind="music"), replace(item(), item_id="../42"), replace(item(), item_id="00042")])
def test_foreign_or_redacted_item_cannot_trigger_lookup(selected):
    fetch, probe = Fetch(), Probe()
    with pytest.raises(ValueError):
        ShugeProvider(fetch, probe=probe).detail(selected)
    assert not fetch.calls and not probe.calls


def test_detail_checks_fresh_identity_and_does_not_trust_item_source_url():
    fetch = Fetch(post_value=post(number=99))
    with pytest.raises(ValueError, match="身份"):
        ShugeProvider(fetch, probe=Probe()).detail(item())
    good = ShugeProvider(Fetch(), probe=Probe()).detail(replace(item(), source_url="https://evil.invalid/elsewhere"))
    assert good[0].source_url == PAGE


def test_instance_cache_avoids_repeat_requests_but_does_not_ignore_cancel():
    fetch, probe = Fetch(), Probe()
    provider = ShugeProvider(fetch, probe=probe)
    provider.search("诗");provider.search("诗")
    provider.detail(item());provider.detail(item())
    assert len(fetch.calls) == 3 and len(probe.calls) == 2
    with pytest.raises(MediaCancelled):
        provider.detail(item(), cancel=lambda: True)
    with pytest.raises(MediaCancelled):
        provider.search("诗", cancel=lambda: True)


def test_changed_proxy_context_does_not_reuse_prior_network_observations():
    fetch, probe = Fetch(), Probe()
    provider = ShugeProvider(fetch, probe=probe)
    provider.detail(item())
    provider.detail(item(), proxy="http://127.0.0.1:7890")
    assert len(probe.calls) == 4
    assert all(kwargs["proxy"] == "http://127.0.0.1:7890" for _, kwargs in probe.calls[2:])


def test_total_budget_includes_prior_metadata_calls(monkeypatch):
    now = [100.0]
    monkeypatch.setattr("cozone.core.shuge_provider.time.monotonic", lambda: now[0])
    def consume(_):
        now[0] += 13.0
    fetch, probe = Fetch(after=consume), Probe()
    with pytest.raises(TimeoutError):
        ShugeProvider(fetch, probe=probe).detail(item(), timeout=25)
    assert len(fetch.calls) == 2 and not probe.calls


def test_probe_cancel_and_uncertain_cleanup_are_propagated_unchanged():
    class Uncertain(RuntimeError):
        cleanup_uncertain = True
    error = Uncertain("owned worker cleanup unknown")
    def uncertain(_):
        raise error
    with pytest.raises(Uncertain) as raised:
        ShugeProvider(Fetch(), probe=Probe(fail=uncertain)).detail(item())
    assert raised.value is error
    def cancelled(_):
        raise MediaCancelled("cancel")
    with pytest.raises(MediaCancelled):
        ShugeProvider(Fetch(), probe=Probe(fail=cancelled)).detail(item())


def test_metadata_limits_and_origin_are_checked_before_parsing():
    class Bad(Fetch):
        def __call__(self, url, **kwargs):
            return SimpleNamespace(url="https://evil.invalid/api", body=b"[]", body_truncated=False)
    with pytest.raises(ValueError):
        ShugeProvider(Bad(), probe=Probe()).search("诗")
    class Large(Fetch):
        def __call__(self, url, **kwargs):
            return SimpleNamespace(url=url, body=b"x"*(MAX_BODY+1), body_truncated=False)
    with pytest.raises(ValueError):
        ShugeProvider(Large(), probe=Probe()).search("诗")


def test_title_is_byte_bounded_and_plain_text():
    fetch = Fetch(results=[dict(id=42, title="古"*1000, url=PAGE, subtype="portfolio")])
    page = ShugeProvider(fetch, probe=Probe()).search("古")
    assert len(page.items) == 1 and len(page.items[0].title.encode()) <= 2048
