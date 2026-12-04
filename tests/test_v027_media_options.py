"""Content intent and legacy serialization, using no network/account state."""
from dataclasses import asdict, fields

import pytest

from cozone.core.media_options import (audio_output_template, clean_media_payload, gallery_filter,
                                        has_selection, is_temporary_media, mark_audio_filename,
                                        kind_enabled, kind_for_extension, ytdl_filter, ytdl_options)
from cozone.core.models import TaskOptions, TaskSpec
from tests.test_contracts_v018_engines import CDN, USER_LINK, VIDEO_LINK, SS, YtdlDemo, _run
from tests.test_contracts_v018_engines import server as server, site as site


def spec(options=None):
    return TaskSpec('https://example.invalid/work', 'sites', 'single', 'synthetic-output',
                    options=options or TaskOptions(), id='synthetic-id')


def test_default_spec_omits_only_new_default_fields_and_preserves_old_options():
    task = spec()
    old = asdict(task.options)
    for key in ('audios', 'documents', 'media', 'bt', 'yt', 'youtube_subtitles'):
        old.pop(key)
    assert task.to_dict()['options'] == old
    assert TaskSpec.from_json(task.to_json()).options == task.options
    assert [field.name for field in fields(TaskOptions)][-3:] == ['audios', 'documents', 'media']


def test_positional_options_and_youtube_subtitle_none_keep_their_old_meaning():
    legacy = [field.default for field in fields(TaskOptions)[:-3]]
    options = TaskOptions(*legacy)
    assert options.images and options.videos and options.audios and options.documents
    assert options.youtube_subtitles is None and 'youtube_subtitles' not in spec(options).to_dict()['options']


def test_explicit_false_and_selected_candidate_roundtrip_without_aliasing():
    original = {'version': 1, 'selected': True, 'candidate': {
        'url': 'https://cdn.example.invalid/a.m4a?token=keep&auth_key=keep', 'kind': 'audio',
        'source_url': 'https://example.invalid/page', 'evidence': ['observed']}}
    options = TaskOptions(audios=False, documents=False, media=original)
    encoded = spec(options).to_dict()
    assert encoded['options']['audios'] is False and encoded['options']['documents'] is False
    restored = TaskSpec.from_dict(encoded)
    restored.options.media['candidate']['evidence'].append('later')
    assert original['candidate']['evidence'] == ['observed']
    assert encoded['options']['media']['candidate']['evidence'] == ['observed']
    assert original['candidate']['url'].endswith('?token=keep&auth_key=keep')


@pytest.mark.parametrize('value', [None, [], 'bad', {'Authorization': 'secret'},
                                  {'candidate': {'headers': {'COOKIE': 'secret'}}},
                                  {'nested': {'proxy_authorization': 'secret'}}, {'number': float('nan')}])
def test_malformed_or_auth_media_is_not_serialized_and_does_not_touch_legacy_cookies(value):
    task = spec(TaskOptions(media=value))
    task.cookies = {'file': 'synthetic-cookie-path'}
    assert task.to_dict()['options']['media'] == {'version': 0, 'selected': False}
    assert task.to_dict()['cookies'] == task.cookies
    assert TaskSpec.from_dict({'url': task.url, 'platform': task.platform, 'kind': task.kind,
                               'out_dir': task.out_dir, 'options': {'media': value}}).options.media == {
                                   'version': 0, 'selected': False}


def test_cyclic_or_deep_media_cannot_break_to_dict_and_defaults_are_independent():
    value = {}
    value['self'] = value
    assert spec(TaskOptions(media=value)).to_dict()['options']['media'] == {'version': 0, 'selected': False}
    first, second = TaskOptions(), TaskOptions()
    first.media['not-shared'] = True
    assert second.media == {}
    assert clean_media_payload({'text': 'a' * 16385}) == {'version': 0, 'selected': False}


@pytest.mark.parametrize('extension,kind', [('MP3', 'audio'), ('.m4a', 'audio'), ('track.FLAC', 'audio'),
    ('aac', 'audio'), ('ogg', 'audio'), ('opus', 'audio'), ('mp4', 'video'), ('vtt', 'subtitle'),
    ('srt', 'subtitle'), ('pdf', 'document'), ('epub', 'document'), ('png', 'image'), ('unknown', 'unknown')])
def test_shared_final_resource_kinds(extension, kind):
    assert kind_for_extension(extension) == kind


def test_audio_document_intent_and_explicit_subtitle_are_separate_from_youtube_subtitles():
    options = TaskOptions(images=False, videos=False)
    assert has_selection(options) and kind_enabled(options, 'audio') and kind_enabled(options, 'document')
    assert kind_enabled(options, 'subtitle') and options.youtube_subtitles is None
    options.audios = options.documents = False
    assert not has_selection(options) and not kind_enabled(options, 'subtitle')


@pytest.mark.parametrize('name', ['20260101_abcdefghijk_title.fa.m4a', '20260101_abcdefghijk_title.f140.m4a',
                                  'clip.f137.mp4', 'clip.fv.m4v', 'clip.mp3.part', 'clip.mp3.part-Frag17'])
