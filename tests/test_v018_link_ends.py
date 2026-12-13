"""Independent v0.18 paste examples and a narrow declaration helper for older behavior pins."""
import re
import hashlib
from urllib.parse import urlsplit

import pytest

from cozone.core import platforms as PF
from cozone.core.router import extract_urls

IG = "https://www.instagram.com/p/AbCdEfGhI/?igsh=YWJjZA=="
X = "https://x.com/alice/status/123"
MAGNET = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"


def archive_wrapper_declared_v018(old, new, *, text):
    """Protect only literal archive snapshots, then let the frozen parser judge all other source text.

    Masking a snapshot makes its nested scheme invisible to the reference parser; equal snapshots share a
    sentinel, so duplicate removal is checked as well. Candidate product parsing is never called here.
    """
    from tests.test_contracts_v017_platforms import ref_links

    bare = r'(?<![\w.@/=:%-])(?:www\.)?web\.archive\.org/web/[^/\s<>]+/(?=https?://)'
    if not re.search(bare, text, re.I):
        return None
    wrapper = re.compile(r'(?<![\w.@/=:%-])(?:https?://)?(?:www\.)?web\.archive\.org/web/[^/\s<>]+/'
                         r'https?://[^\s<>"\'，。！？、【】（）；：…「」『』《》“”‘’〈〉｜'
                         r'\u200b\u200c\u200d\u2060\ufeff\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF]*', re.I)
    sentinels = {}

    def mask(match):
        value = match.group(0)
        outer = re.match(r'(?:https?://)?(?:www\.)?web\.archive\.org/web/[^/\s<>]+/', value, re.I)
        inner_start = outer.end()
        cut = len(value)
        for scheme in re.finditer(r'https?://', value[inner_start:], re.I):
            if scheme.start() == 0:
                continue
            pos = inner_start + scheme.start()
            prefix = value[:pos]
            padded = value[pos - 1] == '=' and '?' in prefix and re.split(r'[?&]', prefix)[-1].count('=') >= 2
            if value[pos - 1] not in '=:' or padded:
                cut = pos
                break
        repeated = re.search(bare, value[inner_start:], re.I)
        if repeated:
            cut = min(cut, inner_start + repeated.start())
        tail = value[cut:]
        value = value[:cut].rstrip('.,;)|!?([{&+')
        for close, opening in ((']', '['), ('}', '{')):
            while value.endswith(close) and value.count(close) > value.count(opening):
                value = value[:-1]
        if not value.lower().startswith(('https://', 'http://')):
            value = 'https://' + value
        if value not in sentinels:
            sentinels[value] = 'https://archive-wrapper.invalid/pin' + hashlib.sha256(value.encode()).hexdigest()
        return sentinels[value] + (' ' + tail if tail else '')

    masked = wrapper.sub(mask, text)
    mapped = [sentinels.get(value, value) for value in new]
    reference = ref_links(masked)
    # The frozen splitter handles schemes only. Preserve an old generic bare URL when an entire source line
    # literally spells it; this does not expose any URL hidden inside a masked archive wrapper.
    lines = {line.strip().rstrip('.,;)') for line in masked.splitlines()}
    for value in old:
        bare_value = re.sub(r'^https?://', '', value, flags=re.I)
        if bare_value in lines and value not in reference:
            reference.append(value)
    return link_ends_declared_v018(reference, mapped, text=masked)


