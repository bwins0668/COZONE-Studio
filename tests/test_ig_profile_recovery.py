"""The anonymous Instagram server failure is actionable without pretending a login or an empty grid succeeded."""
from __future__ import annotations

import copy
import json

import pytest

from cozone.core.errors import ErrorKind, TransientError
from cozone.engines import common
from cozone.engines import ig_api as API
from cozone.engines import instagram_engine as IG
from test_engine_parsers import (FakeDownloader, FakeEm, FakeResponse, FakeSession, IG_PROFILE_HTML, load, spec_for)


CONNECTION = "xdt_get_owner_to_timeline_media_logged_out"
FIELD_ERRORS = [{"message": "A server error field_exception occured. Check server logs for details.",
                 "severity": "ERROR", "path": [CONNECTION, "edges"]}]


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(API.time, "sleep", lambda _: None)
    monkeypatch.setattr(IG, "MediaDownloader", FakeDownloader)
    FakeDownloader.instances.clear()


def session(replies):
    s = FakeSession()
    pending = list(replies)

    def reply(method, url, kw):
        assert pending, "the client made an unexpected extra GraphQL request"
        return pending.pop(0)

    s.route("/api/graphql", reply)
    s.route(API.ROOT, lambda method, url, kw: FakeResponse(200, IG_PROFILE_HTML, url))
    return s


def posts(s):
    return [kw for method, url, kw in s.calls if method == "POST"]


def page(nodes=(), more=False, cursor=None):
    return {CONNECTION: {"edges": [{"node": n} for n in nodes],
                         "page_info": {"has_next_page": more, "end_cursor": cursor}}}


@pytest.mark.parametrize("opname", [API.Q_TIMELINE, API.Q_POST])
@pytest.mark.parametrize("partial", [False, True])
def test_field_exception_stays_transient_instead_of_claiming_the_doc_id_changed(opname, partial):
    body = {"errors": FIELD_ERRORS}
    if partial:
        body["data"] = page()
    s = session([FakeResponse(200, body=body)])
    client = API.IGClient(s)
    client._discover_doc_ids = lambda: pytest.fail("a server field error is not a doc-id discovery failure")
    with pytest.raises(API.GraphQLServiceError) as caught:
        client.graphql(opname, {}, API.ROOT)
    assert isinstance(caught.value, TransientError) and caught.value.kind == ErrorKind.TRANSIENT
    assert "field_exception" in str(caught.value) and "接口已变化" not in str(caught.value)
    assert len(posts(s)) == 1
    if opname == API.Q_TIMELINE:
        assert "程序上方「登录」" in str(caught.value) and "不会自动同步" in str(caught.value)


@pytest.mark.parametrize("path", [["xdt_viewer", "user"], [CONNECTION, "edges", 0, "node", "owner"]])
def test_complete_data_with_a_server_note_elsewhere_is_used(path):
    """v0.16: a field_exception about another part of the answer (or one post of the page) beside a complete
    listing is a server note: the page is used, nothing is raised."""
    nodes = [{"code": "one"}, {"code": "two"}]
    body = {"data": page(nodes), "errors": [{"message": "A server error field_exception occured.",
                                             "severity": "WARNING", "path": path}]}
    s = session([FakeResponse(200, body=body)])
    assert list(API.IGClient(s).timeline("1234567890", API.ROOT + "/some_user/")) == nodes
    post = {"xig_polaris_media": {"if_not_gated_logged_out": {"code": "one"}}}
    s = session([FakeResponse(200, body={"data": post, "errors": [{"message": "field_exception", "path": path}]})])
    assert API.IGClient(s).post("CabcdefGHIJ")["code"] == "one"


@pytest.mark.parametrize("path", [[CONNECTION], [CONNECTION, "edges"], [CONNECTION, "page_info"], None])
def test_a_field_exception_on_the_listing_itself_still_fails(path):
    err = {"message": "A server error field_exception occured."}
    if path is not None:
        err["path"] = path
    s = session([FakeResponse(200, body={"data": page([{"code": "one"}]), "errors": [err]})])
    with pytest.raises(API.GraphQLServiceError):
        list(API.IGClient(s).timeline("1234567890", API.ROOT + "/some_user/"))


@pytest.mark.parametrize("path", [[CONNECTION, "edges", 1, "node"], [CONNECTION, "edges", 1],
                                  [CONNECTION, "edges", 1, "node", "owner"]])
def test_a_field_exception_that_took_a_post_away_still_fails(path):
    """(v0.16 review) the error nulled the second post of the page (or its edge): the page is not complete, so the
    listing must not end as if that post never existed - it fails as before (the folder keeps its marker)."""
    data = page([{"code": "one"}])
    data[CONNECTION]["edges"].append(None if len(path) == 3 else {"node": None})
    s = session([FakeResponse(200, body={"data": data, "errors": [
        {"message": "A server error field_exception occured.", "path": path}]})])
    with pytest.raises(API.GraphQLServiceError):
        list(API.IGClient(s).timeline("1234567890", API.ROOT + "/some_user/"))


def test_a_field_exception_that_took_the_post_away_is_no_gated_post():
    """(v0.16 review) a single post whose media the error nulled is the server's failure, not a post hidden from
    logged-out visitors: no fallback to the post page, the error as before."""
    body = {"data": {"xig_polaris_media": {"if_not_gated_logged_out": None, "id": "1"}},
            "errors": [{"message": "field_exception", "path": ["xig_polaris_media", "if_not_gated_logged_out"]}]}
    s = session([FakeResponse(200, body=body)])
    with pytest.raises(API.GraphQLServiceError):
        API.IGClient(s).post("CabcdefGHIJ")


