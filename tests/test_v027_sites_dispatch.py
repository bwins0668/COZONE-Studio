"""Explicit media dispatch stays separate from generic website extraction."""
from types import SimpleNamespace
import sys

import pytest

from cozone.core import sites
from cozone.core.errors import UnsupportedError
from cozone.core.events import Emitter
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import sites_engine


def empty_kernels(**changes):
    values = dict(gdl_find=lambda _url: None, ytdl_owned=[], ytdl_free=[])
    values.update(changes)
    return SimpleNamespace(**values)


@pytest.mark.parametrize('suffix,kind', [
    ('m4a', 'audio'), ('aac', 'audio'), ('flac', 'audio'), ('vtt', 'subtitle'),
    ('srt', 'subtitle'), ('epub', 'document'), ('m3u8', 'hls'), ('mpd', 'dash'),
])
def test_new_known_direct_suffixes_have_an_explicit_non_generic_route(suffix, kind):
    url = f'https://media.example/Case.{suffix.upper()}?Signature=AbC%2F#player'
    match = sites._judge(empty_kernels(), url, url)
    assert (match.verdict, match.kernel, match.kind, match.extractor) == ('ok', 'own', 'single', f'media:{kind}')
    assert match.url == url and match.site == 'media.example'


@pytest.mark.parametrize('url', [
    'https://example.test/page', 'https://example.test/page?file=track.m4a',
    'https://example.test/audio.m4a.html', 'https://example.test/a.m4a/',
    'https://example.test/a.exe', 'https://user:password@example.test/a.m4a',
    'https://example.test/a%00.m4a',
])
def test_suffix_fallback_does_not_take_pages_executables_or_credential_urls(url):
    result = sites._judge(empty_kernels(), url, url)
    assert result.verdict == 'unsupported' and result.kernel == ''


def test_specific_gallery_extractor_keeps_precedence_over_new_suffix():
    kernel = empty_kernels(gdl_find=lambda _url: SimpleNamespace(category='example', subcategory='post'))
    result = sites._judge(kernel, 'https://example.test/a.m4a', 'https://example.test/a.m4a')
    assert result.kernel == 'gallery-dl' and result.extractor == 'gdl:example:post'


@pytest.mark.parametrize('subcategory,verdict', [('search', 'unsupported'), ('live', 'unsupported')])
def test_concrete_gallery_rejection_is_never_replaced_by_suffix(subcategory, verdict):
    kernel = empty_kernels(gdl_find=lambda _url: SimpleNamespace(category='example', subcategory=subcategory))
    result = sites._judge(kernel, 'https://example.test/a.m4a', 'https://example.test/a.m4a')
    assert result.verdict == verdict and result.kernel == 'gallery-dl'


def test_specific_login_gallery_extractor_is_still_refused():
    kernel = empty_kernels(gdl_find=lambda _url: SimpleNamespace(category='nijie', subcategory='illustration'))
    result = sites._judge(kernel, 'https://example.test/a.m4a', 'https://example.test/a.m4a')
    assert result.verdict == 'login' and result.extractor == 'gdl:nijie:illustration'


@pytest.mark.parametrize('url', [
    'https://mp.weixin.qq.com/s/public-fixture',
    'https://channels.weixin.qq.com/platform/post/feed',
    'https://hongguoduanju.com/player/123456789',
])
def test_known_public_or_conditional_pages_offer_capture_without_becoming_downloadable(url):
    result = sites._judge(empty_kernels(), url, url)
    assert result.verdict == 'unsupported' and result.kernel == ''
    assert '媒体嗅探' in result.reason and '公开资源' in result.reason
    assert sites.route(url, result) is None


def test_unimplemented_mka_does_not_advertise_a_direct_media_route():
    assert sites.direct_media_kind('https://media.example/track.mka') == ''


@pytest.mark.parametrize('url', [
    'https://www.youtube.com/audio.m4a', 'https://www.instagram.com/audio.m4a',
    'https://video.xx.fbcdn.net/audio.m4a',
])
def test_known_builtin_and_meta_url_suffixes_remain_owned_without_kernel_loading(url, monkeypatch):
    monkeypatch.setattr(sites, '_kernels', lambda: pytest.fail('offline owner check must precede media matching'))
    match = sites.match(url)
    assert match.verdict == 'owned' and sites.route(url, match) is None


def test_generic_is_still_excluded_from_allowed_extractors():
    assert sites.ytdl_allowed()[:2] == ['default', '-generic']


