"""Capability descriptions must not overclaim, route, fetch or retain input secrets."""
from __future__ import annotations

import copy
from dataclasses import FrozenInstanceError, replace
import json
from pathlib import Path
import subprocess
import sys

import pytest

from cozone.core.platform_capabilities import (CapabilityCatalogError, MAX_CATALOG_BYTES,
                                               load_platform_capabilities, lookup_capability)

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / 'cozone/resources/platform-capabilities.json'


def data():
    return json.loads(CATALOG.read_text('utf-8'))


def write(tmp_path, value):
    path = tmp_path / 'capabilities.json'
    path.write_text(json.dumps(value), 'utf-8')
    return path


def test_catalog_has_explicit_surfaces_and_separate_evidence_not_a_website_count():
    rows = load_platform_capabilities()
    by_id = {row.id: row for row in rows}
    assert len(rows) == len(by_id)
    assert {'audio_soundcloud', 'audio_bandcamp', 'audio_ximalaya', 'audio_qingting',
            'audio_netease_music', 'audio_qq_music', 'audio_apple_podcasts', 'shortdrama_hongguo',
            'wechat_public_article', 'wechat_tencent_embed', 'wechat_channels', 'shortdrama_shortmax',
            'shortdrama_netshort', 'generic_hls', 'generic_dash', 'generic_rss', 'generic_audio',
            'generic_subtitle', 'generic_document'} <= set(by_id)
    assert {row.mode for row in rows} == {'adapter', 'public_page', 'conditional_capture', 'restricted'}
    for row in rows:
        assert {item.kind for item in row.evidence} == {'offline', 'anonymous', 'runtime'}
        assert row.constraints and row.source_refs
        assert json.loads(json.dumps(row.to_dict())) == row.to_dict()
    audio = by_id['audio_ximalaya']
    assert audio.mode == 'adapter' and audio.adapter == 'yt-dlp:Ximalaya,XimalayaAlbum'
    assert audio.verification_level == 'offline_rule_match'
    assert next(item for item in audio.evidence if item.kind == 'anonymous').status == 'not_run'
    assert by_id['shortdrama_hongguo'].verification_level == 'anonymous_public_metadata'
    assert by_id['wechat_channels'].mode == 'conditional_capture'
    assert by_id['shortdrama_reelshort'].mode == 'restricted'
    assert '目录' in data()['semantics'] and '准入' in data()['semantics']


def test_integrated_generic_entries_record_scoped_local_fixtures_without_public_success():
    by_id = {row.id: row for row in load_platform_capabilities()}
    expected = {
        'generic_audio', 'generic_document', 'generic_subtitle', 'generic_hls', 'generic_dash',
        'generic_image', 'generic_video', 'generic_rss', 'generic_page',
    }
    for ident in expected:
        row = by_id[ident]
        runtime = next(item for item in row.evidence if item.kind == 'runtime')
        anonymous = next(item for item in row.evidence if item.kind == 'anonymous')
        assert row.implementation_status == 'implemented' and row.verification_level == 'local_fixture'
        assert runtime.status == 'fixture_verified' and runtime.checked_at
        assert '本机夹具已验证' in runtime.note and '真实公网' in runtime.note
        assert 'SHA256 ' in runtime.note and len(runtime.note.split('SHA256 ', 1)[1].rstrip('。')) == 64
        assert anonymous.status == 'not_run'
    assert 'RSS/Atom有界解析' in next(item for item in by_id['generic_rss'].evidence
                                      if item.kind == 'runtime').note
    assert '组件范围' in next(item for item in by_id['generic_dash'].evidence if item.kind == 'runtime').note