def test_invalid_doc_ids_still_use_discovery_and_report_the_operation_failure():
    s = session([FakeResponse(200, body={"errors": [{"message": "invalid doc id"}]})] * 2)
    client = API.IGClient(s)
    client._docs[API.Q_POST] = ["old-1", "old-2"]
    discovered = []
    client._discover_doc_ids = lambda: discovered.append(True) or False
    with pytest.raises(RuntimeError, match="接口已变化"):
        client.graphql(API.Q_POST, {}, API.ROOT)
    assert [p["data"]["doc_id"] for p in posts(s)] == ["old-1", "old-2"] and discovered == [True]


@pytest.mark.parametrize("status,body", [
    (401, {"errors": FIELD_ERRORS}),
    (429, {}),
    (200, {"require_login": True, "data": page()}),
    (200, 'for(;;);{"require_login":true}'),
    (200, {"errors": [{"message": "Rate limit exceeded", "code": 1675004}]}),
    (200, {"message": "Please wait a few minutes before you try again."}),
])
def test_explicit_rate_limits_keep_bounded_backoff_without_a_doc_or_anonymous_fallback(monkeypatch, status, body):
    response = FakeResponse(status, text=body) if isinstance(body, str) else FakeResponse(status, body=body)
    s = session([response] * 3)
    waits = []
    monkeypatch.setattr(API.time, "sleep", waits.append)
    client = API.IGClient(s)
    client._discover_doc_ids = lambda: pytest.fail("a rate limit must not start doc-id discovery")
    with pytest.raises(API.RateLimited):
        list(client.timeline("1234567890", API.ROOT + "/some_user/"))
    assert len(posts(s)) == 3 and waits == [30, 90]


@pytest.mark.parametrize("data", [{}, {CONNECTION: None}, {CONNECTION: {}},
                                  {"recommendations": {"edges": [], "page_info": {"has_next_page": False}}}])
def test_missing_or_unrelated_connections_are_not_a_completed_empty_profile(data):
    s = session([FakeResponse(200, body={"data": data})])
    with pytest.raises(API.GraphQLServiceError, match="缺少帖子列表或分页信息"):
        list(API.IGClient(s).timeline("1234567890", API.ROOT + "/some_user/"))


def test_a_real_empty_profile_is_still_a_successful_empty_listing():
    s = session([FakeResponse(200, body={"data": page()})])
    assert list(API.IGClient(s).timeline("1234567890", API.ROOT + "/some_user/")) == []


def test_successful_pages_keep_their_nodes_and_pass_the_actual_cursor():
    nodes = [e["node"] for e in load("instagram", "timeline_page1")[CONNECTION]["edges"]]
    s = session([FakeResponse(200, body={"data": page(nodes[:1], True, "next-1")}),
                 FakeResponse(200, body={"data": page(nodes[1:])})])
    assert list(API.IGClient(s).timeline("1234567890", API.ROOT + "/some_user/")) == nodes
    assert [json.loads(p["data"]["variables"])["after"] for p in posts(s)] == [None, "next-1"]


@pytest.mark.parametrize("cursor", [None, "", "same"])
def test_a_missing_or_repeated_next_cursor_never_claims_the_profile_ended(cursor):
    first = page([{"code": "one"}], True, "same")
    second = page([{"code": "two"}], True, cursor)
    s = session([FakeResponse(200, body={"data": first}), FakeResponse(200, body={"data": second})])
    stream = API.IGClient(s).timeline("1234567890", API.ROOT + "/some_user/")
    assert next(stream)["code"] == "one" and next(stream)["code"] == "two"
    with pytest.raises(API.GraphQLServiceError, match="游标"):
        next(stream)
    assert len(posts(s)) == 2


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("failed_page", [1, 2])
def test_profile_field_errors_fail_first_page_or_keep_downloaded_files_and_the_gap(monkeypatch, og_tmp,
                                                                                 partial, failed_page):
    body = {"errors": FIELD_ERRORS}
    if partial:
        body["data"] = page()
    replies = [FakeResponse(200, body=body)]
    if failed_page == 2:
        first = copy.deepcopy(load("instagram", "timeline_page1"))
        first[CONNECTION]["page_info"] = {"has_next_page": True, "end_cursor": "next-1"}
        replies.insert(0, FakeResponse(200, body={"data": first}))
    s = session(replies)
    monkeypatch.setattr(IG, "make_session", lambda spec, headers=None: s)
    spec = spec_for("instagram", "https://www.instagram.com/nasa/", og_tmp)
    em = FakeEm()
    engine = IG.InstagramEngine()
    if failed_page == 1:
        # v0.16: an anonymous task refused on the first page is 「匿名访问受限」 (a login problem, never retried)
        with pytest.raises(IG.NeedLogin) as caught:
            engine.run(spec, em)
        assert isinstance(caught.value.__cause__, API.GraphQLServiceError)
        assert "拒绝匿名读取 @nasa" in str(caught.value) and "登录 Instagram" in str(caught.value)
        assert not em.files and not em.incomplete
    else:
        engine.run(spec, em)
        assert len(FakeDownloader.instances[-1].files) == 9 and em.incomplete
        marker = common.IncompleteMarker(og_tmp / "instagram" / "nasa").read()
        assert marker["kind"] == common.INTERRUPTED and "field_exception" in marker["reason"]
        assert "已到主页末尾" not in em.text()
    assert len(posts(s)) == failed_page