def link_ends_declared_v018(old, new, *, text=None):
    """Only the announced boundary transformations, independently of router.extract_urls.

    The optional original text also permits newly recognised descriptor-owned bare hosts.  This helper never
    excuses a classify/key change; the pins compare those separately.
    """
    from tests.test_contracts_v017_platforms import ref_links

    if len(new) != len(set(new)):
        return False  # extract_urls returns each URL once; set equality must not erase duplicate mutations.
    if text is not None:
        archive = archive_wrapper_declared_v018(old, new, text=text)
        if archive is not None:
            return archive
        # An invalid magnet may swallow an independently delimited HTTP URL in v0.17. Erase only that invalid
        # prefix, preserving all other source text, and require the frozen parser to derive every recovered URL.
        invalid = re.compile(r'magnet:\?[^\s<>"\']+?(?:[,;|，；。\u200b]|[）】」』》][^\s<>"\']*?)(?=https?://)', re.I)
        def remove_invalid(match):
            prefix = match.group(0)
            header = re.search(r'[?&]xt(?:\.\d+)?=urn:bt(?:ih|mh):', prefix, re.I)
            return '' if not header and not ref_links(prefix) else prefix

        restored = invalid.sub(remove_invalid, text)
        if restored != text:
            return link_ends_declared_v018(ref_links(restored), new, text=restored)
    transformed = []
    projected = {}
    links = list(old)
    while links:
        raw_u = u = links.pop(0)
        merged_sources = [raw_u]
        if (re.fullmatch(r"https?://web\.archive\.org/web/[^/]+/", u, re.I) and links
                and (text is None or u + links[0] in text)):
            if text is not None and re.search(re.escape(u) + r"(?!https?://)", text, re.I):
                if u not in transformed:
                    transformed.append(u)
                projected.setdefault(raw_u, []).append(u)
            nxt_u = links.pop(0)
            u += nxt_u
            merged_sources.append(nxt_u)
        chunks = (re.split(r"(?<=[^=:])(?=https?://)", u, flags=re.I)
                  if u.lower().startswith("magnet:") else ref_links(u))
        merged = []
        for chunk in chunks:
            if (merged and re.fullmatch(r"https?://web\.archive\.org/web/[^/]+/", merged[-1], re.I)
                    and (text is None or merged[-1] + chunk in text)):
                merged[-1] += chunk
            else:
                merged.append(chunk)
        chunks = merged
        chunks = [piece for chunk in chunks for piece in
                  (re.split(r"(?<==)(?=https?://|magnet:\?)", chunk)
                   if re.search(r"[?&][^&]*==https?://", chunk) else [chunk])]
        for chunk in chunks:
            magnet = chunk.lower().startswith("magnet:")
            chunk = chunk.rstrip(".,;:!?。，；：！？、…|\u200b\u200c\u200d\u2060\ufeff" if magnet
                                 else ".,;)|!?([{&+\u200b\u200c\u200d\u2060\ufeff")
            if chunk in ("https://youtu.be/", "https://music.youtube.com/") and chunk not in (text or ""):
                continue
            pairs = {"]": "[", "}": "{", "）": "（", "】": "【", "」": "「", "』": "『", "》": "《"}
            while chunk and chunk[-1] in pairs and chunk.count(chunk[-1]) > chunk.count(pairs[chunk[-1]]):
                chunk = chunk[:-1]
            try:
                host = (urlsplit(chunk).hostname or "").removeprefix("www.")
            except ValueError:
                host = ""
            p = next((p for p in PF.REGISTRY if host in p.hosts or host in p.short_hosts
                      or any(host == d or host.endswith("." + d) for d in p.domains)), None)
            if p is not None and p.ascii_links:
                i = max(chunk.rfind(c) for c in "/?#&=") + 1
                chunk = chunk[:i] + re.split(r"[^\x00-\x7f]", chunk[i:], maxsplit=1)[0]
                chunk = chunk.rstrip(".,;)|!?([{&+")
            if chunk:
                for src_u in merged_sources:
                    projected.setdefault(src_u, []).append(chunk)
            if chunk and chunk not in transformed:
                transformed.append(chunk)
    # An unchanged projection needs no new ordering claim, but announced splits must still happen.
    # List-only callers retain the older abstract boundary contract.
    if transformed == new and (new == old or text is None):
        return True
    if text is None:
        return False
    # A new bare link must literally occur in the original text outside any old URL; no arbitrary new link allowed.
    extras = [u for u in new if u not in transformed]
    extra_positions = {}
    for u in extras:
        bare = re.sub(r"^https?://", "", u, flags=re.I)
        host = (urlsplit(u).hostname or "").removeprefix("www.")
        known = any(host in p.hosts or host in p.short_hosts or any(host == d or host.endswith("." + d)
                    for d in p.domains) for p in PF.REGISTRY)
        before = (r"(?<![0-9A-Za-z_.@/:%-])" if bare.startswith(("youtu.be/", "music.youtube.com/"))
                  else r"(?<![\w.@/=:])")
        matches = list(re.finditer(before + re.escape(bare), text))
        stop = r"[\s<>\"'，。！？、【】（）；：…「」『』《》“”‘’〈〉｜\u200b\u200c\u200d\u2060\ufeff]"
        ascii_owner = any(p.ascii_links and (host in p.hosts or host in p.short_hosts
                          or any(host == d or host.endswith("." + d) for d in p.domains)) for p in PF.REGISTRY)
        matches = [m for m in matches if not text[m.end():]
                   or text[m.end():].lower().startswith(("https://", "http://", "magnet:?"))
                   or re.match(r"[.,;)|!?\]}\[({&+]*(?:https?://|magnet:\?)", text[m.end():], re.I)
                   or (ascii_owner and re.match(r"[.,;|!?&+]*[^\x00-\x7f]", text[m.end():]))
                   or re.match(r"(?:" + stop + r"|[.,;)|!?\]}\[({&+]+(?:$|" + stop + r"))", text[m.end():])]
        # A bare name in a retained URL's query is not a separate link. An external occurrence can still count.
        matches = [m for m in matches if not any(
            o.start() <= m.start() < o.end()
            for outer in new if outer != u
            for o in re.finditer(re.escape(outer), text))]
        if not known or not matches:
            return False
        extra_positions[u] = matches[0].start()
    if set(new) != set(transformed + extras):
        return False
    # v0.18 keeps source order for newly recognised bare hosts too; no unexplained reorder is permitted.
    def position(u):
        if u in extra_positions:
            return extra_positions[u]
        for m in re.finditer(re.escape(u), text):
            nested = False
            for outer in old:
                pieces = ref_links(outer)
                snapshot = re.match(r"https?://web\.archive\.org/web/[^/]+/(?=https?://)", u, re.I)
                if (len(outer) <= len(u) or u not in outer or u in projected.get(outer, ())
                        or (snapshot and snapshot.group(0) in pieces)):
                    continue
                for o in re.finditer(re.escape(outer), text):
                    inside = o.start() <= m.start() and m.end() <= o.end()
                    padding = bool(re.search(r"[?&][^&]*==$", text[o.start():m.start()]))
                    nested = nested or (inside and not padding)
            if not nested:
                return m.start()
        bare = re.sub(r"^https?://", "", u, flags=re.I)
        before = (r"(?<![0-9A-Za-z_.@/:%-])" if bare.startswith(("youtu.be/", "music.youtube.com/"))
                  else r"(?<![\w.@/=:])")
        match = re.search(before + re.escape(bare), text)
        return match.start() if match else -1

    return all(position(u) >= 0 for u in new) and new == sorted(new, key=position)


