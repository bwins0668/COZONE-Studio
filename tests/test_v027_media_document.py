"""Behavioral oracles for bounded document discovery; all data is synthetic."""
import builtins
import json
import socket
import subprocess

import pytest

from cozone.core.media_document import MAX_BODY_BYTES, discover_document

PAGE = "https://page.example.test/section/article"


def by_url(result):
    return {row.url: row for row in result.candidates}


def test_html_media_context_types_and_non_media_navigation():
    result = discover_document('''<!DOCTYPE html><title>Public lesson</title>
        <video><source src="../film.mp4"><track src="/zh.vtt" label="中文"></video>
        <audio><source src="/listen?id=1" type="audio/mpeg"></audio>
        <picture><source srcset="/poster.webp 1x, /poster-2.webp 2x"></picture>
        <a href="/handout.pdf">Notes</a><a href="/about">About</a>
        <script src="/app.js"></script><link rel="stylesheet" href="/app.css">''', PAGE)
    rows = by_url(result)
    assert {url.rsplit("/", 1)[-1]: row.kind for url, row in rows.items()} == {
        "film.mp4": "video", "zh.vtt": "subtitle", "listen?id=1": "audio",
        "poster.webp": "image", "poster-2.webp": "image", "handout.pdf": "document"}
    assert rows["https://page.example.test/zh.vtt"].title == "中文"
    assert rows["https://page.example.test/film.mp4"].title == "Public lesson"
    assert all(row.source_url == PAGE for row in rows.values())
    assert not result.warnings and not result.truncated


def test_signed_query_html_entities_are_decoded_once_and_provenance_merges():
    result = discover_document('''<audio src="https://cdn.example.test/a.m4a?token=SECRET&amp;expires=1"></audio>
        <a href="https://cdn.example.test/a.m4a?token=SECRET&amp;expires=1#play">same</a>''', PAGE)
    assert len(result.candidates) == 1
    candidate = result.candidates[0]
    assert candidate.url == "https://cdn.example.test/a.m4a?token=SECRET&expires=1"
    assert set(candidate.evidence) == {"document:html5", "document:link"}
    assert "SECRET" not in json.dumps(candidate.to_dict(redact=True))
    double = discover_document('<audio src="/a.m4a?x=1&amp;amp;y=2"></audio>', PAGE)
    assert double.candidates[0].url.endswith("?x=1&amp;y=2")


def test_first_base_and_original_page_provenance_are_preserved():
    result = discover_document('''<base href="https://cdn.example.test/assets/">
        <base href="https://other.example.test/"><video src="ep.mp4"></video>''', PAGE)
    assert result.candidates[0].url == "https://cdn.example.test/assets/ep.mp4"
    assert result.candidates[0].source_url == PAGE


@pytest.mark.parametrize("base", ["javascript:alert(1)", "file:///C:/secret/", "data:text/plain,no"])
def test_invalid_base_never_changes_scheme_or_promotes_unsafe_source(base):
    result = discover_document(f'<base href="{base}"><video src="ep.mp4"></video>', PAGE)
    assert result.candidates[0].url == "https://page.example.test/section/ep.mp4"


def test_duplicate_html_attribute_follows_first_dom_attribute():
    result = discover_document('<video src="/first.mp4" src="/second.mp4"></video>', PAGE)
    assert [row.url for row in result.candidates] == ["https://page.example.test/first.mp4"]


def test_opengraph_and_unicode_title_do_not_require_url_extensions():
    title = "公开课程" * 250
    result = discover_document(f'<meta property="og:title" content="{title}">'
                              '<meta property="og:audio" content="/signed?id=1">', PAGE)
    assert len(result.candidates) == 1 and result.candidates[0].kind == "audio"
    assert result.candidates[0].url == "https://page.example.test/signed?id=1"
    assert 0 < len(result.candidates[0].title.encode("utf-8")) <= 768


def test_jsonld_content_embed_graph_and_author_are_distinct():
    data = {"@graph": [
        {"@type": "VideoObject", "name": "Lecture", "contentUrl": "/film.mp4",
         "embedUrl": "https://player.example.test/watch/1",
         "author": {"@type": "Person", "url": "https://author.example.test/profile"}},
        {"@type": "https://schema.org/AudioObject", "contentUrl": "/talk?id=1"},
        {"@type": "Article", "url": "/news"}]}
    result = discover_document('<script type="application/ld+json">' + json.dumps(data) + '</script>', PAGE)
    rows = by_url(result)
    assert set(rows) == {"https://page.example.test/film.mp4", "https://player.example.test/watch/1",
                         "https://page.example.test/talk?id=1"}
    assert rows["https://player.example.test/watch/1"].requires_resolution
    assert not rows["https://player.example.test/watch/1"].downloadable
    assert not rows["https://page.example.test/film.mp4"].requires_resolution
    assert rows["https://page.example.test/talk?id=1"].kind == "audio"