def test_type_filter_runs_after_owner_guard_but_before_the_existing_runner_filter(monkeypatch):
    calls = []
    monkeypatch.setattr(sites, 'require_ytdl_match_filter', lambda info: calls.append('owner') or None)
    def media(info, *, incomplete=False):
        return calls.append(('media', incomplete)) or 'not selected'

    def own(info, *, incomplete=False):
        return calls.append('date-size') or None
    check = sites_engine.SitesEngine._filter(Emitter(), own, media=media)
    assert check({'id': 'sample'}) == 'not selected'
    assert calls == ['owner', ('media', False)]
    calls.clear()
    monkeypatch.setattr(sites, 'require_ytdl_match_filter', lambda info: calls.append('owner') or 'owned')
    assert check({'id': 'sample'}) == 'owned' and calls == ['owner']


def test_allowed_media_still_reaches_the_date_and_size_filter(monkeypatch):
    calls = []
    monkeypatch.setattr(sites, 'require_ytdl_match_filter', lambda info: None)
    def own(info, *, incomplete=False):
        return calls.append(incomplete) or 'date excluded'
    check = sites_engine.SitesEngine._filter(Emitter(), own, media=lambda info, **kwargs: None)
    assert check({'id': 'sample'}, incomplete=True) == 'date excluded'
    assert calls == [True]


def test_gallery_ytdlp_handover_applies_audio_only_intent_without_weakening_guards(monkeypatch, og_tmp):
    monkeypatch.setattr(sites, 'ytdl_allowed', lambda: ['default', '-generic', '-youtube'])
    spec = TaskSpec('https://example.test/post', 'sites', 'single', str(og_tmp),
                    options=TaskOptions(videos=False, audios=True))
    options = sites_engine.SitesEngine()._ytdl_opts(Emitter(), spec=spec)
    assert options['format'] == 'bestaudio'
    assert options['allowed_extractors'] == ['default', '-generic', '-youtube']
    assert options['external_downloader'] == 'native' and options['hls_prefer_native'] is True
    assert options['match_filter']({'ext': 'm4a', 'vcodec': 'none', 'acodec': 'aac'}) is None
    assert options['match_filter']({'ext': 'mp4', 'vcodec': 'h264', 'acodec': 'aac'})


def test_direct_ytdlp_uses_media_intent_and_keeps_the_existing_runner_filter(monkeypatch, og_tmp):
    from cozone.engines import ytdl_runner

    calls = []

    class Runner:
        ok = 1
        skip = 0
        capped = False

        def __init__(self, _spec, _em, **kwargs):
            calls.append(kwargs)
            self.ydl = SimpleNamespace(params={'match_filter': lambda info, **kw: 'date-size sentinel'})

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def download(self, _url):
            check = self.ydl.params['match_filter']
            assert check({'ext': 'm4a', 'vcodec': 'none'}) == 'date-size sentinel'
            assert '独立音轨' in check({'ext': 'mp4', 'vcodec': 'h264'})
            assert '内置平台' in check({'extractor_key': 'Youtube'})

    monkeypatch.setattr(ytdl_runner, 'YtdlRunner', Runner)
    spec = TaskSpec('https://example.test/post', 'sites', 'single', str(og_tmp),
                    options=TaskOptions(videos=False, audios=True))
    assert sites_engine.SitesEngine()._ytdl(spec, Emitter(), 'example.test')
    assert calls[0]['extra_opts']['format'] == 'bestaudio'
    assert calls[0]['outtmpl'].endswith('.og-audio.%(ext)s'), 'audio WebM must keep its container and audio identity'
    assert '-generic' in calls[0]['extra_opts']['allowed_extractors']
    assert calls[0]['guard'] is True and calls[0]['refuse_live'] is True


def media_spec(tmp_path, *, kind='audio', url='https://cdn.example/track.m4a'):
    from cozone.core.media_admission import create_media_spec
    from cozone.core.media_discovery import make_candidate

    return create_media_spec(make_candidate(url, kind=kind, evidence=('explicit-url',)),
                             str(tmp_path), selected=True)


@pytest.mark.parametrize('kind,url,module,class_name', [
    ('audio', 'https://cdn.example/track.m4a', 'media_direct', 'MediaDirectEngine'),
    ('hls', 'https://cdn.example/vod.m3u8', 'media_streams', 'MediaStreamsEngine'),
    ('dash', 'https://cdn.example/vod.mpd', 'media_streams', 'MediaStreamsEngine'),
])
def test_selected_candidate_uses_only_its_revalidated_guarded_payload_engine(
        tmp_path, monkeypatch, kind, url, module, class_name):
    from cozone.engines.sites_network import SitesNetworkGuard

    seen = []
    spec = media_spec(tmp_path, kind=kind, url=url)

    class PayloadEngine:
        def run(self, received, emitter):
            seen.append((received, emitter))

    monkeypatch.setitem(sys.modules, 'cozone.engines.' + module, SimpleNamespace(**{class_name: PayloadEngine}))
    monkeypatch.setattr(sites, 'match', lambda url: pytest.fail('selected payload never invokes an extractor'))
    monkeypatch.setattr(SitesNetworkGuard, '__enter__', lambda self: pytest.fail('new transport owns its own guard'))
    emitter = Emitter()
    sites_engine.SitesEngine().run(spec, emitter)
    assert seen == [(spec, emitter)]