@pytest.mark.parametrize("text,want", [
    (IG + X, [IG, X]), (IG + "magnet:?xt=urn:btih:" + "0" * 40, [IG, "magnet:?xt=urn:btih:" + "0" * 40]),
    (f"[{X}]({X})", [X]), (X + "&", [X]), (X + "+", [X]), (X + "([", [X]),
    (X + "复制这条链接", [X]), ("https://weibo.com/n/央视新闻", ["https://weibo.com/n/央视新闻"]),
    ("https://example.com/日本語", ["https://example.com/日本語"]),
    ("https://www.youtube.com/@日本語", ["https://www.youtube.com/@日本語"]),
    (MAGNET + "；" + X, [MAGNET, X]), (MAGNET + "😆" + X, [MAGNET, X]),
    (MAGNET + "\u200b" + X, [MAGNET, X]), (MAGNET + "|【", [MAGNET]),
    ("看看 bsky.app/profile/alice.example", ["https://bsky.app/profile/alice.example"]),
    ("我在 x.com 上看到的", []), ("abc@x.com/alice", []), ("x.com", []),
    ("https://google.com/url?q=x.com/alice", ["https://google.com/url?q=x.com/alice"]),
    ("www.instagram.com/nasa/https://x.com/alice", ["https://www.instagram.com/nasa/", "https://x.com/alice"]),
    ("file.txt/abc readme.md/x", []),
])
def test_link_shapes(text, want):
    assert extract_urls(text) == want
    for u in want:
        assert extract_urls(u) == [u]


@pytest.mark.parametrize("link", [
    "https://example.com/go?url=https://x.com/alice", "https://google.com/url?q=https://x.com/alice",
    "https://example.com/?redirect_after_login=https://x.com/alice", MAGNET + "&tr=http://tracker.example/announce",
    "https://l.facebook.com/l.php?u=https://www.instagram.com/p/AbCdEfGhI/",
    "https://web.archive.org/web/2024/https://www.instagram.com/p/AbCdEfGhI/",
])
def test_embedded_urls_are_whole(link):
    assert extract_urls(link) == [link]


def test_pinterest_japanese_board_is_never_shortened_to_a_profile():
    for suffix in ("", "/"):
        u = "https://www.pinterest.jp/hanako/お気に入り" + suffix
        assert extract_urls(u) == [u]


