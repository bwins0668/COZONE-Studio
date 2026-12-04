"""Final-file media intent reaches real gallery jobs and real loopback HTTP bytes."""
from __future__ import annotations

from pathlib import Path

import pytest

from cozone.engines import base
from cozone.engines import gdl_runner as GDL
from tests.test_gdl_media import GDL_HEADER, LocalCDN, install_fake_extractor, make_em, spec_for

PAGE = 'https://v027-gallery.example/post/1'
FILES = {
    'photo.jpg': b'JPEG-fixture-' * 37,
    'movie.mp4': b'VIDEO-fixture-' * 47,
    'song.mp3': b'MP3-fixture-' * 43,
    'voice.m4a': b'M4A-fixture-' * 41,
    'paper.pdf': b'%PDF-1.7\nfixture-document\n',
    'captions.vtt': b'WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nfixture\n',
    'opaque.bin': b'unknown-extension-document\n' * 17,
}


@pytest.fixture
def media_cdn(monkeypatch):
    monkeypatch.setenv('NO_PROXY', '127.0.0.1,localhost')
    monkeypatch.setattr(base, 'DRY_RUN', False)
    server = LocalCDN(dict(FILES))
    yield server
    server.close()


def _kw(name, number):
    path = Path(name)
    return dict(id=number, filename=path.stem, extension=path.suffix[1:], num=number)


def _messages(cdn, names):
    return [('dir', {'id': 1})] + [
        ('url', cdn.url('media', name), _kw(name, number))
        for number, name in enumerate(names, 1)
    ]


def _run(monkeypatch, out, messages, *, native, extractor_opts=None, child_guard=None, **intent):
    install_fake_extractor(monkeypatch, messages, 'https://v027-gallery.example', PAGE)
    em, rec = make_em()
    spec = spec_for('sites', PAGE, out, captions=False, **intent)
    status = GDL.run_gallery_dl(
        spec, em, PAGE, directory=['selected'], filename='{filename}.{extension}',
        extractor_opts=extractor_opts, native_download=native, child_guard=child_guard,
    )
    return status, em, rec


def _assert_files_and_requests(out, cdn, expected):
    folder = out / 'selected'
    actual = {path.name: path.read_bytes() for path in folder.rglob('*') if path.is_file()} if folder.exists() else {}
    assert actual == {name: cdn.files[name] for name in expected}
    # The server deliberately labels every response application/octet-stream:
    # extension intent must work on actual bytes, without convenient MIME labels.
    requested = {path.partition('?')[0].rsplit('/', 1)[-1] for path, _headers in cdn.stats.requests}
    assert requested == set(expected), 'unselected resources must not even be fetched'
    assert not any(name.endswith(('.part', '.part.json', '.tmp')) for name in actual)


@pytest.mark.parametrize('native', [True, False], ids=['native-pool', 'gallery-http'])
@pytest.mark.parametrize(('intent', 'expected'), [
    ({'images': False, 'videos': False, 'audios': True, 'documents': False}, {'song.mp3', 'voice.m4a'}),
    ({'images': False, 'videos': False, 'audios': False, 'documents': True},
     {'paper.pdf', 'captions.vtt', 'opaque.bin'}),
    ({'images': False, 'videos': True, 'audios': False, 'documents': False}, {'movie.mp4'}),
    ({'images': True, 'videos': True, 'audios': True, 'documents': True}, set(FILES)),
], ids=['audio-only', 'documents-and-subtitles', 'video-only', 'all-types'])
def test_real_gallery_transfer_obeys_selected_final_resource_types(
        monkeypatch, og_tmp, media_cdn, native, intent, expected):
    status, em, rec = _run(monkeypatch, og_tmp, _messages(media_cdn, FILES), native=native, **intent)
    assert status == 0 and em.fail == 0 and em.ok == len(expected)
    assert len(rec.files('ok')) == len(expected)
    _assert_files_and_requests(og_tmp, media_cdn, expected)
    if not native:
        assert media_cdn.stats.requests and all(
            headers.get(GDL_HEADER) == '1' for _path, headers in media_cdn.stats.requests
        ), 'this case must exercise the real gallery-dl HTTP downloader'