def test_partial_and_dash_parts_never_count_as_finished(name):
    assert is_temporary_media(name)


def test_gallery_filter_normalizes_extension_and_keeps_audio_documents_when_images_are_off():
    from gallery_dl import util
    check = util.compile_filter(gallery_filter(TaskOptions(images=False)))
    assert check({'extension': 'MP3'}) and check({'extension': '.FLAC'})
    assert check({'extension': 'pdf'}) and check({})
    assert not check({'extension': 'PNG'})
    images = util.compile_filter(gallery_filter(TaskOptions(videos=False, audios=False, documents=False)))
    assert images({'extension': '.JPG'}) and not images({'extension': 'mp3'}) and not images({})


def test_audio_only_ytdlp_never_falls_back_to_muxed_video_or_enables_subtitles():
    options = TaskOptions(images=False, videos=False, documents=False)
    assert ytdl_options(options) == {'format': 'bestaudio'}
    assert 'subtitles' not in str(ytdl_options(options))
    check = ytdl_filter(options)
    audio = dict(vcodec='none', acodec='aac', ext='m4a')
    video = dict(vcodec='h264', acodec='aac', ext='mp4')
    assert check(audio) is None
    assert check(dict(formats=[audio, video])) is None
    assert check(video)
    assert check(dict(vcodec='none', requested_formats=[video, audio], formats=[audio, video]))
    assert check({}, incomplete=True) is None


def test_disabling_standalone_audio_keeps_video_soundtracks():
    check = ytdl_filter(TaskOptions(audios=False))
    assert check(dict(vcodec='h264', acodec='aac', ext='mp4')) is None
    assert check(dict(vcodec='none', acodec='aac', ext='m4a'))


@pytest.mark.parametrize('payload', [
    {'Cookie ': 'synthetic'},
    {'candidate': {'headers': {'Referer': 'https://example.invalid/\r\nCookie: synthetic'}}},
    {'candidate': {'headers': [['Authorization', 'synthetic']]}}
])
def test_header_state_cannot_escape_persistence_cleaning(payload):
    assert clean_media_payload(payload) == {'version': 0, 'selected': False}


@pytest.mark.parametrize('value', [None, [], 'invalid', {'candidate': {'headers': {'Cookie': 'synthetic'}}}])
def test_invalid_explicit_media_cannot_downgrade_to_an_ordinary_task_across_worker_json(value):
    data = dict(url='https://example.invalid/file.m4a', platform='sites', kind='single', out_dir='synthetic',
                options={'media': value})
    for _ in range(3):
        task = TaskSpec.from_dict(data)
        assert task.options.media == {'version': 0, 'selected': False}
        data = TaskSpec.from_json(task.to_json()).to_dict()
        assert data['options']['media'] == {'version': 0, 'selected': False}
        assert 'synthetic' not in repr(data['options']['media'])


def test_drc_audio_format_is_still_an_unfinished_dash_part():
    assert is_temporary_media('clip.f140-drc.m4a')


def test_input_accepts_audio_or_documents_and_refuses_only_all_four_off():
    from cozone.core import input_analysis as IA, sites
    url = 'https://example.invalid/a.mp3'
    candidates = IA.candidates_from_text(url, 1)
    verdicts = {url: sites.SiteMatch(url, 'ok', site='example.invalid', kernel='gallery-dl', kind='single')}
    common = dict(images=False, videos=False, audios=False, documents=False)
    for enabled in ('audios', 'documents'):
        options = dict(common, **{enabled: True})
        assert IA.analyse_input(candidates, site_verdicts=verdicts,
                                options_view=tuple(options.items())).rows[0].decision == 'ready'
    row = IA.analyse_input(candidates, site_verdicts=verdicts, options_view=tuple(common.items())).rows[0]
    assert row.decision == 'needs_options' and row.reason_code == 'media_unselected'


@pytest.mark.parametrize('extension', ['mp3', 'm4a', 'flac', 'aac', 'ogg', 'opus'])
def test_finished_audio_is_known_but_cannot_complete_an_explicit_video_request(og_tmp, extension):
    from cozone.engines.site_ytdl import SiteLedger
    from cozone.engines.yt_listing import Ledger
    path = og_tmp / f'20260101_work-17_title.{extension}'
    path.write_bytes(b'finished-audio')
    assert Ledger._kind(path.name) == 'audio'
    assert SiteLedger(og_tmp, media_options=TaskOptions(videos=False)).known('work_17') == [path]
    assert SiteLedger(og_tmp, media_options=TaskOptions(audios=False)).known('work_17') == []
    assert not SiteLedger(og_tmp, media_options=TaskOptions(videos=False, audios=False)).known('work_17')


def test_dash_halves_cannot_make_a_ledger_skip_the_final_media(og_tmp):
    from cozone.engines.site_ytdl import SiteLedger
    for extension in ('fa.m4a', 'f140-drc.m4a', 'f137.mp4'):
        (og_tmp / f'20260101_work-17_title.{extension}').write_bytes(b'partial')
    assert SiteLedger(og_tmp).known('work_17') == []