def test_named_capture_entries_are_implemented_without_claiming_remote_site_transfer():
    by_id = {row.id: row for row in load_platform_capabilities()}
    ids = ('shortdrama_hongguo', 'wechat_public_article', 'wechat_tencent_embed', 'wechat_channels',
           'wechat_channels_share', 'shortdrama_shortmax', 'shortdrama_netshort')
    for ident in ids:
        row = by_id[ident]
        runtime = next(item for item in row.evidence if item.kind == 'runtime')
        assert row.implementation_status == 'implemented'
        assert runtime.status == 'not_run' and runtime.checked_at == '' and not row.ready
        assert '未验证' in runtime.note and '夹具报告SHA256 ' in runtime.note
    assert by_id['shortdrama_hongguo'].verification_level == 'anonymous_public_metadata'
    assert by_id['wechat_channels'].verification_level == 'not_verified'
    assert '原生微信' in next(item for item in by_id['wechat_channels'].evidence if item.kind == 'runtime').note
    assert by_id['shortdrama_reelshort'].mode == 'restricted'
    assert not by_id['shortdrama_reelshort'].ready
    assert all(by_id[ident].implementation_status == 'existing_adapter'
               for ident in ('audio_soundcloud', 'audio_bandcamp', 'audio_ximalaya',
                             'audio_qingting', 'audio_netease_music', 'audio_qq_music'))


@pytest.mark.parametrize('url,ident', [
    ('https://soundcloud.com/fixture/track', 'audio_soundcloud'),
    ('https://artist.bandcamp.com/track/fixture', 'audio_bandcamp'),
    ('https://www.ximalaya.com/sound/123', 'audio_ximalaya'),
    ('https://www.qingting.fm/channels/1/programs/2', 'audio_qingting'),
    ('https://music.163.com/#/song?id=123', 'audio_netease_music'),
    ('https://y.qq.com/n/ryqq/songDetail/fixture', 'audio_qq_music'),
    ('https://podcasts.apple.com/us/podcast/id123?i=456', 'audio_apple_podcasts'),
    ('https://hongguoduanju.com/player/123/1', 'shortdrama_hongguo'),
    ('https://mp.weixin.qq.com/s/fixture', 'wechat_public_article'),
    ('https://mp.weixin.qq.com/s?__biz=fixture&mid=1', 'wechat_public_article'),
    ('https://v.qq.com/txp/iframe/player.html?vid=fixture', 'wechat_tencent_embed'),
    ('https://v.qq.com/iframe/player.html?vid=fixture', 'wechat_tencent_embed'),
    ('https://v.qq.com/x/page/fixture.html', 'tencent_video'),
    ('https://channels.weixin.qq.com/finder-preview/pages/sph', 'wechat_channels'),
    ('https://weixin.qq.com/sph/fixture', 'wechat_channels_share'),
    ('https://www.shorttv.live/episode/fixture-1', 'shortdrama_shortmax'),
    ('https://netshort.com/episode/fixture-1', 'shortdrama_netshort'),
    ('https://www.reelshort.com/', 'shortdrama_reelshort'),
    ('https://media.example.invalid/a.M3U8?token=fixture', 'generic_hls'),
    ('https://media.example.invalid/a.mpd', 'generic_dash'),
    ('https://media.example.invalid/a.m4a', 'generic_audio'),
    ('https://media.example.invalid/caption.vtt', 'generic_subtitle'),
    ('https://media.example.invalid/a.pdf', 'generic_document'),
    ('https://media.example.invalid/a.webp', 'generic_image'),
    ('https://media.example.invalid/a.mp4', 'generic_video'),
    ('https://podcast.example.invalid/feed', 'generic_rss'),
    ('https://podcast.example.invalid/feed.xml', 'generic_rss'),
    ('https://unknown.example.invalid/page', 'generic_page'),
])
def test_lookup_describes_actual_surface_without_network_or_download(url, ident):
    assert lookup_capability(url).id == ident


def test_host_boundaries_specific_path_and_signed_input_never_leak_to_record():
    rows = load_platform_capabilities()
    assert lookup_capability('https://soundcloud.com.evil.invalid/track', rows).id == 'generic_page'
    assert lookup_capability('https://evilsoundcloud.com/track', rows).id == 'generic_page'
    assert lookup_capability('https://SOUNDCLOUD.COM./track', rows).id == 'audio_soundcloud'
    assert lookup_capability('https://weixin.qq.com/not-sph', rows).id == 'generic_page'
    assert lookup_capability('https://mp.weixin.qq.com/something', rows).id == 'generic_page'
    token = 'PRIVATE_INPUT_SIGNATURE_DO_NOT_EXPORT'
    row = lookup_capability('https://media.example.invalid/a.m4a?token=' + token, rows)
    assert row.id == 'generic_audio' and token not in json.dumps(row.to_dict())
    vqq = next(item for item in rows if item.id == 'tencent_video')
    embed = next(item for item in rows if item.id == 'wechat_tencent_embed')
    broad = replace(vqq, path_prefixes=())
    assert lookup_capability('https://v.qq.com/txp/iframe/player.html', (broad, embed)).id == embed.id