@pytest.mark.parametrize('native', [True, False], ids=['native-pool', 'gallery-http'])
def test_selected_type_keeps_extractor_file_filter_and_unique_predicate(
        monkeypatch, og_tmp, media_cdn, native):
    messages = _messages(media_cdn, ['song.mp3', 'voice.m4a', 'photo.jpg'])
    # The duplicate URL has a different filename so path-exists skipping cannot
    # accidentally stand in for gallery-dl's existing file-unique predicate.
    messages.append(('url', media_cdn.url('media', 'song.mp3'),
                     dict(_kw('song.mp3', 9), filename='duplicate-copy')))
    options = {'fake': {'file-filter': "filename != 'voice'", 'file-unique': True}}
    status, em, _rec = _run(
        monkeypatch, og_tmp, messages, native=native, extractor_opts=options,
        images=False, videos=False, audios=True, documents=False,
    )
    assert status == 0 and em.fail == 0 and em.ok == 1
    _assert_files_and_requests(og_tmp, media_cdn, {'song.mp3'})


@pytest.mark.parametrize('native', [True, False], ids=['native-pool', 'gallery-http'])
def test_media_type_selection_does_not_bypass_existing_child_guard(
        monkeypatch, og_tmp, media_cdn, native):
    blocked = media_cdn.url('media', 'song.mp3')

    def guard(url):
        return 'fixture owner boundary' if url == blocked else ''

    status, em, rec = _run(
        monkeypatch, og_tmp, _messages(media_cdn, ['song.mp3', 'voice.m4a']), native=native,
        child_guard=guard, images=False, videos=False, audios=True, documents=False,
    )
    assert status == 0 and em.fail == 0 and em.ok == 1
    assert 'fixture owner boundary' in rec.text()
    _assert_files_and_requests(og_tmp, media_cdn, {'voice.m4a'})


@pytest.mark.parametrize('legacy_filter', [False, True], ids=['keyword-filter', 'legacy-one-argument-filter'])
def test_audio_only_gallery_ytdl_handoff_selects_audio_and_keeps_caller_filter(
        monkeypatch, og_tmp, media_cdn, legacy_filter):
    from tests.test_sites_engine import install_ie

    target = 'https://audiohandoff.example/track/1'

    def result(_extractor, _url):
        return {
            'id': 'audio-fixture', 'title': 'audio handoff', 'timestamp': 1767225600,
            'formats': [
                {'format_id': 'muxed', 'url': media_cdn.url('media', 'movie.mp4'), 'ext': 'mp4',
                 'vcodec': 'avc1', 'acodec': 'aac', 'width': 1280, 'height': 720},
                {'format_id': 'audio', 'url': media_cdn.url('media', 'voice.m4a'), 'ext': 'm4a',
                 'vcodec': 'none', 'acodec': 'aac', 'abr': 128},
            ],
        }

    install_ie(monkeypatch, r'https?://audiohandoff\.example/track/(?P<id>\d+)', result,
               name='AudioHandoff')
    messages = [('dir', {'id': 1}),
                ('url', 'ytdl:' + target, dict(id=1, filename='handoff', extension='mp4', num=1))]
    install_fake_extractor(monkeypatch, messages, 'https://v027-gallery.example', PAGE)
    calls = []

    def caller_filter(info, *, incomplete=False):
        calls.append((info.get('id'), bool(incomplete), info.get('vcodec')))
        return None

    existing_filter = (lambda info: caller_filter(info)) if legacy_filter else caller_filter
    em, rec = make_em()
    spec = spec_for('sites', PAGE, og_tmp, captions=False, images=False, videos=False,
                    audios=True, documents=False)
    status = GDL.run_gallery_dl(
        spec, em, PAGE, directory=['selected'], filename='{filename}.{extension}',
        ytdl_opts={'match_filter': existing_filter}, native_download=True,
    )
    assert status == 0 and em.fail == 0 and em.ok == 1
    actual = {path.name: path.read_bytes() for path in (og_tmp / 'selected').rglob('*') if path.is_file()}
    assert actual == {'handoff.m4a': media_cdn.files['voice.m4a']}
    assert len(rec.files('ok')) == 1
    requested = {path.partition('?')[0].rsplit('/', 1)[-1] for path, _headers in media_cdn.stats.requests}
    assert requested == {'voice.m4a'}, 'audio-only must not request the available muxed video'
    assert any(item == ('audio-fixture', False, 'none') for item in calls), (
        'the existing caller filter must still see full selected audio metadata'
    )