def test_deleted_audio_with_long_site_id_keeps_completion_kind_and_id_mapping(og_tmp, monkeypatch):
    from cozone.engines import base
    from cozone.engines.site_ytdl import SiteLedger, file_id
    monkeypatch.setattr(base, 'IGNORE_DELETED', False)
    vid = 'abcdefghijklmnop_abcdefghijklmnop_abcdefghijklmnop_abcdefghijk'
    name = '20260101_' + file_id(vid) + '_title.flac'
    (og_tmp / base.DELETED_FILE).write_text(name + '\t2026-11-14T00:00:00\n', encoding='utf-8')
    audio = SiteLedger(og_tmp, media_options=TaskOptions(videos=False))
    video = SiteLedger(og_tmp, media_options=TaskOptions(audios=False))
    assert audio.deleted_for(vid) == audio.known(vid) == [og_tmp / name]
    assert video.deleted_for(vid) == video.known(vid) == []


def _add_audio(site, vid, extension='m4a'):
    site.video(vid)
    path = '/media/' + vid + '.' + extension
    site.server.add(CDN, path, b'A' * 4096, content_type='audio/webm' if extension == 'webm' else 'audio/mp4')
    audio = dict(format_id='audio', url='https://' + CDN + path, ext=extension, vcodec='none',
                 acodec='opus' if extension == 'webm' else 'aac', filesize=4096)
    site.videos[vid]['formats'].append(audio)


@pytest.mark.parametrize('extension', ['m4a', 'webm'])
def test_real_audio_then_video_same_work_keeps_selection_and_completion_separate(site, og_tmp, extension):
    _add_audio(site, 'both_1', extension)
    site.users['u1'] = ['both_1']
    eng = YtdlDemo()
    eng.target = 'https://video.example.test/user/u1'
    with SS.local_only(site.server):
        em, _ = _run(eng, USER_LINK, og_tmp, images=False, videos=False, audios=True, documents=False)
    folder = og_tmp / 'youtube' / '投稿者A'
    audio = folder / ('20260101_both-1_标题.og-audio.' + extension)
    assert em.ok == 1 and audio.read_bytes() == b'A' * 4096
    assert not list(folder.glob('*.mp4'))
    # documents=False controls remote documents, not existing caption sidecars.
    assert '标题 的简介' in (folder / '20260101_both-1_标题.og-audio.txt').read_text('utf-8')
    with SS.local_only(site.server):
        em, _ = _run(eng, USER_LINK, og_tmp, images=False, videos=True, audios=True, documents=False)
    assert em.ok == 1 and (folder / '20260101_both-1_标题.mp4').read_bytes() == b'V' * 6000
    assert site.calls == ['both_1', 'both_1']
    site.calls.clear()
    with SS.local_only(site.server):
        em, _ = _run(eng, USER_LINK, og_tmp, images=False, videos=True, audios=True, documents=False)
    assert site.calls == [] and em.skip == 1 and audio.read_bytes() == b'A' * 4096


def test_audio_marker_preserves_container_and_default_templates(og_tmp, monkeypatch):
    from cozone.engines import base
    from cozone.engines.site_ytdl import SiteLedger
    template = '%(id)s_%(title)s.%(ext)s'
    assert audio_output_template(TaskOptions(), template) == template
    audio_only = TaskOptions(videos=False)
    assert audio_output_template(audio_only, template) == '%(id)s_%(title)s.og-audio.%(ext)s'
    assert mark_audio_filename('clip.webm') == 'clip.og-audio.webm'
    assert mark_audio_filename('clip.m4a') == 'clip.m4a'
    assert kind_for_extension('clip.og-audio.webm') == 'audio'
    assert kind_for_extension('clip.og-audio.mp4') == 'audio'
    assert kind_for_extension('clip.webm') == 'video'
    monkeypatch.setattr(base, 'IGNORE_DELETED', False)
    name = '20260101_work-17_title.og-audio.webm'
    (og_tmp / name).write_bytes(b'finished-audio')
    assert SiteLedger(og_tmp, media_options=audio_only).known('work_17') == [og_tmp / name]
    assert not SiteLedger(og_tmp, media_options=TaskOptions(audios=False)).known('work_17')
    (og_tmp / name).unlink()
    (og_tmp / base.DELETED_FILE).write_text(name + '\t2026-11-14\n', encoding='utf-8')
    assert SiteLedger(og_tmp, media_options=audio_only).known('work_17') == [og_tmp / name]
    assert not SiteLedger(og_tmp, media_options=TaskOptions(audios=False)).known('work_17')


def test_real_audio_only_request_never_downloads_a_muxed_video_as_fallback(site, og_tmp):
    from cozone.core.errors import EngineError
    site.video('muxed')
    eng = YtdlDemo()
    eng.target = 'https://video.example.test/watch/muxed'
    with SS.local_only(site.server), pytest.raises(EngineError):
        _run(eng, VIDEO_LINK, og_tmp, images=False, videos=False, audios=True, documents=False)
    assert not list(og_tmp.rglob('*.mp4')) and not list(og_tmp.rglob('*.m4a'))