@pytest.mark.parametrize("platform,bare", [
    ("bluesky", "bsky.app/profile/alice.example"), ("niconico", "nicovideo.jp/watch/sm9"),
    ("niconico", "nico.ms/sm9"), ("pinterest", "pin.it/abc"), ("twitch", "clips.twitch.tv/Slug"),
    ("tumblr", "staff.tumblr.com/post/123/title"), ("bilibili", "space.bilibili.com/123"),
    ("douyin", "v.douyin.com/abc"), ("tiktok", "vm.tiktok.com/abc"), ("x", "t.co/abc"),
])
def test_descriptor_owned_bare_hosts_in_share_prose(platform, bare):
    if not PF.builtin(platform):
        pytest.skip("platform is deliberately switched off")
    assert extract_urls("看看 " + bare + " 分享给你") == ["https://" + bare]


def test_boundary_declaration_never_excuses_lost_or_invented_links():
    old, new = [IG + X], [IG, X]
    assert link_ends_declared_v018(old, new, text=IG + X)
    for broken in ([], [IG], [IG, X + "x"], [IG, X, "https://invented.example/a"]):
        assert not link_ends_declared_v018(old, broken, text=IG + X)
    archive = 'https://web.archive.org/web/2024/https://www.instagram.com/p/AbCdEfGhI/'
    source = 'https://{host}.test/{n,' + archive
    old = [source]  # v0.15 keeps the whole malformed-host prefix glued to the archive link
    want = ['https://{host}.test/{n', archive]
    assert link_ends_declared_v018(old, want, text=source)
    assert not link_ends_declared_v018(old, [archive], text=source)
    assert not link_ends_declared_v018(old, want[::-1], text=source)
    embedded = 'https://example.com/go?url=' + archive
    assert not link_ends_declared_v018([embedded], ['https://example.com/go?url=', archive], text=embedded)
    invalid = 'magnet:?dn=no-hash，https://files.example/photo.jpg'
    assert link_ends_declared_v018([], ['https://files.example/photo.jpg'], text=invalid)
    assert not link_ends_declared_v018([], ['https://invented.example/photo.jpg'], text=invalid)
    wrapped_invalid = '看看（magnet:?dn=only-a-name&tr=udp://t.example:1）！还有https://pbs.twimg.com/media/E2E{t[。'
    assert link_ends_declared_v018([], ['https://pbs.twimg.com/media/E2E{t'], text=wrapped_invalid)
    assert not link_ends_declared_v018([], ['https://invented.example/photo.jpg'], text=wrapped_invalid)


def test_paired_share_corpus_drops_no_link():
    links = [IG, X, "https://www.instagram.com/alice/", "https://www.tiktok.com/@alice/video/123",
             "https://weibo.com/u/1234567890", "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
             "https://bsky.app/profile/alice.example", "https://v.douyin.com/abc/", "https://b23.tv/abc",
             "https://vm.tiktok.com/abc/", "https://t.cn/a", "https://t.co/a", "http://xhslink.com/o/abc",
             "https://www.xiaohongshu.com/explore/123?xsec_token=abc%3D", "https://www.threads.com/@alice/post/abc",
             "https://www.threads.net/@alice", "https://www.douyin.com/video/123", "https://www.douyin.com/user/abc",
             "https://space.bilibili.com/123", "https://www.bilibili.com/video/BV1xx411c7mD",
             "https://m.weibo.cn/status/123", "https://weibo.com/n/央视新闻", "https://youtu.be/dQw4w9WgXcQ",
             "https://music.youtube.com/watch?v=dQw4w9WgXcQ", "https://www.youtube.com/@alice/videos",
             "https://www.youtube.com/playlist?list=PLabc", "https://www.nicovideo.jp/watch/sm9", "https://nico.ms/sm9",
             "https://pin.it/a", "https://www.pinterest.jp/hanako/お気に入り/", "https://clips.twitch.tv/Slug",
             "https://staff.tumblr.com/post/123/title", "https://example.com/a.jpg", "http://127.0.0.1:8080/a/b",
             "https://vimeo.com/123456789", "https://example.com/a(b)c"]
    separators = ("", ",", ";", "|", "，", "；", "😆", "\u200b", "&", "+", " ", "\n", "\t",
                  "。", "！", "？", "、", "【", "（", "：")
    assert len(links) == 36 and len(separators) == 20
    for u in links:
        for v in links:
            if u == v:
                continue
            for sep in separators:
                want = [u, v]
                assert extract_urls(u + sep + v) == want, (u, sep, v)



