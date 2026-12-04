"""Observed manifest semantics, not successful media/DRM transfers."""
from __future__ import annotations

import socket
import subprocess

import pytest

from cozone.core import media_manifest as manifest

URL = 'https://media.example.test/path/master.m3u8?token=parent-secret'
MPD = 'https://media.example.test/path/movie.mpd?token=parent-secret'


def discover(text, url=URL, **kwargs):
    return manifest.discover_manifest(text, url, **kwargs)


def test_hls_real_master_quoted_commas_quality_and_signed_child_urls():
    result = discover('''#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",LANGUAGE="en",NAME="English, Commentary",URI="audio.m3u8?sig=a%2Bb&v=1"
#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="s",LANGUAGE="zh-Hans",NAME="中文",URI="subs/zh.vtt?sig=visible"
#EXT-X-STREAM-INF:BANDWIDTH=4000000,AVERAGE-BANDWIDTH=3000000,RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2",AUDIO="a",SUBTITLES="s"
video/1080.m3u8?signature=actual%2Bsignature
#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360
https://cdn.example.test/360.m3u8?signature=cdn
''')
    assert not result.truncated and not result.warnings
    assert len(result.candidates) == 5
    main, audio, subtitle, high, low = result.candidates
    assert main.url == URL and not main.live
    assert '尚未核实' in main.note and 'hls-master' in main.evidence
    assert audio.title == 'English, Commentary' and audio.language == 'en'
    assert audio.url == 'https://media.example.test/path/audio.m3u8?sig=a%2Bb&v=1'
    assert subtitle.kind == 'subtitle' and subtitle.language == 'zh-Hans'
    assert subtitle.url == 'https://media.example.test/path/subs/zh.vtt?sig=visible'
    assert (high.width, high.height, high.quality, high.bandwidth) == (1920, 1080, '1080p', 3000000)
    assert high.codecs == 'avc1.640028,mp4a.40.2'
    assert high.url.endswith('video/1080.m3u8?signature=actual%2Bsignature')
    assert low.url == 'https://cdn.example.test/360.m3u8?signature=cdn'
    assert 'parent-secret' not in high.url and 'parent-secret' not in low.url


def test_hls_muxed_audio_has_no_invented_url_and_bad_subtitle_is_visible():
    result = discover('''#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="muxed"
#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="s",NAME="missing"
#EXT-X-STREAM-INF:BANDWIDTH=1000,AUDIO="a"
video.m3u8
''')
    assert len(result.candidates) == 2
    assert result.candidates[1].url.endswith('/path/video.m3u8')
    assert any('字幕轨未给出地址' in warning for warning in result.warnings)
    assert all('muxed' not in row.url for row in result.candidates)


@pytest.mark.parametrize('suffix,mime', [('vtt', 'text/vtt'), ('srt', 'application/x-subrip'),
                                      ('ttml', 'application/ttml+xml'), ('dfxp', 'application/ttml+xml')])
def test_hls_subtitle_mime_matches_the_observed_format(suffix, mime):
    result = discover(f'#EXTM3U\n#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="s",URI="s.{suffix}"\n')
    assert result.candidates[1].kind == 'subtitle' and result.candidates[1].mime == mime


@pytest.mark.parametrize('kind', ['CLOSED-CAPTIONS', 'NOT-A-MEDIA-TYPE'])
def test_invalid_hls_media_track_type_does_not_advertise_a_fake_url(kind):
    result = discover(f'#EXTM3U\n#EXT-X-MEDIA:TYPE={kind},GROUP-ID="x",URI="not-valid.m3u8"\n')
    assert len(result.candidates) == 1 and result.warnings


def test_hls_media_segments_and_init_are_not_individual_downloads():
    result = discover('''#EXTM3U
#EXT-X-TARGETDURATION:6
#EXT-X-MAP:URI="init.mp4"
#EXTINF:6.0,
part-1.m4s
#EXTINF:4.0,
part-2.m4s
#EXT-X-ENDLIST
''')
    assert len(result.candidates) == 1
    row = result.candidates[0]
    assert row.url == URL and row.kind == 'hls' and not row.live and not row.drm
    assert not row.requires_resolution and '2 个分片' in row.note


@pytest.mark.parametrize('tail,live', [('', True), ('#EXT-X-ENDLIST\n', False)])
def test_hls_live_is_inferred_only_from_a_media_playlist(tail, live):
    result = discover('#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6,\npart.ts\n' + tail)
    assert result.candidates[0].live is live
    master = discover('#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=2000\nvariant.m3u8\n')
    assert not master.candidates[0].live and not master.candidates[1].live
    assert '直播' in master.candidates[0].note


