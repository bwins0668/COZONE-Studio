"""Explicit YouTube audio intent through the actual worker/SDK/loopback chain."""
from pathlib import Path
import subprocess

import pytest
import yt_local as YT

from cozone.engines import youtube_engine as YE

URL = 'https://www.youtube.com/watch?v={}'
AUDIO = dict(images=False, videos=False, audios=True, documents=False)


@pytest.fixture
def world(monkeypatch, og_tmp, fresh_appdata):
    value = YT.World(monkeypatch, og_tmp)
    yield value
    value.close()


def one_saved(result):
    saved = result.files('ok')
    assert len(saved) == 1 and not result.errors, (result.files(), result.errors, result.logs())
    return Path(saved[0][1])


def pcm_hash(path):
    process = subprocess.run([YT.ffmpeg_exe(), '-v', 'error', '-i', str(path), '-map', '0:a:0',
        '-f', 'hash', '-hash', 'sha256', '-'], capture_output=True, timeout=30,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    assert process.returncode == 0, process.stderr
    return process.stdout


@pytest.mark.parametrize('audio,extension,codec', [('mp4a', '.m4a', 'aac'), ('opus', '.webm', 'opus')])
def test_audio_only_preserves_real_source_container_and_completion(world, audio, extension, codec):
    vid = 'audonly0001'
    world.video(vid, codecs=('avc1',), heights=(720,), audio=(audio,))
    path = one_saved(world.run(URL.format(vid), **AUDIO))
    assert path.suffix == extension and path.stem.endswith('.og-audio')
    assert path.read_bytes() == world.gv.blobs[f'{vid}-{audio}']
    assert YT.probe_streams(path) == ['audio:' + codec]
    assert {key for _, key, *_ in world.gv.gets()} == {f'{vid}-{audio}'}
    assert not list(path.parent.glob('*.vtt'))
    requests, extractions = len(world.gv.gets()), len(world.fake.calls)
    again = world.run(URL.format(vid), **AUDIO)
    assert again.files() == [('skip', str(path), '已下载过')] and not again.errors
    assert len(world.gv.gets()) == requests and len(world.fake.calls) == extractions + 1


@pytest.mark.parametrize('first_audio', [False, True])
def test_audio_and_default_video_do_not_satisfy_one_another(world, first_audio):
    vid = 'audvid00001'
    world.video(vid, codecs=('avc1',), heights=(720,), audio=('mp4a',))
    modes = (AUDIO, {}) if first_audio else ({}, AUDIO)
    paths = [one_saved(world.run(URL.format(vid), **options)) for options in modes]
    assert paths[0] != paths[1] and all(path.exists() for path in paths)
    assert sorted(YT.probe_streams(path) for path in paths) == [
        ['audio:aac'], ['video:h264', 'audio:aac']]
    requests = len(world.gv.gets())
    video_again = world.run(URL.format(vid))
    audio_again = world.run(URL.format(vid), **AUDIO)
    assert all(not result.errors and result.files('skip') for result in (video_again, audio_again))
    assert len(world.gv.gets()) == requests


def test_audio_only_listing_reuses_finished_tracks_without_reextracting(world):
    videos = ['audlist0001', 'audlist0002']
    world.videos(videos, codecs=('avc1',), heights=(720,), audio=('mp4a',))
    world.channel({'videos': videos})
    url = world.CHANNEL + '/videos'
    first = world.run(url, **AUDIO)
    assert len(first.files('ok')) == 2 and not first.errors
    requests, extracted = len(world.gv.gets()), len(world.fake.calls)
    again = world.run(url, **AUDIO)
    assert len(again.files('skip')) == 2 and not again.errors
    assert len(world.gv.gets()) == requests and len(world.fake.calls) == extracted


def test_audio_only_does_not_fall_back_to_a_muxed_video_or_debug_override(world, monkeypatch):
    vid = 'audmux00001'
    world.gv.add('muxed', YT.media('h264'))
    muxed = YT.fmt(world.gv, 'muxed', 18, vcodec='avc1.64001f', acodec='mp4a.40.2',
                   width=1280, height=720)
    world.fake.videos[vid] = YT.video_info(vid, [muxed])
    monkeypatch.setenv('OG_YTDL_FORMAT', 'worst')
    result = world.run(URL.format(vid), **AUDIO)
    assert result.errors and result.errors[0]['kind'] == 'permanent'
    assert not result.files('ok') and world.gv.gets() == [] and not world.out.exists()


def test_debug_format_cannot_override_explicit_audio_selection(world, monkeypatch):
    vid = 'auddebug001'
    world.video(vid, codecs=('avc1',), heights=(720,), audio=('mp4a',))
    monkeypatch.setenv('OG_YTDL_FORMAT', 'worst')
    path = one_saved(world.run(URL.format(vid), **AUDIO))
    assert YT.probe_streams(path) == ['audio:aac']
    assert {key for _, key, *_ in world.gv.gets()} == {f'{vid}-mp4a'}


def test_images_only_keeps_thumbnail_semantics_with_audio_default_enabled(world):
    vid = 'audcover001'
    world.gv.add('thumb-jpg', b'\xff\xd8\xff\xe0 cover-only')
    world.video(vid, thumbnail=world.gv.url('thumb-jpg', 0) + '&x=.jpg')
    path = one_saved(world.run(URL.format(vid), images=True, videos=False))
    assert path.suffix == '.jpg' and not path.stem.endswith('.og-audio')
    assert path.read_bytes() == b'\xff\xd8\xff\xe0 cover-only'
    assert {key for _, key, *_ in world.gv.gets()} == {'thumb-jpg'}


def test_documents_only_is_explicitly_unsupported_before_extraction(world):
    vid = 'auddocs0001'
    world.video(vid)
    result = world.run(URL.format(vid), images=False, videos=False, audios=False, documents=True)
    assert len(result.errors) == 1 and result.errors[0]['kind'] == 'permanent'
    assert not result.files('ok') and world.fake.calls == [] and world.gv.gets() == []


def test_audio_only_cap_record_is_separate_from_legacy_video_cap(world):
    audio = world.engine(URL.format('audcap00001'), **AUDIO)
    video = world.engine(URL.format('audcap00001'))
    try:
        folder = world.folder()
        assert audio._ledger(folder).conds['capped'] == video._ledger(folder).conds['capped'] + '/audio'
    finally:
        audio.yr.close()
        video.yr.close()


def test_legacy_unmarked_m4a_completion_remains_valid_for_default_video(world):
    vid = 'audlegacy01'
    folder = world.folder()
    folder.mkdir(parents=True)
    path = folder / f'20240530_{vid}_legacy.m4a'
    path.write_bytes(YT.media('aac'))
    engine = world.engine(URL.format(vid))
    try:
        assert engine._ledger(folder).known(vid) == [path]
    finally:
        engine.yr.close()


def test_audio_file_can_receive_explicit_subtitles_without_redownloading_audio(world):
    vid = 'audsubs0001'
    raw = world.video(vid, audio=('mp4a',))
    vtt = b'WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nOwned audio subtitle\n'
    world.gv.add('audio-subtitle', vtt)
    raw['subtitles'] = {'en': [{'ext': 'vtt', 'url': world.gv.url('audio-subtitle', 0)}]}
    path = one_saved(world.run(URL.format(vid), **AUDIO))
    before = len(world.gv.gets())
    spec = world.spec(URL.format(vid), **AUDIO)
    spec.options.youtube_subtitles = {'video_id': vid, 'tracks': [{'language': 'en', 'source': 'manual'}]}
    result = world.run(spec)
    subtitle = path.with_name(path.stem + '.sub.manual.en.vtt')
    assert not result.errors and subtitle.read_bytes() == vtt
    assert [key for _, key, *_ in world.gv.gets()[before:]] == ['audio-subtitle']
    assert result.files('skip') == [('skip', str(path), '已下载过')]


@pytest.mark.parametrize('how', ['solve', 'visionos'])
def test_audio_formats_keep_the_existing_challenge_failure_guard(world, how):
    vid = 'audguard001'
    raw = world.video(vid, audio=('mp4a',))
    if how == 'solve':
        world.fake.warnings[vid] = ['n challenge solving failed: owned unsolved fixture']
    else:
        for row in raw['formats']:
            row['url'] = row['url'].replace('c=TVHTML5', 'c=VISIONOS')
    result = world.run(URL.format(vid), **AUDIO)
    assert result.errors and result.errors[0]['msg'].startswith(YE.CHANGED)
    assert world.gv.gets() == [] and not result.files('ok')


def test_fragmented_audio_fallback_preserves_audio_and_never_fetches_video(world):
    vid = 'audfrag0001'
    data = YT.media('aac')
    world.gv.add('audio-full', data)
    parts = [data[:len(data) // 2], data[len(data) // 2:]]
    fragments = []
    for index, part in enumerate(parts):
        name = f'audio-fragment-{index}'
        world.gv.add(name, part)
        fragments.append({'url': world.gv.url(name, 140)})
    info = world.video(vid, audio=())
    audio = YT.fmt(world.gv, 'audio-full', 140, acodec='mp4a.40.2', ext='m4a', abr=128, tbr=128)
    audio.update(protocol='http_dash_segments', fragments=fragments)
    info['formats'].append(audio)
    path = one_saved(world.run(URL.format(vid), **AUDIO))
    source = world.root / 'source.m4a'
    source.write_bytes(data)
    # yt-dlp's native M4A fixup may rewrite the container brand. The decoded
    # audio must be identical, with no video track or additional media fetch.
    assert YT.probe_streams(path) == ['audio:aac'] and pcm_hash(path) == pcm_hash(source)
    assert {key for _, key, *_ in world.gv.gets()} == {'audio-fragment-0', 'audio-fragment-1'}
    assert world.fake.calls == [vid, vid]
