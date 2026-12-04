"""Request-before-send boundaries for a Sites worker, including every HTTP redirect.

One engine runs in each download worker process. These temporary hooks cover the extractor's
sessions, the native download pool and yt-dlp's fragment sessions; they are restored on every exit.
Built-in engines never enter this scope. Local FFmpeg post-processing uses a different API and stays available.
"""
from __future__ import annotations

from contextlib import ExitStack
from urllib.parse import unquote, urlsplit, urlunsplit
from urllib.request import OpenerDirector

from ..core import sites
from ..core.errors import PermanentError

EXTERNAL_TEXT = "其他网站暂不支持需要外部下载器直接联网的媒体，已停止请求"
TRANSPORT_TEXT = "其他网站暂不支持这个网络传输方式，已停止请求"
SAFETY_TEXT = "其他网站的请求安全边界与当前内核版本不兼容，暂时不能下载这个链接"


class SitesNetworkGuard:
    def __init__(self):
        self.reason = ""
        self._stack = ExitStack()

    def refuse(self, reason: str) -> None:
        self.reason = self.reason or reason
        raise PermanentError(self.reason)

    def check(self, url: str) -> None:
        if self.reason:
            raise PermanentError(self.reason)
        try:
            parsed = urlsplit(str(url))
            if parsed.scheme.lower() not in ('http', 'https'):
                self.refuse(TRANSPORT_TEXT)
            if parsed.username is not None or parsed.password is not None:
                self.refuse(sites.REASON_BAD_LINK)
            # urllib decodes host escapes; DNS accepts a terminal root dot and IDNA domain spellings.
            # Judge the destination the transport will use, rather than a spelling that can evade host_owner.
            host = unquote(parsed.hostname or '').rstrip('.').encode('idna').decode('ascii').lower()
            netloc = f'[{host}]' if ':' in host else host
            if parsed.port is not None:
                netloc += ':' + str(parsed.port)
            normalized = urlunsplit((parsed.scheme.lower(), netloc, parsed.path, parsed.query, ''))
            why = sites.child_reason(normalized)
        except (ValueError, UnicodeError):
            self.refuse(sites.REASON_BAD_LINK)
        if why:
            self.refuse(sites.SKIPPED_CHILD.format(reason=why, host=parsed.hostname or '未知网站'))

    def __enter__(self):
        try:
            import requests
            import yt_dlp
            from yt_dlp.downloader.external import ExternalFD
            from yt_dlp.networking.common import RequestDirector

            original_send = requests.Session.send
            original_open = OpenerDirector.open
            original_direct = RequestDirector.send
            original_build = yt_dlp.YoutubeDL.build_request_director
            if not callable(ExternalFD.real_download):
                raise AttributeError('ExternalFD.real_download')
        except (ImportError, AttributeError) as exc:
            raise PermanentError(SAFETY_TEXT) from exc

        # requests re-enters Session.send for each redirect. Validate before its adapter sees the request.
        def send(session, request, *args, **kwargs):
            self.check(request.url)
            return original_send(session, request, *args, **kwargs)

        # urllib's redirect handler re-enters opener.open, including its first request.
        def open_url(opener, fullurl, *args, **kwargs):
            self.check(fullurl.full_url if hasattr(fullurl, 'full_url') else fullurl)
            return original_open(opener, fullurl, *args, **kwargs)

        def direct(director, request):
            self.check(request.url)
            return original_direct(director, request)

        def build(ydl, handlers, preferences=None):
            # curl_cffi follows redirects inside C; no Python request-before-send hook exists there.
            # Keep the two transports whose every redirect is covered above. Required impersonation fails normally.
            handlers = [h for h in handlers if h.RH_KEY in ('Requests', 'Urllib')]
            return original_build(ydl, handlers, preferences)

        def external(_downloader, _filename, _info):
            # Native HLS can fall back to FFmpeg on unsupported manifests. It must fail closed then:
            # a subprocess can otherwise follow HTTP redirects and nested manifests outside these hooks.
            self.refuse(EXTERNAL_TEXT)

        def install(owner, name, replacement):
            original = getattr(owner, name)
            setattr(owner, name, replacement)
            self._stack.callback(setattr, owner, name, original)

        try:
            install(requests.Session, 'send', send)
            install(OpenerDirector, 'open', open_url)
            install(RequestDirector, 'send', direct)
            install(yt_dlp.YoutubeDL, 'build_request_director', build)
            install(ExternalFD, 'real_download', external)
        except BaseException:
            self._stack.close()
            raise
        return self

    def __exit__(self, typ, value, traceback):
        self._stack.close()
        # Runners intentionally catch per-file failures. A refused request must still stop the task permanently.
        if self.reason:
            raise PermanentError(self.reason) from value
        return False