@pytest.mark.parametrize('method', ['AES-128', 'SAMPLE-AES', 'SAMPLE-AES-CTR'])
def test_hls_identity_encryption_is_not_falsely_called_drm(method):
    result = discover(f'''#EXTM3U
#EXT-X-TARGETDURATION:4
#EXT-X-KEY:METHOD={method},URI="key.bin?secret=do-not-read"
#EXTINF:4,
part.ts
#EXT-X-KEY:METHOD=NONE
#EXT-X-ENDLIST
''')
    row, = result.candidates
    assert not row.drm and row.requires_resolution and method in row.note
    assert '未获取密钥' in row.note and 'key.bin' not in row.note
    assert not row.downloadable


def test_hls_nonidentity_session_protection_applies_to_all_variants():
    result = discover('''#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=5000
video.m3u8
#EXT-X-SESSION-KEY:METHOD=SAMPLE-AES,KEYFORMAT="com.apple.streamingkeydelivery",URI="skd://private-key"
''')
    assert len(result.candidates) == 2
    assert all(row.drm and row.requires_resolution and not row.downloadable for row in result.candidates)
    assert all('private-key' not in row.note for row in result.candidates)


def test_iframe_playlist_is_identified_as_preview_not_full_media():
    result = discover('''#EXTM3U
#EXT-X-I-FRAME-STREAM-INF:BANDWIDTH=12000,URI="iframes.m3u8",RESOLUTION=640x360
''')
    assert len(result.candidates) == 2
    row = result.candidates[1]
    assert row.requires_resolution and not row.downloadable and '关键帧预览' in row.note


def test_iframe_only_master_cannot_offer_an_automatic_full_video():
    result = discover('#EXTM3U\n#EXT-X-I-FRAME-STREAM-INF:BANDWIDTH=1000,URI="iframes.m3u8"\n')
    assert all(row.requires_resolution and not row.downloadable for row in result.candidates)


@pytest.mark.parametrize('uri', ['javascript:alert(1)', 'file:///tmp/private', 'data:video/mp4;base64,AAAA',
                                'https://user:secret@media.example.test/a.m3u8'])
def test_hls_unsupported_protocols_and_userinfo_are_ignored(uri):
    result = discover('#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=12000\n' + uri + '\n')
    assert len(result.candidates) == 1 and result.warnings
    assert result.candidates[0].url == URL


def test_hls_bad_attributes_and_mixed_playlist_fail_closed():
    bad = discover('#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=10,BANDWIDTH=20\nvariant.m3u8\n')
    assert len(bad.candidates) == 1 and bad.warnings
    missing = discover('#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=10\n')
    assert len(missing.candidates) == 1 and missing.warnings
    mixed = discover('#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=10\nvariant.m3u8\n#EXT-X-ENDLIST\n')
    assert len(mixed.candidates) == 1 and mixed.candidates[0].requires_resolution


def test_hls_bad_key_cannot_be_treated_as_known_clear_vod():
    result = discover('''#EXTM3U
#EXT-X-TARGETDURATION:6
#EXT-X-KEY:METHOD="AES-128
#EXTINF:6,
part.ts
#EXT-X-ENDLIST
''')
    assert result.candidates[0].requires_resolution and result.warnings


def test_dangling_bare_urls_and_empty_playlist_do_not_become_media():
    result = discover('#EXTM3U\nrandom.mp4\n')
    assert len(result.candidates) == 1 and result.candidates[0].requires_resolution
    assert result.warnings


def test_dash_namespaced_baseurl_inheritance_languages_and_real_direct_files():
    body = '''<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static">
      <BaseURL>https://cdn.example.test/root/</BaseURL><Period><BaseURL>movie/</BaseURL>
      <AdaptationSet mimeType="video/mp4" width="1920" height="1080" codecs="avc1.640028">
        <Representation id="v1" bandwidth="4000000"><BaseURL>1080.mp4?sig=video%2Btoken</BaseURL></Representation>
      </AdaptationSet><AdaptationSet mimeType="audio/mp4" lang="en">
        <Representation id="a1" bandwidth="128000"><BaseURL>en.m4a?sig=audio</BaseURL></Representation>
      </AdaptationSet><AdaptationSet mimeType="application/ttml+xml" lang="zh-Hans">
        <Representation id="s1"><BaseURL>zh.ttml</BaseURL></Representation>
      </AdaptationSet></Period></MPD>'''
    result = discover(body, MPD)
    assert len(result.candidates) == 4 and not result.warnings
    main, video, audio, subtitle = result.candidates
    assert main.kind == 'dash' and not main.live and not main.drm
    assert '1080p' in main.note and 'en' in main.note and 'zh-Hans' in main.note
    assert video.url == 'https://cdn.example.test/root/movie/1080.mp4?sig=video%2Btoken'
    assert (video.kind, video.width, video.height, video.quality, video.codecs) == (
        'video', 1920, 1080, '1080p', 'avc1.640028')
    assert audio.kind == 'audio' and audio.language == 'en' and audio.bandwidth == 128000
    assert subtitle.kind == 'subtitle' and subtitle.language == 'zh-Hans'
    assert 'parent-secret' not in video.url