def test_explicit_captured_public_payload_can_be_on_a_builtin_cdn(tmp_path, monkeypatch):
    spec = media_spec(tmp_path, url='https://www.youtube.com/public/track.m4a')
    seen = []
    handler = SimpleNamespace(MediaDirectEngine=lambda: SimpleNamespace(run=lambda received, em: seen.append(received)))
    monkeypatch.setitem(sys.modules, 'cozone.engines.media_direct', handler)
    monkeypatch.setattr(sites, 'child_reason', lambda url: pytest.fail('captured payload is not SDK extraction'))
    sites_engine.SitesEngine().run(spec, Emitter())
    assert seen == [spec]


@pytest.mark.parametrize('change', ['selection', 'version', 'url', 'cookie', 'type'])
def test_invalid_capture_payload_never_falls_back_to_an_extractor_or_payload_engine(tmp_path, monkeypatch, change):
    spec = media_spec(tmp_path)
    if change == 'selection':
        spec.options.media['selected'] = False
    elif change == 'version':
        spec.options.media['version'] = 99
    elif change == 'url':
        spec.url = 'https://cdn.example/other.m4a'
    elif change == 'cookie':
        spec.cookies = {'file': 'must-never-be-opened.txt'}
    else:
        spec.options.media = []
    monkeypatch.setattr(sites, 'match', lambda url: pytest.fail('invalid candidate must not reach matching'))
    with pytest.raises(UnsupportedError):
        sites_engine.SitesEngine().run(spec, Emitter())


@pytest.mark.parametrize('invalid', [[], None, 'invalid', 7, {'Cookie': 'synthetic-private-value'}])
def test_invalid_capture_intent_survives_worker_json_roundtrip_and_never_becomes_plain_url(
        tmp_path, monkeypatch, invalid):
    spec = TaskSpec.from_dict(dict(url='https://cdn.example/track.m4a', platform='sites', kind='single',
                                   out_dir=str(tmp_path), options={'media': invalid}))
    restored = TaskSpec.from_json(spec.to_json())
    assert restored.options.media != {}, 'invalid capture must retain a non-downloadable intent marker'
    monkeypatch.setattr(sites, 'match', lambda url: pytest.fail('invalid intent cannot downgrade to URL admission'))
    with pytest.raises(UnsupportedError):
        sites_engine.SitesEngine().run(restored, Emitter())


def test_plain_new_direct_url_preserves_worker_identity_and_explicit_proxy(tmp_path, monkeypatch):
    original = TaskSpec('https://cdn.example/audio.M4A?Signature=AbC%2F', 'sites', 'single', str(tmp_path),
                        options=TaskOptions(dry_run=True), proxy='http://127.0.0.1:28765')
    seen = []
    monkeypatch.setattr(sites, 'match', lambda url: sites.SiteMatch(url, 'ok', site='cdn.example',
                                                                kernel='own', extractor='media:audio'))
    handler = SimpleNamespace(MediaDirectEngine=lambda: SimpleNamespace(run=lambda received, em: seen.append(received)))
    monkeypatch.setitem(sys.modules, 'cozone.engines.media_direct', handler)
    sites_engine.SitesEngine().run(original, Emitter())
    assert len(seen) == 1
    received = seen[0]
    assert received.id == original.id and received.url == original.url and received.proxy == original.proxy
    assert received.out_dir == original.out_dir and received.options.dry_run is True
    assert received.options.media['selected'] is True and original.options.media == {}


def test_concrete_extractor_on_new_suffix_does_not_switch_to_the_payload_engine(tmp_path, monkeypatch):
    spec = TaskSpec('https://example.test/post.m4a', 'sites', 'single', str(tmp_path))
    match = sites.SiteMatch(spec.url, 'ok', site='example.test', kernel='gallery-dl', extractor='gdl:example:post')
    monkeypatch.setattr(sites, 'match', lambda url: match)
    assert sites_engine.SitesEngine._media(spec, Emitter()) is False