@pytest.mark.parametrize('url', [None, False, b'https://example.invalid/a.mp3', [], '', 'example.invalid/a.mp3',
    'file:///C:/fixture.mp3', 'magnet:?xt=urn:btih:abc', 'blob:https://example.invalid/fixture',
    'weixin://fixture', 'javascript:alert(1)', 'https://user:pass@example.invalid/a.mp3',
    'https://@example.invalid/a.mp3', 'https://:pass@example.invalid/a.mp3',
    'https://example.invalid:0/a.mp3', 'https://example.invalid:65536/a.mp3',
    'https://example.invalid:no/a.mp3', 'https://127.0.0.1/a.mp3', 'https://[::1]/a.mp3',
    'https://localhost/a.mp3', 'https://foo.local/a.mp3', 'https://foo.localhost/a.mp3',
    'https://example.invalid/a\n.mp3', 'https://example.invalid/a\x7f.mp3',
    'https://example.invalid\\@soundcloud.com/a.mp3', 'https://[broken/a.mp3'])
def test_lookup_refuses_non_web_credentials_and_invalid_local_inputs(url):
    assert lookup_capability(url) is None


def test_ready_needs_actual_implemented_runtime_evidence_and_never_overrides_restriction():
    row = load_platform_capabilities()[0]
    pending_evidence = tuple(replace(item, status='not_run', checked_at='') if item.kind == 'runtime' else item
                             for item in row.evidence)
    assert not replace(row, implementation_status='implemented', evidence=pending_evidence).ready
    verified = tuple(replace(item, status='fixture_verified', checked_at='2026-11-14')
                     if item.kind == 'runtime' else item for item in pending_evidence)
    assert not replace(row, implementation_status='integration_pending', evidence=verified).ready
    assert replace(row, implementation_status='implemented', evidence=verified).ready
    assert not replace(row, mode='restricted', implementation_status='implemented', evidence=verified).ready
    with pytest.raises(FrozenInstanceError):
        row.mode = 'public_page'
    with pytest.raises(FrozenInstanceError):
        row.evidence[0].status = 'fixture_verified'


@pytest.mark.parametrize('fault', ['schema_bool', 'extra_top', 'extra_row', 'duplicate_id', 'unknown_mode',
    'unknown_media', 'duplicate_media', 'bad_host', 'duplicate_source', 'source_credentials',
    'source_empty_credentials', 'source_token', 'source_non_https', 'duplicate_evidence',
    'wrong_evidence_status', 'unsupported_level', 'false_verification', 'future_evidence',
    'unrun_date', 'missing_evidence_date', 'adapter_missing', 'adapter_in_capture',
    'subdomains_integer', 'path_token', 'bad_extension', 'extra_fallback'])