def test_extractor_audio_mime_preserves_an_unfamiliar_extension(
        monkeypatch, og_tmp, media_cdn):
    messages = [('dir', {'id': 1}),
                ('url', media_cdn.url('media', 'opaque.bin'),
                 dict(_kw('opaque.bin', 1), mimetype='audio/mpeg'))]
    status, em, _rec = _run(
        monkeypatch, og_tmp, messages, native=True,
        images=False, videos=False, audios=True, documents=False,
    )
    assert status == 0 and em.fail == 0 and em.ok == 1
    _assert_files_and_requests(og_tmp, media_cdn, {'opaque.bin'})


def test_audio_webm_handoff_does_not_occupy_the_later_video_webm_path(
        monkeypatch, og_tmp, media_cdn):
    from tests.test_sites_engine import install_ie

    audio_name, video_name = 'audio-container.webm', 'video-container.webm'
    audio_bytes, video_bytes = b'AUDIO-WEBM-fixture-' * 41, b'VIDEO-WEBM-fixture-' * 53
    media_cdn.files.update({audio_name: audio_bytes, video_name: video_bytes})
    target = 'https://webmhandoff.example/track/1'

    def result(_extractor, _url):
        return {
            'id': 'same-work', 'title': 'same work', 'timestamp': 1767225600,
            'formats': [
                {'format_id': 'muxed', 'url': media_cdn.url('media', video_name), 'ext': 'webm',
                 'vcodec': 'vp9', 'acodec': 'opus', 'width': 1280, 'height': 720},
                {'format_id': 'audio', 'url': media_cdn.url('media', audio_name), 'ext': 'webm',
                 'vcodec': 'none', 'acodec': 'opus', 'abr': 128},
            ],
        }

    install_ie(monkeypatch, r'https?://webmhandoff\.example/track/(?P<id>\d+)', result,
               name='WebmHandoff')
    messages = [('dir', {'id': 1}),
                ('url', 'ytdl:' + target, dict(id=1, filename='handoff', extension='webm', num=1))]
    install_fake_extractor(monkeypatch, messages, 'https://v027-gallery.example', PAGE)
    folder = og_tmp / 'selected'
    folder.mkdir(parents=True)
    video_partial = folder / 'handoff.webm.part'
    video_partial.write_bytes(video_bytes[:3])
    runs, requests_by_run = [], []
    for audio_only in (True, False):
        before = len(media_cdn.stats.requests)
        em, _rec = make_em()
        spec = spec_for('sites', PAGE, og_tmp, captions=False, images=False,
                        videos=not audio_only, audios=audio_only, documents=False)
        status = GDL.run_gallery_dl(
            spec, em, PAGE, directory=['selected'], filename='{filename}.{extension}',
            ytdl_opts={'format': 'best'}, native_download=True,
        )
        runs.append((status, em.ok, em.fail))
        requests_by_run.append({
            path.partition('?')[0].rsplit('/', 1)[-1]
            for path, _headers in media_cdn.stats.requests[before:]
        })
        if audio_only:
            assert video_partial.read_bytes() == video_bytes[:3], (
                'audio intent must not resume, rewrite or consume a video partial file'
            )

    actual = {path.name: path.read_bytes() for path in folder.rglob('*') if path.is_file()}
    assert actual == {'handoff.og-audio.webm': audio_bytes, 'handoff.webm': video_bytes}, (
        'an audio-only WebM must not be mistaken for the later video of the same work'
    )
    assert runs == [(0, 1, 0), (0, 1, 0)], 'both content choices must perform a real successful download'
    assert requests_by_run == [{audio_name}, {video_name}]
    assert any(path.endswith('/' + video_name) and headers.get('Range') == 'bytes=3-'
               for path, headers in media_cdn.stats.requests), 'the original video partial must remain resumable'
    assert not video_partial.exists()