def test_bounded_json_media_fields_without_scanning_arbitrary_javascript_urls():
    script = '''<script>const tracker = "https://ads.example.test/advert.mp4";
        arbitraryCode("https://assets.example.test/other.mp4");</script>
        <script type="application/json">{"video_url":"/stream.mp4",
        "navigation":{"url":"/about"},"tracking":"https://metrics.example.test/pixel",
        "sources":[{"url":"/manifest.m3u8"}]}</script>'''
    result = discover_document(script, PAGE)
    assert {(row.url, row.kind) for row in result.candidates} == {
        ("https://page.example.test/stream.mp4", "video"),
        ("https://page.example.test/manifest.m3u8", "hls")}


@pytest.mark.parametrize("prefix", ["window.__INITIAL_STATE__", "const __NEXT_DATA__", "var __DATA__"])
def test_known_json_state_assignment_is_parsed_but_never_executed(prefix):
    result = discover_document(f'<script>{prefix} = {{"audio_url":"/talk.m4a"}};</script>', PAGE)
    assert len(result.candidates) == 1 and result.candidates[0].kind == "audio"
    expression = discover_document('<script>window.__DATA__ = evil("https://e.test/a.mp4");</script>', PAGE)
    assert not expression.candidates and "invalid_embedded_json" in expression.warnings


def test_application_json_mime_and_media_array():
    body = json.dumps({"@type": "AudioObject", "contentUrl": ["/one", "/two"], "mime": "audio/mpeg"})
    result = discover_document(body.encode(), PAGE, "application/json; charset=utf-8")
    assert [(row.url, row.kind) for row in result.candidates] == [
        ("https://page.example.test/one", "audio"), ("https://page.example.test/two", "audio")]


def test_jsonld_posters_and_thumbnail_arrays_do_not_inherit_video_mime_or_kind():
    body = json.dumps({"@type": "VideoObject", "encodingFormat": "video/mp4", "contentUrl": "/film.mp4",
                       "poster": "/poster.webp", "thumbnailUrl": ["/one.png", "/two.jpg"]})
    rows = by_url(discover_document(body, PAGE, 'application/ld+json'))
    assert rows['https://page.example.test/film.mp4'].mime == 'video/mp4'
    images = [row for row in rows.values() if row.kind == 'image']
    assert len(images) == 3 and all(row.mime == '' for row in images)


def test_declared_drm_or_live_is_observed_and_not_directly_downloadable():
    body = json.dumps({"videos": [
        {"url": "/protected.mp4", "drm": {"widevine": True}},
        {"url": "/live.mp4", "isLiveBroadcast": True}]})
    result = discover_document(body, PAGE, "application/json")
    assert len(result.candidates) == 2 and all(not row.downloadable for row in result.candidates)
    assert any(row.drm for row in result.candidates) and any(row.live for row in result.candidates)


def test_tencent_iframe_becomes_an_explicit_extractor_proposal():
    result = discover_document('''<iframe src="https://v.qq.com/txp/iframe/player.html?vid=A1234567890"></iframe>
        <iframe src="https://v.qq.com.evil.example.test/txp/iframe/player.html?vid=A1234567890"></iframe>''', PAGE)
    assert len(result.candidates) == 1
    candidate = result.candidates[0]
    assert candidate.url == "https://v.qq.com/x/page/A1234567890.html"
    assert candidate.requires_resolution and not candidate.downloadable and candidate.evidence == ("embed:tencent",)


@pytest.mark.parametrize("url", [
    "https://v.qq.com/txp/iframe/player.html?vid=A1234567890&vid=B1234567890",
    "https://v.qq.com/txp/iframe/player.html?vid=bad",
    "https://v.qq.com/other?next=vid%3DA1234567890",
    "https://user:pass@v.qq.com/txp/iframe/player.html?vid=A1234567890",
    "https://v.qq.com:444/txp/iframe/player.html?vid=A1234567890",
])
def test_tencent_does_not_guess_ambiguous_or_untrusted_identity(url):
    assert not discover_document(f'<iframe src="{url}"></iframe>', PAGE).candidates