def test_dash_template_does_not_invent_segment_or_fragment_urls():
    body = '''<MPD><Period><AdaptationSet mimeType="video/mp4">
      <SegmentTemplate media="chunks/$RepresentationID$/$Number$.m4s" initialization="init-$RepresentationID$.mp4"/>
      <Representation id="v360" width="640" height="360"/><Representation id="v1080" width="1920" height="1080"/>
      </AdaptationSet><AdaptationSet mimeType="audio/mp4" lang="es">
      <SegmentTemplate media="audio/$Time$.m4s"/><Representation id="a" bandwidth="96000"/>
      </AdaptationSet></Period></MPD>'''
    result = discover(body, MPD)
    row, = result.candidates
    assert row.url == MPD and row.kind == 'dash'
    assert '360p' in row.note and '1080p' in row.note and 'es' in row.note
    assert '$Number$' not in row.url and '#v1080' not in row.url
    assert '分片' in row.note


@pytest.mark.parametrize('segment', ['SegmentList', 'SegmentBase'])
def test_dash_segmented_baseurl_is_not_exposed_as_a_complete_file(segment):
    result = discover(f'''<MPD><Period><AdaptationSet mimeType="video/mp4">
      <{segment}/><Representation id="v"><BaseURL>init.mp4</BaseURL></Representation>
      </AdaptationSet></Period></MPD>''', MPD)
    assert [row.url for row in result.candidates] == [MPD]


def test_dash_dynamic_and_protection_inheritance_keep_clear_direct_alternative():
    result = discover('''<MPD type="dynamic"><Period>
      <AdaptationSet mimeType="video/mp4">
      <ContentProtection schemeIdUri="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"/>
      <Representation id="p"><BaseURL>protected.mp4</BaseURL></Representation></AdaptationSet>
      <AdaptationSet mimeType="audio/mp4" lang="en"><Representation id="c"><BaseURL>clear.m4a</BaseURL></Representation>
      </AdaptationSet></Period></MPD>''', MPD)
    assert len(result.candidates) == 3
    assert all(row.live and not row.downloadable for row in result.candidates)
    assert result.candidates[0].drm and result.candidates[1].drm and not result.candidates[2].drm


def test_late_duplicate_protection_is_never_lost_at_the_output_limit():
    result = discover('''<MPD><Period><AdaptationSet mimeType="video/mp4">
      <Representation id="clear"><BaseURL>same.mp4</BaseURL></Representation>
      <Representation id="protected"><ContentProtection schemeIdUri="urn:mpeg:dash:mp4protection:2011"/>
      <BaseURL>same.mp4</BaseURL></Representation>
      </AdaptationSet></Period></MPD>''', MPD, limit=2)
    assert len(result.candidates) == 2
    assert all(row.drm and not row.downloadable for row in result.candidates)


def test_late_duplicate_protection_also_survives_the_raw_observation_budget():
    clear = '<Representation><BaseURL>same.mp4</BaseURL></Representation>' * 512
    protected = '''<Representation><ContentProtection schemeIdUri="urn:mpeg:dash:mp4protection:2011"/>
      <BaseURL>same.mp4</BaseURL></Representation>'''
    result = discover('<MPD><Period><AdaptationSet mimeType="video/mp4">' + clear + protected
                      + '</AdaptationSet></Period></MPD>', MPD)
    assert len(result.candidates) == 2
    assert all(row.drm and not row.downloadable for row in result.candidates)


def test_dash_root_protection_and_xml_base_are_inherited():
    result = discover('''<MPD xml:base="https://cdn.example.test/media/">
      <ContentProtection schemeIdUri="urn:mpeg:dash:mp4protection:2011" value="cenc"/>
      <Period><AdaptationSet contentType="audio" lang="ja"><Representation id="audio" bandwidth="160000">
      <BaseURL>file.m4a?token=child</BaseURL></Representation></AdaptationSet></Period></MPD>''', MPD)
    assert result.candidates[1].url == 'https://cdn.example.test/media/file.m4a?token=child'
    assert all(row.drm and not row.downloadable for row in result.candidates)


def test_dash_foreign_extension_elements_do_not_manufacture_media():
    result = discover('''<MPD xmlns:fake="urn:unrelated"><Period><AdaptationSet mimeType="video/mp4">
      <Representation id="x"><fake:BaseURL>ad.mp4</fake:BaseURL></Representation>
      </AdaptationSet></Period></MPD>''', MPD)
    assert [row.url for row in result.candidates] == [MPD]
    assert not discover('<MPD xmlns="urn:unrelated"/>', MPD).candidates