@pytest.mark.parametrize("text,old,want", [
    ("www.threads.com/@newname\nhttps://web.archive.org/web/2024/\n  www.threads.com/@newname  ",
     ["https://web.archive.org/web/2024/", "https://www.threads.com/@newname"],
     ["https://www.threads.com/@newname", "https://web.archive.org/web/2024/"]),
    ("www.threads.com/@newname\nhttps://web.archive.org/web/2024/\n" + IG + "\nwww.threads.com/@newname",
     ["https://web.archive.org/web/2024/", IG, "https://www.threads.com/@newname"],
     ["https://www.threads.com/@newname", "https://web.archive.org/web/2024/", IG]),
    ("https://web.archive.org/web/2024/\n" + IG,
     ["https://web.archive.org/web/2024/", IG], ["https://web.archive.org/web/2024/", IG]),
    ("https://web.archive.org/web/2024/ " + IG,
     ["https://web.archive.org/web/2024/", IG], ["https://web.archive.org/web/2024/", IG]),
    ("https://web.archive.org/web/2024/" + IG,
     ["https://web.archive.org/web/2024/", IG], ["https://web.archive.org/web/2024/" + IG]),
    (("https://web.archive.org/web/2024/" + IG + "\n") * 2,
     ["https://web.archive.org/web/2024/", IG], ["https://web.archive.org/web/2024/" + IG]),
    ("(see https://web.archive.org/web/2024/) and [https://web.archive.org/web/2024/" + IG + "]",
     ["https://web.archive.org/web/2024/", IG],
     ["https://web.archive.org/web/2024/", "https://web.archive.org/web/2024/" + IG]),
])
def test_archive_declaration_requires_literal_adjacency_and_first_source_order(text, old, want):
    assert link_ends_declared_v018(old, want, text=text)
    broken = [[], want[:-1], want + [X], [u + "invented" for u in want]]
    if len(want) > 1:
        broken += [want[::-1], ["".join(old)]]
    else:
        broken += [old]
    for bad in broken:
        if bad != old:  # An unchanged result needs no behavioral declaration.
            assert not link_ends_declared_v018(old, bad, text=text), bad


def test_archive_declaration_without_text_keeps_only_its_abstract_list_contract():
    # List-only callers cannot prove source adjacency or order. Keep the existing abstract boundary contract;
    # text-bearing behavior pins above must supply the original source and enforce both dimensions.
    prefix = "https://web.archive.org/web/2024/"
    assert link_ends_declared_v018([prefix, IG], [prefix + IG])
    assert not link_ends_declared_v018([prefix, IG], [])
    assert not link_ends_declared_v018([prefix, IG], [prefix + X])


def test_unchanged_link_projection_needs_no_source_transformation_declaration():
    old = ["https://web.archive.org/web/2024/", IG]
    assert link_ends_declared_v018(old, old, text="www.threads.com/@newname")


def test_declaration_refuses_duplicate_result_urls():
    old, text = [IG + X], IG + X
    assert link_ends_declared_v018(old, [IG, X], text=text)
    assert not link_ends_declared_v018(old, [IG, X, X], text=text)
    assert not link_ends_declared_v018(old, [IG, IG, X], text=text)


def test_declaration_refuses_bare_url_covered_by_a_retained_outer_url():
    outer = 'https://example.com/go?msg=hello,x.com/alice'
    assert extract_urls(outer) == [outer]
    assert not link_ends_declared_v018([outer], [outer, 'https://x.com/alice'], text=outer)


def test_declaration_uses_first_uncovered_bare_occurrence_for_source_order():
    outer = 'https://example.com/go?msg=hello,x.com/alice'
    text = outer + '\n' + X + '\n分享 x.com/alice '
    want = [outer, X, 'https://x.com/alice']
    assert extract_urls(text) == want
    assert link_ends_declared_v018([outer, X], want, text=text)
    assert not link_ends_declared_v018([outer, X], [outer, 'https://x.com/alice', X], text=text)


def test_declaration_skips_prefix_occurrence_inside_retained_outer_link():
    prefix_magnet = MAGNET + "&dn={quote(name"
    outer_magnet = prefix_magnet + ")"
    text = f"(see {prefix_magnet}) and [{X}(]; {prefix_magnet}."
    old = [outer_magnet, X + "(]", prefix_magnet]
    want = [outer_magnet, X, prefix_magnet]
    assert extract_urls(text) == want
    assert link_ends_declared_v018(old, want, text=text)
    assert not link_ends_declared_v018(old, [prefix_magnet, X, outer_magnet], text=text)
    assert not link_ends_declared_v018(old, [outer_magnet, prefix_magnet, X], text=text)
    trimmed_text = "=" + MAGNET + "|"
    assert link_ends_declared_v018([MAGNET + "|"], [MAGNET], text=trimmed_text)