def test_wechat_opaque_ids_are_never_guessed_into_download_endpoints():
    result = discover_document('''<mpvoice voice_encode_fileid="opaque-secret-id"></mpvoice>
        <mp-video vid="wxv_opaque-video"></mp-video>
        <mpvoice src="https://media.example.test/audio.mp3"></mpvoice>
        <img data-src="https://media.example.test/poster.jpg">''', PAGE)
    assert {(row.url, row.kind) for row in result.candidates} == {
        ("https://media.example.test/audio.mp3", "audio"), ("https://media.example.test/poster.jpg", "image")}
    assert "wechat_opaque_media_id_requires_observed_url" in result.warnings
    assert "opaque-secret" not in " ".join(result.warnings)


def test_hongguo_uses_real_video_media_id_not_series_or_quality_guess():
    result = discover_document('''<video src="/video/public/9876543210987654321/360p.mp4"></video>
        <a href="/video/public/9876543210987654321/360p.mp4">打开视频</a>
        <picture><source srcset="/poster.webp 1x"></picture>''',
        "https://hongguoduanju.com/player/1234567890123456789")
    videos = [row for row in result.candidates if row.kind == "video"]
    assert len(videos) == 1
    assert videos[0].url == "https://hongguoduanju.com/video/public/9876543210987654321/360p.mp4"
    assert "720" not in " ".join(row.url for row in result.candidates)
    assert any(row.kind == "image" for row in result.candidates)


def test_html_manifest_extensions_override_video_tag_hints_for_expansion():
    result = discover_document('<video src="/master.m3u8"></video><video><source src="/film.mpd"></video>', PAGE)
    assert [row.kind for row in result.candidates] == ["hls", "dash"]


def test_rss_multiple_items_titles_sizes_and_duplicate_signatures():
    body = '''<rss version="2.0"><channel><title>Feed</title>
        <item><title>Episode one</title><enclosure url="ep1.mp3?sig=1" type="audio/mpeg" length="123"/></item>
        <item><title>Episode two</title><enclosure url="ep2" type="audio/ogg" length="456"/>
        <enclosure url="ep1.mp3?sig=1" type="audio/mpeg" length="bad"/></item></channel></rss>'''
    result = discover_document(body, PAGE)
    assert len(result.candidates) == 2 and not result.truncated
    assert [row.title for row in result.candidates] == ["Episode one", "Episode two"]
    assert [row.size_bytes for row in result.candidates] == [123, 456]
    assert result.candidates[0].url.endswith("ep1.mp3?sig=1")


def test_atom_enclosure_xml_base_and_mediarss_not_alternate_pages():
    body = '''<feed xmlns="http://www.w3.org/2005/Atom" xmlns:media="http://search.yahoo.com/mrss/"
        xml:base="https://pod.example.test/show/"><entry xml:base="ep/">
        <title>Episode</title><link rel="alternate" href="info"/>
        <link rel="enclosure" type="audio/mpeg" href="audio?id=2"/>
        <media:thumbnail url="thumb.webp"/></entry></feed>'''
    result = discover_document(body, PAGE, "application/atom+xml")
    assert {(row.url, row.kind) for row in result.candidates} == {
        ("https://pod.example.test/show/ep/audio?id=2", "audio"),
        ("https://pod.example.test/show/ep/thumb.webp", "image")}


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "utf-32"])
def test_xml_dtd_and_entities_are_refused_before_expansion(encoding):
    text = '''<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY secret SYSTEM "file:///C:/private.txt">]>
        <rss><channel><title>&secret;</title><enclosure url="https://e.test/a.mp3"/></channel></rss>'''
    result = discover_document(text.encode(encoding), PAGE, "application/rss+xml")
    assert not result.candidates and result.warnings == ("xml_dtd_or_entity_forbidden",)


def test_invalid_xml_never_returns_a_partial_complete_feed():
    result = discover_document('<rss><channel><enclosure url="/a.mp3"></rss>', PAGE, "text/xml")
    assert not result.candidates and result.warnings == ("invalid_xml_feed",)


@pytest.mark.parametrize("source", ["blob:https://p.test/id", "data:audio/wav;base64,AAAA", "file:///C:/private.mp3",
                                     "javascript:alert(1)", "#same-page", "https://u:p@e.test/audio.mp3"])
