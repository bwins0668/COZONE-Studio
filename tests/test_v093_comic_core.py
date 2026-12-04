"""v0.93 comics without Qt windows: formats, local books, the store, MangaDex (fakes only), downloads."""
from __future__ import annotations

import io
import json
import sqlite3
import struct
import threading
import time
import zipfile
import zlib

import pytest

from cozone.core import comic_downloads as D
from cozone.core import comic_local as L
from cozone.core import comic_mangadex as M
from cozone.core import comic_models as C
from cozone.core.comic_store import ComicStore

GO = lambda: False  # noqa: E731
ID = "11111111-2222-3333-4444-555555555555"
ID2 = "21111111-2222-3333-4444-555555555555"
LOLI = "2d1f5d56-a1e5-4d0d-a961-2193588b08ec"


def png(w=4, h=6):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    raw = b"".join(b"\0" + b"\x80" * w for _ in range(h))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0)) + chunk(
        b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def book(path, members, **kw):
    with zipfile.ZipFile(path, "w") as z:
        for name, body in members:
            z.writestr(name, body)
    return path


def kind(fn, *a):
    with pytest.raises(C.ComicError) as e:
        fn(*a)
    return e.value.kind


# ---------------------------------------------------------------- formats
def test_natural_order_mixes_numbers_and_words():
    names = ["p10", "p2", "cover", "2", "10", "p2b", "Ａ", "²"]
    assert sorted(names, key=C.natural_key)[:2] == ["2", "10"]
    ordered = sorted(names, key=C.natural_key)
    assert ordered.index("p2") < ordered.index("p10")


@pytest.mark.parametrize("data, size", [
    (png(31, 17), (31, 17)),
    (b"GIF89a" + struct.pack("<HH", 9, 8), (9, 8)),
    (b"RIFF\0\0\0\0WEBPVP8X" + b"\0" * 8 + (299).to_bytes(3, "little") + (199).to_bytes(3, "little"), (300, 200)),
    (b"\xff\xd8\xff\xe0\x00\x04ab\xff\xc2\x00\x11\x08\x00\x20\x00\x40" + b"\0" * 9, (64, 32)),
])
def test_sizes_come_from_the_header(data, size):
    assert C.image_size(data) == size


def test_content_decides_and_pixel_bombs_are_refused_before_decoding():
    with pytest.raises(C.ComicError, match="格式不支持"):
        C.check_image(b"<html>")
    assert kind(C.check_image, b"\x89PNG\r\n\x1a\n") == "unsupported"
    bomb = b"\x89PNG\r\n\x1a\n" + b"\0" * 8 + struct.pack(">II", 10000, 6001)
    assert kind(C.check_image, bomb) == "too_large"
    assert C.check_image(b"\x89PNG\r\n\x1a\n" + b"\0" * 8 + struct.pack(">II", 10000, 6000)) == (10000, 6000)


# ---------------------------------------------------------------- local
def test_folder_pages_are_natural_and_only_direct_pictures(tmp_path):
    for n in ("10.png", "2.png", "1.PNG", "note.txt", ".hidden.png"):
        (tmp_path / n).write_bytes(png())
    (tmp_path / "sub").mkdir()
    src = L.LocalSource()
    pages = src.pages(str(tmp_path), GO)
    assert [p.name for p in pages] == ["1.PNG", "2.png", "10.png"]
    assert src.read(pages[1], GO) == png()


def test_chapters_are_subfolders_and_books(tmp_path):
    (tmp_path / "ch 10").mkdir()
    (tmp_path / "ch 10" / "1.png").write_bytes(png())
    (tmp_path / "ch 2").mkdir()
    (tmp_path / "ch 2" / "1.png").write_bytes(png())
    (tmp_path / "empty").mkdir()
    book(tmp_path / "z.cbz", [("1.png", png())])
    got = L.LocalSource().chapters(str(tmp_path), 1, GO).chapters
    assert [c.title for c in got] == ["ch 2", "ch 10", "z"]


def test_cbz_reads_in_order_and_skips_junk(tmp_path):
    p = book(tmp_path / "a.cbz", [("v/10.png", png(3, 3)), ("v/2.png", png(2, 2)), ("__MACOSX/v/._2.png", b"x"), ("v/i.txt", b"")])
    src = L.LocalSource()
    pages = src.pages(str(p), GO)
    assert [x.name for x in pages] == ["v/2.png", "v/10.png"]
    assert C.image_size(src.read(pages[1], GO)) == (3, 3)
    assert src.cover(str(p), GO) == png(2, 2)
    p.rename(tmp_path / "moved.cbz")                    # nothing keeps the file open
    assert kind(src.read, pages[0], GO) == "missing"


@pytest.mark.parametrize("name", ["../x.png", "a/../../x.png", "/abs.png", "C:/x.png", "a\\..\\x.png"])
def test_unsafe_member_names_refuse_the_whole_book(tmp_path, name):
    p = book(tmp_path / "bad.cbz", [("1.png", png()), ("safe.png", png())])
    raw = p.read_bytes()
    info = zipfile.ZipInfo(name)
    info.filename = name
    out = io.BytesIO(raw)
    with zipfile.ZipFile(out, "a") as z:
        z.writestr(info, png())
    p.write_bytes(out.getvalue())
    assert kind(L.page_names, p) == "unsafe"


def test_symlink_and_encrypted_members_are_refused(tmp_path):
    info = zipfile.ZipInfo("1.png")
    info.external_attr = 0o120777 << 16
    p = tmp_path / "l.cbz"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr(info, b"/etc/passwd")
    assert kind(L.page_names, p) == "unsafe"
    q = book(tmp_path / "e.cbz", [("1.png", png())])
    raw = bytearray(q.read_bytes())
    at = raw.find(b"PK\x01\x02")
    raw[at + 8] |= 1
    q.write_bytes(raw)
    assert kind(L.page_names, q) == "unsafe"


def test_too_many_members_are_refused_from_the_end_record_alone(tmp_path, monkeypatch):
    p = book(tmp_path / "m.cbz", [("1.png", png())])
    raw = bytearray(p.read_bytes())
    at = raw.rfind(b"PK\x05\x06")
    raw[at + 10:at + 12] = (C.MAX_PAGES + 1).to_bytes(2, "little")
    p.write_bytes(raw)
    monkeypatch.setattr(L.zipfile, "ZipFile", lambda *_a: pytest.fail("directory was loaded"))
    assert kind(L.page_names, p) == "too_large"
    raw[at + 10:at + 12] = b"\x01\0"
    raw[at + 12:at + 16] = (L.MAX_DIRECTORY_BYTES + 1).to_bytes(4, "little")
    p.write_bytes(raw)
    assert kind(L.page_names, p) == "too_large"


def test_the_limit_counts_members_even_when_the_end_record_lies(tmp_path, monkeypatch):
    p = book(tmp_path / "n.cbz", [(f"{i}.png", b"") for i in range(9)])
    monkeypatch.setattr(L, "MAX_PAGES", 8)
    monkeypatch.setattr(L, "_preflight", lambda _p: None)
    assert kind(L.page_names, p) == "unsafe"


@pytest.mark.parametrize("raw", [b"", b"not a zip", b"PK\x05\x06"])
def test_damaged_books_are_named_as_such(tmp_path, raw):
    p = tmp_path / "d.cbz"
    p.write_bytes(raw)
    assert kind(L.page_names, p) == "unsupported"


def test_a_page_is_read_to_the_limit_only_and_checked_by_content(tmp_path, monkeypatch):
    p = book(tmp_path / "b.cbz", [("1.png", png(40, 40)), ("2.png", b"GIF8 no")])
    src = L.LocalSource()
    pages = src.pages(str(p), GO)
    assert kind(src.read, pages[1], GO) == "unsupported"
    monkeypatch.setattr(L, "MAX_IMAGE_BYTES", 20)
    assert kind(src.read, pages[0], GO) == "too_large"
    (tmp_path / "f").mkdir()
    (tmp_path / "f" / "1.png").write_bytes(png(40, 40))
    assert kind(src.read, src.pages(str(tmp_path / "f"), GO)[0], GO) == "too_large"


def test_a_page_outside_the_listing_cannot_be_read(tmp_path):
    (tmp_path / "in").mkdir()
    (tmp_path / "in" / "1.png").write_bytes(png())
    (tmp_path / "secret.png").write_bytes(png())
    src = L.LocalSource()
    src.pages(str(tmp_path / "in"), GO)
    assert kind(src.read, C.PageRef(str(tmp_path / "in"), 0, "../secret.png"), GO) == "missing"


def test_crc_damage_is_a_page_error(tmp_path):
    p = book(tmp_path / "c.cbz", [("1.png", png())])
    raw = p.read_bytes().replace(b"IEND", b"IENE", 1)
    p.write_bytes(raw)
    src = L.LocalSource()
    assert kind(src.read, src.pages(str(p), GO)[0], GO) == "unsupported"


# ---------------------------------------------------------------- store
def test_progress_and_shelf_survive_a_restart(tmp_path):
    s = ComicStore(tmp_path)
    s.add(C.ComicItem("local", "a", "甲"))
    s.add(C.ComicItem("local", "b", "乙"))
    assert s.save_progress("local", "a", "c1", "第 1 话", 4, 20, "double", True)
    t = ComicStore(tmp_path)
    assert [i.id for i in t.shelf()] == ["a", "b"] and t.shelf()[0].subtitle == "第 1 话  5/20"
    p = t.progress("local", "a")
    assert (p.chapter, p.page, p.mode, p.rtl) == ("c1", 4, "double", True)
    t.add(C.ComicItem("local", "a", "甲二"))
    assert t.progress("local", "a").page == 4 and len(t.shelf()) == 2
    t.remove("local", "a")
    assert not t.on_shelf("local", "a") and t.progress("local", "a").page == 4


def test_a_damaged_file_is_renamed_never_deleted(tmp_path):
    (tmp_path / "comic_state.db").write_bytes(b"garbage" * 500)
    s = ComicStore(tmp_path)
    assert not s.problem and s.set_pref("x", "1")
    kept = list(tmp_path.glob("comic-damaged-*.db"))
    assert len(kept) == 1 and kept[0].read_bytes() == b"garbage" * 500


def test_a_newer_file_is_left_alone(tmp_path):
    db = tmp_path / "comic_state.db"
    c = sqlite3.connect(db)
    c.execute("PRAGMA user_version=99")
    c.execute("CREATE TABLE future(x)")
    c.commit()
    c.close()
    before = db.read_bytes()
    s = ComicStore(tmp_path)
    assert s.problem and not s.set_pref("a", "b") and s.shelf() == [] and db.read_bytes() == before


def test_a_busy_file_is_kept_and_named_busy(tmp_path, monkeypatch):
    ComicStore(tmp_path)

    def busy(self):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(ComicStore, "_prepare", busy)
    s = ComicStore(tmp_path)
    assert "暂时打不开" in s.problem and (tmp_path / "comic_state.db").exists()


def test_a_locked_file_is_not_called_damaged(tmp_path):
    ComicStore(tmp_path)
    c = sqlite3.connect(tmp_path / "comic_state.db")
    c.execute("BEGIN EXCLUSIVE")
    try:
        s = ComicStore(tmp_path)
        assert s.problem or s.set_pref("a", "b") is False
        assert not list(tmp_path.glob("comic-damaged-*"))
    finally:
        c.close()


# ---------------------------------------------------------------- MangaDex
class Net:
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def __call__(self, method, url, *, max_bytes, cancel=None, body=None, timeout=30):
        self.calls.append((method, url, body))
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        status, headers, data = a
        return status, headers, json.dumps(data).encode() if isinstance(data, dict) else data


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def source(*answers):
    clock, net = Clock(), Net(*answers)
    s = M.MangaDexSource(http=net, clock=clock, wall=clock, sleep=clock.sleep)
    s._report.put = lambda row: s.__dict__.setdefault("reports", []).append(row)
    return s, net, clock


def manga(i=ID, rating="safe", tags=(), **title):
    return {"id": i, "type": "manga", "attributes": {
        "title": title or {"en": "Name"}, "altTitles": [{"zh": "名字"}], "contentRating": rating,
        "tags": [{"id": t, "attributes": {"name": {"en": "T"}}} for t in tags]},
        "relationships": [{"type": "cover_art", "attributes": {"fileName": "c.jpg"}}]}


def ok(**kw):
    return 200, {}, {"result": "ok", **kw}


def test_building_the_source_asks_nothing():
    s, net, _ = source()
    assert net.calls == [] and threading.active_count() >= 1 and s._report._thread is None


def test_search_query_and_chinese_title():
    s, net, _ = source(ok(data=[manga()], total=60))
    r = s.search("  某  作品 ", 2, GO)
    assert (r.items[0].title, r.has_next, r.page) == ("名字", True, 2)
    url = net.calls[0][1]
    assert "offset=24" in url and "contentRating%5B%5D=erotica" not in url and url.count("excludedTags") == 2
    assert r.items[0].cover == f"https://uploads.mangadex.org/covers/{ID}/c.jpg.256.jpg"


def test_blocked_tags_and_foreign_ratings_are_dropped_from_the_answer_too():
    s, _, _ = source(ok(data=[manga(tags=[LOLI]), manga(rating="pornographic"), manga(ID2)], total=3))
    s.ratings = M.RATINGS + ("erotica",)
    assert [i.id for i in s.search("x", 1, GO).items] == [ID2]
    s, _, _ = source(ok(data=manga(tags=[LOLI])))
    s.ratings = M.RATINGS + M.MORE_RATINGS
    assert kind(s.detail, ID, GO) == "missing"


@pytest.mark.parametrize("bad", ["", "../x", "A" + ID[1:], ID + "/feed", None])
def test_only_plain_ids_reach_the_network(bad):
    s, net, _ = source()
    assert kind(s.detail, bad, GO) == "missing" and kind(s.chapters, bad, 1, GO) == "missing"
    assert kind(s.pages, bad, GO) == "missing" and net.calls == []


def test_last_page_of_the_collection_limit():
    s, net, _ = source()
    assert kind(s.search, "a", 417, GO) == "missing" and net.calls == []


def chapter(i, link=None, pages=3, number="1", group="组"):
    return {"id": i, "attributes": {"chapter": number, "title": "t", "translatedLanguage": "zh", "pages": pages, "externalUrl": link},
            "relationships": [{"type": "scanlation_group", "attributes": {"name": group}}]}


def test_chapters_credit_the_group_and_mark_external_ones():
    s, _, _ = source(ok(data=[chapter(ID), chapter(ID2, "https://pub.example/1", 0), chapter(ID, None, 0),
                              chapter(ID2, "javascript:x", 0)], total=4))
    got = s.chapters(ID, 1, GO).chapters
    assert got[0].group == "组" and not got[0].external_url
    assert got[1].external_url == "https://pub.example/1"
    assert got[2].external_url == f"https://mangadex.org/chapter/{ID}"
    assert got[3].external_url == "" and got[3].pages == 0


def home(base="https://node.mangadex.network", files=("1.png", "2.png"), digest="ab" * 16):
    return ok(baseUrl=base, chapter={"hash": digest, "data": list(files)})


def test_pages_read_and_report():
    s, net, _ = source(home(), (200, {"x-cache": "HIT from x"}, png()))
    p = s.pages(ID, GO)
    assert s.read(p[0], GO) == png()
    assert net.calls[1][1] == f"https://node.mangadex.network/data/{'ab' * 16}/1.png"
    assert s.reports == [{"url": net.calls[1][1], "success": True, "cached": True, "bytes": len(png()), "duration": 0}]


def test_mangadex_hosts_are_not_reported():
    s, _, _ = source(home("https://uploads.mangadex.org"), (200, {}, png()))
    s.read(s.pages(ID, GO)[0], GO)
    assert not hasattr(s, "reports")
    s, _, _ = source(home("https://evilmangadex.org"), (200, {}, png()))
    s.read(s.pages(ID, GO)[0], GO)
    assert len(s.reports) == 1


@pytest.mark.parametrize("answer", [home("http://x.example"), home("file:///c"), home(files=("../x",)), home(digest="../../"),
                                    home(files=(1,)), ok(baseUrl=None, chapter={}), ok(), (200, {}, b"[1]"), (200, {}, b"{")])
def test_a_strange_server_answer_is_refused(answer):
    s, _, _ = source(answer)
    assert kind(s.pages, ID, GO) == "network"


def test_one_failure_asks_for_a_new_host_once():
    s, net, _ = source(home(), (403, {}, b""), home("https://b.example"), (200, {}, png()))
    assert s.read(s.pages(ID, GO)[0], GO) == png()
    assert [c[1].split("/")[2] for c in net.calls] == ["api.mangadex.org", "node.mangadex.network", "api.mangadex.org", "b.example"]
    assert [r["success"] for r in s.reports] == [False, True]
    s, net, _ = source(home(), (200, {}, b"<html>"), home(), (500, {}, b""))
    p = s.pages(ID, GO)
    assert kind(s.read, p[0], GO) == "network" and len(net.calls) == 4


def test_the_base_url_is_renewed_before_it_expires():
    s, net, clock = source(home(), home("https://b.example"), (200, {}, png()))
    p = s.pages(ID, GO)
    clock.t += M.BASE_TTL
    s.read(p[0], GO)
    assert net.calls[-1][1].startswith("https://b.example/")


def test_unsafe_addresses_are_neither_retried_nor_reported():
    s, net, _ = source(home(), C.ComicError("x", "unsafe"))
    assert kind(s.read, s.pages(ID, GO)[0], GO) == "unsafe"
    assert len(net.calls) == 2 and not hasattr(s, "reports")


def test_429_waits_for_the_stated_time_and_sends_nothing_meanwhile():
    s, net, clock = source((429, {"x-ratelimit-retry-after": "1120"}, b""), ok(data=[], total=0))
    assert kind(s.search, "a", 1, GO) == "limited"
    clock.t = 1119
    assert kind(s.search, "a", 1, GO) == "limited" and len(net.calls) == 1
    clock.t = 1121
    assert s.search("a", 1, GO).items == []


def test_403_stops_everything_for_ten_minutes_covers_too():
    s, net, clock = source((403, {}, b""))
    assert kind(s.search, "a", 1, GO) == "limited"
    assert kind(s.cover, f"{M.COVERS}/{ID}/c.jpg.256.jpg", GO) == "limited"
    clock.t += 599
    assert kind(s.search, "a", 1, GO) == "limited" and len(net.calls) == 1


def test_limiter_spacing_and_the_at_home_minute():
    clock = Clock()
    lim = M.Limiter(clock, clock.sleep)
    t = []
    for _ in range(31):
        lim.wait(None, home=True)
        t.append(clock.t)
    assert min(b - a for a, b in zip(t, t[1:])) >= 0.25
    assert t[30] - t[0] >= 60
    assert kind(lim.wait, lambda: True) == "cancelled"


def test_covers_only_from_the_cover_host():
    s, net, _ = source()
    for url in ("https://evil.example/x", "https://uploads.mangadex.org.evil/covers/x", ""):
        assert kind(s.cover, url, GO) == "missing"
    assert net.calls == []


class Response:
    def __init__(self, status=200, chunks=(b"x",), headers=None):
        self.status_code, self.chunks, self.headers, self.closed = status, chunks, headers or {}, False

    def iter_content(self, _n):
        yield from self.chunks

    def close(self):
        self.closed = True


def http(response):
    h, seen = M.Http(), []

    class S:
        def request(self, method, url, **kw):
            seen.append(kw)
            return response

    h._get = lambda: S()
    return h, seen


def test_http_sends_an_honest_agent_and_nothing_else():
    h, seen = http(Response())
    assert h("GET", "https://a.example/", max_bytes=9) == (200, {}, b"x")
    assert seen[0]["headers"] == {"User-Agent": M.USER_AGENT, "Accept": "*/*"} and seen[0]["allow_redirects"] is False
    assert M.USER_AGENT.startswith("COZONE/")


def test_http_session_keeps_no_cookies_and_no_environment(monkeypatch):
    s = M.Http()._get()
    assert s.trust_env is False and not dict(s.headers)
    from http.cookiejar import DefaultCookiePolicy
    assert isinstance(s.cookies._policy, DefaultCookiePolicy) and s.cookies._policy.allowed_domains() == ()


@pytest.mark.parametrize("url", ["http://a.example/", "https://u:p@a.example/", "https://u@a.example/", "https:///x", "ftp://a.example/"])
def test_http_refuses_the_address_before_a_request(url):
    h, seen = http(Response())
    assert kind(lambda: h("GET", url, max_bytes=9)) == "unsafe" and seen == []


@pytest.mark.parametrize("host", ["127.0.0.1", "10.0.0.1", "[::1]", "169.254.169.254", "localhost"])
def test_http_never_connects_to_private_addresses(host):
    assert kind(lambda: M.Http()("GET", f"https://{host}:9/x", max_bytes=9)) in ("unsafe", "network")


def test_http_bounds_size_and_cancel_and_closes():
    r = Response(chunks=(b"x" * 8, b"y" * 8))
    h, _ = http(r)
    assert kind(lambda: h("GET", "https://a.example/", max_bytes=15)) == "too_large" and r.closed
    flags = iter([False, False, True])
    r = Response(chunks=(b"x", b"y"))
    h, _ = http(r)
    assert kind(lambda: h("GET", "https://a.example/", max_bytes=99, cancel=lambda: next(flags))) == "cancelled" and r.closed


def test_reporter_is_bounded_swallows_failures_and_stops():
    gate, seen = threading.Event(), []

    def slow(method, url, **kw):
        seen.append((method, url))
        gate.wait(5)
        raise RuntimeError("down")

    r = M._Reporter(slow)
    for i in range(200):
        r.put({"url": str(i)})
    assert len(r._queue) <= 64
    r.close()
    gate.set()
    r._thread.join(5)
    assert not r._thread.is_alive() and all(x == ("POST", M.REPORT) for x in seen)
    r.put({})
    assert not r._queue


# ---------------------------------------------------------------- downloads
class Settings:
    out_dir = ""

    def proxy_for(self, platform):
        return None


class Sched:
    def __init__(self):
        self.specs = []

    def try_add(self, spec):
        if any(s.url == spec.url for s in self.specs):
            return None
        self.specs.append(spec)
        return spec


def test_enqueue_states_and_external_chapters(tmp_path):
    store, sched, settings = ComicStore(tmp_path / "s"), Sched(), Settings()
    settings.out_dir = str(tmp_path / "out")
    chapters = [C.Chapter(ID, "第 1 话", pages=2), C.Chapter(ID2, "外站", pages=0, external_url="https://x")]
    assert D.enqueue(store, sched, settings, "m", chapters) == (1, 0, 1)
    spec = sched.specs[0]
    assert (spec.url, spec.platform, spec.folder_hint) == (f"https://mangadex.org/chapter/{ID}", "sites", D.HINT)
    assert spec.from_json(spec.to_json()).folder_hint == D.HINT                 # a restart keeps the marker
    assert D.state(store, ID).state == "missing" and D.state(store, ID2).state == "none"
    folder = D.folder(settings.out_dir, ID)
    folder.mkdir(parents=True)
    (folder / "0001.png").write_bytes(png())
    assert (D.state(store, ID).state, D.state(store, ID).found) == ("partial", 1)
    assert D.enqueue(store, sched, settings, "m", chapters[:1]) == (0, 1, 0)
    (folder / "0003.png").write_bytes(png())                                    # not one of the two pages
    assert D.state(store, ID).state == "partial"
    (folder / "0002.png").write_bytes(png())
    assert D.state(store, ID).state == "ready"
    sched.specs.clear()
    assert D.enqueue(store, sched, settings, "m", chapters[:1]) == (0, 1, 0) and not sched.specs
    folder.rename(tmp_path / "moved")
    assert D.state(store, ID).state == "missing"


@pytest.mark.parametrize("bad", ["", "..", "../" + ID, ID + "x"])
def test_folder_and_link_take_plain_ids_only(bad):
    with pytest.raises(ValueError):
        D.folder("C:/x", bad)
    with pytest.raises(ValueError):
        D.chapter_link(bad)


@pytest.mark.parametrize("hint, cat, comic", [(D.HINT, "mangadex", True), ("", "mangadex", False), (D.HINT, "other", False)])
def test_only_a_marked_mangadex_task_gets_the_fixed_folder(monkeypatch, hint, cat, comic):
    from types import SimpleNamespace

    from cozone.engines import gdl_runner, sites_engine as S

    seen = {}
    monkeypatch.setattr(gdl_runner, "run_gallery_dl", lambda *a, **kw: seen.update(kw) or 0)
    monkeypatch.setattr(S, "_gdl_category", lambda _u: cat)
    engine = S.SitesEngine()
    monkeypatch.setattr(S.SitesEngine, "_ytdl_opts", lambda *a, **kw: {})
    spec = SimpleNamespace(url="https://mangadex.org/chapter/x", folder_hint=hint)
    engine._gallery_dl(spec, SimpleNamespace(ok=0, skip=0), "mangadex.org")
    want = ["sites", "mangadex.org", "comic", "{chapter_id}"] if comic else ["sites", "mangadex.org", S.AUTHOR]
    assert seen["directory"] == want and seen["filename"] == (D.FILENAME if comic else None)


def test_gallery_dl_builds_the_folder_this_module_looks_into(tmp_path):
    from gallery_dl import config
    from gallery_dl.extractor import mangadex
    from gallery_dl.path import PathFormat

    config.clear()
    config.set((), "base-directory", str(tmp_path))
    config.set(("extractor",), "directory", ["sites", D.SITE, *D.FOLDER])
    config.set(("extractor",), "filename", D.FILENAME)
    try:
        ex = mangadex.MangadexChapterExtractor.from_url(D.chapter_link(ID))
        ex.initialize = lambda: None
        pf = PathFormat(ex)
        kw = {"category": "mangadex", "chapter_id": ID, "page": 7, "extension": "png", "filename": "x"}
        pf.set_directory(kw)
        pf.set_filename(kw)
        pf.build_path()
        assert pf.realpath.replace("/", "\\").removeprefix("\\\\?\\") == str(D.folder(str(tmp_path), ID) / "0007.png")
    finally:
        config.clear()


def test_importing_the_core_pulls_in_neither_qt_nor_requests():
    import subprocess
    import sys

    code = ("import sys\nimport cozone.core.comic_mangadex, cozone.core.comic_local, cozone.core.comic_models\n"
            "print([m for m in ('PySide6', 'requests', 'gallery_dl') if m in sys.modules])")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert out.stdout.strip() == "[]", out.stderr


def test_time_is_not_spent_on_large_folders(tmp_path):
    for i in range(1500):
        (tmp_path / f"{i}.png").write_bytes(b"")
    t = time.perf_counter()
    assert len(L.page_names(tmp_path)) == 1500 and time.perf_counter() - t < 5


# ---------------------------------------------------------------- v0.93.1: what opens at once
def rel(i):
    return {"id": ID, "attributes": {}, "relationships": [{"type": "manga", "id": i}]}


def test_without_words_the_newest_chapters_readable_here_decide_the_works():
    s, net, _ = source(ok(data=[rel(ID2), rel(ID), rel(ID2), rel("bad")], total=500), ok(data=[manga(ID), manga(ID2)], total=2))
    r = s.search("", 1, GO)
    assert [i.id for i in r.items] == [ID2, ID] and r.has_next
    feed, works = net.calls[0][1], net.calls[1][1]
    assert "/chapter?" in feed and all(f"{k}=0" in feed for k, _v in M.ONLY_HERE) and "translatedLanguage%5B%5D=en" not in feed
    assert works.count("ids%5B%5D") == 2 and works.count("excludedTags") == 2


def test_browsing_drops_blocked_tags_and_survives_an_empty_feed():
    s, net, _ = source(ok(data=[rel(ID)], total=1), ok(data=[manga(ID, tags=[LOLI])], total=1))
    assert s.search("", 1, GO).items == []
    s, net, _ = source(ok(data=[], total=0))
    assert s.search("", 1, GO).items == [] and len(net.calls) == 1


def test_english_only_browses_english():
    s, net, _ = source(ok(data=[], total=0))
    s.languages = ("en",)
    s.search("", 1, GO)
    assert "translatedLanguage%5B%5D=en" in net.calls[0][1]


def test_chapters_are_chinese_and_here_first_then_wider():
    s, net, _ = source(ok(data=[chapter(ID)], total=250), ok(data=[chapter(ID2)], total=250))
    s.chapters(ID, 1, GO)
    assert s.chapters(ID, 2, GO).has_next
    assert all("includeExternalUrl=0" in c[1] and "=en" not in c[1] for c in net.calls) and len(net.calls) == 2
    s, net, _ = source(ok(data=[], total=0), ok(data=[], total=0), ok(data=[chapter(ID, "https://pub.example/1", 0)], total=1))
    assert s.chapters(ID, 1, GO).chapters[0].external_url
    assert ["includeExternalUrl" in c[1] for c in net.calls] == [True, True, False]


def test_the_kept_choice_belongs_to_the_languages_it_was_made_for():
    s, net, _ = source(ok(data=[chapter(ID)], total=1), ok(data=[chapter(ID)], total=1))
    s.chapters(ID, 1, GO)
    s.languages = ("en",)
    s.chapters(ID, 1, GO)
    assert "translatedLanguage%5B%5D=en" in net.calls[1][1]