def test_catalog_fails_closed_for_bad_schema_sources_and_false_proofs(tmp_path, fault):
    value = copy.deepcopy(data())
    row = value['capabilities'][0]
    if fault == 'schema_bool':
        value['schema'] = True
    elif fault == 'extra_top':
        value['ready'] = True
    elif fault == 'extra_row':
        row['ready'] = True
    elif fault == 'duplicate_id':
        value['capabilities'].append(copy.deepcopy(row))
    elif fault == 'unknown_mode':
        row['mode'] = 'download_everything'
    elif fault == 'unknown_media':
        row['media_types'] = ['execute']
    elif fault == 'duplicate_media':
        row['media_types'] = ['audio', 'audio']
    elif fault == 'bad_host':
        row['hosts'] = ['*.com']
    elif fault == 'duplicate_source':
        row['source_refs'] *= 2
    elif fault.startswith('source_'):
        row['source_refs'] = [{'source_credentials': 'https://user:password@example.invalid/a',
                              'source_empty_credentials': 'https://@example.invalid/a',
                              'source_token': 'https://example.invalid/a?token=private',
                              'source_non_https': 'http://example.invalid/a'}[fault]]
    elif fault == 'duplicate_evidence':
        row['evidence'][1] = copy.deepcopy(row['evidence'][0])
    elif fault == 'wrong_evidence_status':
        row['evidence'][0]['status'] = 'fixture_verified'
    elif fault == 'unsupported_level':
        row['verification_level'] = 'online_success_forever'
    elif fault == 'false_verification':
        row['verification_level'] = 'anonymous_runtime'
    elif fault == 'future_evidence':
        row['evidence'][0]['checked_at'] = '2099-01-01'
    elif fault == 'unrun_date':
        row['evidence'][1]['checked_at'] = '2026-11-14'
    elif fault == 'missing_evidence_date':
        row['evidence'][0]['checked_at'] = ''
    elif fault == 'adapter_missing':
        row['adapter'] = ''
    elif fault == 'adapter_in_capture':
        row['mode'] = 'conditional_capture'
    elif fault == 'subdomains_integer':
        row['include_subdomains'] = 1
    elif fault == 'path_token':
        row['paths'] = ['/s?token=private']
    elif fault == 'bad_extension':
        row['extensions'] = ['.mp3?token=private']
    else:
        fallback = copy.deepcopy(value['capabilities'][-1])
        fallback['id'] += '_duplicate'
        value['capabilities'].append(fallback)
    with pytest.raises(CapabilityCatalogError):
        load_platform_capabilities(write(tmp_path, value))


def test_catalog_rejects_duplicate_json_keys_oversize_and_invalid_encoding(tmp_path):
    target = tmp_path / 'catalog.json'
    target.write_text('{"schema": 1, "schema": 1}', 'utf-8')
    with pytest.raises(CapabilityCatalogError, match='Duplicate JSON key'):
        load_platform_capabilities(target)
    target.write_bytes(b'x' * (MAX_CATALOG_BYTES + 1))
    with pytest.raises(CapabilityCatalogError, match='byte limit'):
        load_platform_capabilities(target)
    target.write_bytes(b'\xff')
    with pytest.raises(CapabilityCatalogError, match='Cannot load'):
        load_platform_capabilities(target)


@pytest.mark.parametrize('fault', ['catalog_host_tld', 'source_fragment', 'lookup_host_tld'])
def test_invalid_dns_labels_and_secret_reference_fragments_are_rejected(tmp_path, fault):
    if fault == 'lookup_host_tld':
        assert lookup_capability('https://media.a-/audio.mp3') is None
        return
    value = data()
    if fault == 'catalog_host_tld':
        value['capabilities'][0]['hosts'] = ['media.a-']
    else:
        value['capabilities'][0]['source_refs'] = ['https://docs.example/path#access_token=PRIVATE']
    with pytest.raises(CapabilityCatalogError):
        load_platform_capabilities(write(tmp_path, value))


def test_fresh_import_and_lookup_cannot_load_sdks_settings_or_touch_network(og_tmp):
    code = r'''
import builtins, json, sys
sys.path.insert(0, sys.argv[1])
original = builtins.__import__
def guard(name, *args, **kwargs):
    if name.startswith(('PySide6', 'gallery_dl', 'yt_dlp', 'requests', 'cozone.core.settings')):
        raise AssertionError('unexpected import: ' + name)
    return original(name, *args, **kwargs)
builtins.__import__ = guard
def audit(event, args):
    if event.startswith('socket.') or event == 'subprocess.Popen':
        raise AssertionError('unexpected activity: ' + event)
sys.addaudithook(audit)
from cozone.core.platform_capabilities import load_platform_capabilities, lookup_capability
rows = load_platform_capabilities()
assert lookup_capability('https://media.example.invalid/a.mp3', rows).id == 'generic_audio'
assert lookup_capability('https://mp.weixin.qq.com/s?token=fixture', rows).id == 'wechat_public_article'
print(json.dumps({'ok': True, 'rows': len(rows)}))
'''
    child = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', '-c', code, str(ROOT)],
                           cwd=og_tmp, capture_output=True, text=True, encoding='utf-8', timeout=15)
    assert child.returncode == 0, child.stderr
    assert json.loads(child.stdout)['ok'] is True
