"""Loopback-only adversarial HTTP redirects; never a real platform request."""
import pytest

from cozone.core import sites
from cozone.core.errors import PermanentError
from cozone.engines.sites_network import EXTERNAL_TEXT, SitesNetworkGuard
from tests import site_server as SS
from test_sites_engine import file_kw, install_ie, install_site, post, run, sites_spec


@pytest.mark.parametrize("target", ["www.instagram.com", "www.facebook.com", "www.youtube.com"])
def test_sites_direct_media_cannot_redirect_into_protected_host(target, monkeypatch, og_tmp):
    sites._reset_for_tests()
    with SS.SiteServer() as server:
        SS.rewrite_transport(monkeypatch, server, ["files.example", target])
        server.add("files.example", "/photo.jpg", b"", status=302,
                   headers={"Location": f"https://{target}/protected.jpg"})
        server.add(target, "/protected.jpg", b"\xff\xd8" + b"X" * 512)
        with SS.local_only(server):
            with pytest.raises(PermanentError):
                run(sites_spec("https://files.example/photo.jpg", og_tmp))
        assert server.count(target, "/protected.jpg") == 0
    sites._reset_for_tests()


def test_sites_extractor_request_stops_before_redirected_api(monkeypatch, og_tmp):
    sites._reset_for_tests()
    with SS.SiteServer() as server:
        SS.rewrite_transport(monkeypatch, server, ['gallery.example', 'www.instagram.com'])
        server.add('gallery.example', '/api', b'', status=302,
                   headers={'Location': 'https://www.instagram.com/protected'})
        server.add('www.instagram.com', '/protected', b'protected')
        cls = install_site(monkeypatch, [], prefix='https://gallery.example')

        def items(extractor):
            extractor.request('https://gallery.example/api')
            yield from ()

        monkeypatch.setattr(cls, 'items', items)
        with SS.local_only(server), pytest.raises(PermanentError):
            run(sites_spec('https://gallery.example/post/1', og_tmp))
        assert server.count('gallery.example', '/api') == 1
        assert server.count('www.instagram.com', '/protected') == 0
    sites._reset_for_tests()


@pytest.mark.parametrize('stage', ['extract', 'media'])
def test_sites_ytdlp_extract_and_media_redirects_stop_before_request(stage, monkeypatch, og_tmp):
    sites._reset_for_tests()
    with SS.SiteServer() as server:
        hosts = ['tube.example', 'files.example', 'cdn.example', 'www.facebook.com']
        SS.rewrite_transport(monkeypatch, server, hosts)
        server.add('tube.example', '/api', b'', status=302,
                   headers={'Location': 'https://www.facebook.com/protected'})
        server.add('files.example', '/v.mp4', b'', status=302,
                   headers={'Location': 'https://cdn.example/v.mp4'})
        server.add('cdn.example', '/v.mp4', b'', status=302,
                   headers={'Location': 'https://www.facebook.com/protected'})
        server.add('www.facebook.com', '/protected', b'protected')

        def result(ie, _url):
            if stage == 'extract':
                ie._download_webpage('https://tube.example/api', '1')
            return {'id': '1', 'title': 'fixture', 'uploader': 'alice',
                    'formats': [{'url': 'https://files.example/v.mp4', 'ext': 'mp4', 'format_id': '0',
                                 'vcodec': 'h264', 'acodec': 'aac'}]}

        install_ie(monkeypatch, r'https?://tube\.example/v/(?P<id>\w+)', result)
        with SS.local_only(server), pytest.raises(PermanentError):
            run(sites_spec('https://tube.example/v/1', og_tmp))
        assert server.count('www.facebook.com', '/protected') == 0
        assert server.count('tube.example', '/api') == (1 if stage == 'extract' else 0)
        if stage == 'media':
            assert server.count('files.example', '/v.mp4') == 1
            assert server.count('cdn.example', '/v.mp4') == 1
    sites._reset_for_tests()


def test_urllib_redirect_is_checked_before_any_destination_connection():
    from urllib.request import build_opener

    with SS.SiteServer() as server:
        server.add('files.example', '/page', b'', status=302,
                   headers={'Location': 'https://www.youtube.com/protected'})
        with SS.local_only(server), pytest.raises(PermanentError), SitesNetworkGuard():
            build_opener().open(server.local('https://files.example/page'))
        assert server.count('www.youtube.com', '/protected') == 0


def test_external_downloader_is_refused_but_all_hooks_are_restored(monkeypatch):
    import requests
    import yt_dlp
    from yt_dlp.downloader.external import ExternalFD, FFmpegFD
    from yt_dlp.networking.common import RequestDirector

    original = requests.Session.send, RequestDirector.send, ExternalFD.real_download
    with yt_dlp.YoutubeDL({'quiet': True}) as ydl:
        with pytest.raises(PermanentError, match=EXTERNAL_TEXT), SitesNetworkGuard():
            monkeypatch.setattr('subprocess.Popen', lambda *a, **kw: pytest.fail('no external network process'))
            ff = FFmpegFD(ydl, {})
            ff.real_download('fixture.mp4', {'url': 'https://files.example/video.m3u8'})
    assert original == (requests.Session.send, RequestDirector.send, ExternalFD.real_download)


@pytest.mark.parametrize('url', ['https://www.instagram.com./protected',
                                 'https://%69nstagram.com/protected',
                                 'https://ｗｗｗ.instagram.com/protected',
                                 'https://alice:password@files.example/media.jpg'])
def test_transport_equivalent_host_spellings_and_credentials_are_refused(url):
    with pytest.raises(PermanentError), SitesNetworkGuard() as guard:
        guard.check(url)


def test_allowed_redirect_chain_still_downloads(monkeypatch, og_tmp):
    sites._reset_for_tests()
    with SS.SiteServer() as server:
        SS.rewrite_transport(monkeypatch, server, ['gallery.example', 'files.example', 'cdn.example'])
        body = b'\xff\xd8' + b'J' * 512
        server.add('files.example', '/photo.jpg', b'', status=302,
                   headers={'Location': 'https://cdn.example/photo.jpg'})
        server.add('cdn.example', '/photo.jpg', body)
        install_site(monkeypatch, [('dir', post(1)),
                                  ('url', 'https://files.example/photo.jpg', file_kw(1, 'photo'))],
                     prefix='https://gallery.example')
        with SS.local_only(server):
            em, _rec = run(sites_spec('https://gallery.example/post/1', og_tmp))
        assert em.ok == 1
        assert (og_tmp / 'sites' / 'gallery.example' / 'alice' / '1_photo.jpg').read_bytes() == body
    sites._reset_for_tests()