def test_unsafe_and_non_network_sources_never_become_media(source):
    result = discover_document(f'<audio src="{source}"></audio>', PAGE)
    assert not result.candidates
    assert "private.mp3" not in " ".join(result.warnings)


def test_unassociated_fragments_are_not_finished_videos():
    result = discover_document('<video src="/part001.ts"></video><video src="/init.m4s"></video>', PAGE)
    assert len(result.candidates) == 2
    assert all(row.requires_resolution and not row.downloadable for row in result.candidates)
    assert result.warnings == ("media_fragment_requires_manifest",)


def test_output_budget_is_explicit_and_duplicate_observations_do_not_consume_unique_slots():
    body = '<audio src="/one.mp3"></audio>' * 20 + '<audio src="/two.mp3"></audio>'
    complete = discover_document(body, PAGE, limit=2)
    assert len(complete.candidates) == 2 and not complete.truncated
    limited = discover_document(body, PAGE, limit=1)
    assert len(limited.candidates) == 1 and limited.truncated


def test_parser_work_is_bounded_even_without_candidates():
    html = '<span>' * 100 + '</span>' * 100
    result = discover_document(html, PAGE)
    assert result.truncated and not result.candidates
    assert "html_node_or_depth_budget" in result.warnings
    json_body = '{"data":' * 100 + '0' + '}' * 100
    result = discover_document(json_body, PAGE, "application/json")
    assert result.truncated and result.warnings == ("json_depth_budget",)
    result = discover_document('<rss>' + '<x>' * 100 + '</x>' * 100 + '</rss>', PAGE, "text/xml")
    assert result.truncated and result.warnings == ("xml_node_or_depth_budget",)


def test_body_budget_and_invalid_page_url_are_bounded_diagnostics():
    assert discover_document(b'x' * (MAX_BODY_BYTES + 1), PAGE).truncated
    assert discover_document('<video src="/a.mp4">', 'file:///C:/private.html').warnings == ("invalid_document_url",)
    with pytest.raises(ValueError):
        discover_document('', PAGE, limit=True)


def test_non_text_charset_falls_back_without_hiding_real_media():
    result = discover_document(b'<audio src="/x.mp3"></audio>', PAGE, 'text/html; charset=idna')
    assert len(result.candidates) == 1 and result.candidates[0].url == 'https://page.example.test/x.mp3'


def test_malformed_marked_section_is_a_bounded_partial_diagnostic():
    result = discover_document('<video src="/before.mp4"></video><![foo]><audio src="/after.mp3"></audio>', PAGE)
    assert [row.url for row in result.candidates] == ['https://page.example.test/before.mp4']
    assert result.warnings == ('invalid_html_document',) and result.truncated


@pytest.mark.parametrize("section", ["<![CDATA[text]]>", "<!--[if IE]>text<![endif]-->"])
def test_valid_marked_sections_keep_following_media_discoverable(section):
    result = discover_document(section + '<audio src="/after.mp3"></audio>', PAGE)
    assert [row.url for row in result.candidates] == ['https://page.example.test/after.mp3']
    assert not result.warnings and not result.truncated


@pytest.mark.parametrize('type_first', [False, True])
def test_opengraph_html_player_is_a_resolution_proposal_not_a_direct_file(type_first):
    url = '<meta property="og:video" content="https://player.example.test/embed/123">'
    mime = '<meta property="og:video:type" content="text/html">'
    result = discover_document(mime + url if type_first else url + mime, PAGE)
    assert len(result.candidates) == 1
    candidate = result.candidates[0]
    assert candidate.mime == 'text/html' and candidate.requires_resolution and not candidate.downloadable


def test_parser_is_pure_and_warning_text_never_contains_content(monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("pure discovery attempted a side effect")

    with monkeypatch.context() as guard:
        guard.setattr(socket, "getaddrinfo", forbidden)
        guard.setattr(socket.socket, "connect", forbidden)
        guard.setattr(socket.socket, "bind", forbidden)
        guard.setattr(subprocess, "Popen", forbidden)
        guard.setattr(builtins, "open", forbidden)
        result = discover_document('<audio src="/a.mp3?token=SECRET"></audio>'
                                   '<script type="application/json">{SECRET-invalid}</script>', PAGE)
    assert len(result.candidates) == 1 and result.warnings == ("invalid_embedded_json",)
    assert "SECRET" not in " ".join(result.warnings)