def test_dash_empty_or_unknown_type_remains_unresolved():
    empty = discover('<MPD/>', MPD)
    assert empty.candidates[0].requires_resolution and empty.warnings
    unknown = discover('''<MPD type="surprise"><Period><AdaptationSet mimeType="audio/mp4">
      <Representation id="a"><BaseURL>a.m4a</BaseURL></Representation></AdaptationSet></Period></MPD>''', MPD)
    assert all(row.requires_resolution and not row.downloadable for row in unknown.candidates)


def test_dash_multiple_baseurl_cross_product_is_capped():
    bases = ''.join(f'<BaseURL>https://cdn{i}.example.test/</BaseURL>' for i in range(20))
    result = discover(f'''<MPD>{bases}<Period><AdaptationSet mimeType="video/mp4">
      <Representation id="v"><BaseURL>v.mp4</BaseURL></Representation>
      </AdaptationSet></Period></MPD>''', MPD)
    assert result.truncated and len(result.candidates) == 17
    assert any('BaseURL' in warning for warning in result.warnings)


@pytest.mark.parametrize('body', [
    '<!DOCTYPE MPD [<!ENTITY private SYSTEM "file:///secret">]><MPD>&private;</MPD>',
    '<!DOCTYPE MPD [<!ENTITY a "x"><!ENTITY b "&a;&a;">]><MPD>&b;</MPD>',
    '<MPD><Period></MPD>', '<notdash/>', '\x00<MPD/>', b'\xffbad',
])
def test_invalid_xml_encoding_and_entities_have_no_candidates(body):
    result = discover(body, MPD)
    assert not result.candidates and result.warnings


def test_encoding_and_content_sniffing():
    body = '#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\na.ts\n#EXT-X-ENDLIST\n'
    assert discover(body.encode('utf-8-sig')).candidates
    assert not discover(body.encode('utf-16')).candidates
    xml = '<MPD><Period><AdaptationSet mimeType="audio/mp4"><Representation><BaseURL>a.m4a</BaseURL>'
    xml += '</Representation></AdaptationSet></Period></MPD>'
    assert len(discover(xml.encode('utf-16'), MPD).candidates) == 2
    assert not discover('not a playlist', content_type='application/vnd.apple.mpegurl').candidates
    assert not discover('ordinary text').candidates


def test_resource_limits_fail_closed_and_mark_truncated():
    size = discover('x' * (manifest.MAX_MANIFEST_BYTES + 1))
    line = discover('#EXTM3U\n#' + 'x' * manifest.MAX_LINE_CHARS)
    count = discover('#EXTM3U\n' + '\n' * manifest.MAX_LINES)
    depth = discover('<MPD>' + '<x>' * 65 + '</x>' * 65 + '</MPD>', MPD)
    nodes = discover('<MPD>' + '<x/>' * manifest.MAX_XML_NODES + '</MPD>', MPD)
    for result in (size, line, count, depth, nodes):
        assert not result.candidates and result.truncated and result.warnings


def test_candidate_count_limit_is_global_and_deduplicates_real_urls():
    body = '#EXTM3U\n' + ''.join(f'#EXT-X-STREAM-INF:BANDWIDTH={n + 1}\nv{n}.m3u8\n' for n in range(20))
    result = discover(body, limit=4)
    assert len(result.candidates) == 4 and result.truncated
    duplicate = discover('#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=10\na.m3u8\n'
                         '#EXT-X-STREAM-INF:BANDWIDTH=20\na.m3u8\n')
    assert len(duplicate.candidates) == 2


@pytest.mark.parametrize('limit', [0, -1, 513, True, 1.5])
def test_invalid_limit_is_a_programming_error(limit):
    with pytest.raises(ValueError):
        discover('#EXTM3U', limit=limit)


def test_pure_parser_has_no_network_process_or_filesystem_side_effects(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('manifest discovery attempted IO')

    monkeypatch.setattr(socket, 'getaddrinfo', forbidden)
    monkeypatch.setattr(socket.socket, 'connect', forbidden)
    monkeypatch.setattr(subprocess, 'Popen', forbidden)
    monkeypatch.setattr('builtins.open', forbidden)
    result = discover('''#EXTM3U
#EXT-X-KEY:METHOD=AES-128,URI="https://keys.example.test/key"
#EXT-X-TARGETDURATION:1
#EXTINF:1,
https://cdn.example.test/part.ts
#EXT-X-ENDLIST
''')
    assert result.candidates[0].requires_resolution
    assert len(result.candidates) == 1
