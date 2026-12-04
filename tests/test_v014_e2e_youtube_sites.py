"""v0.14 end to end, part 0: the worker child of tests/test_v014_e2e_youtube.py (a fake YouTube for the REAL worker).

The scheduler starts every worker through ``scheduler.worker_command``; the e2e points it at :func:`worker_command`, a
child Python that

* refuses every lookup / connection off this machine and logs it to ``$OG_E2E_NETLOG``
  (``test_v012_e2e_sites._guard_sockets``), and serves the fake B站 / 微博 / X of tests/test_v012_e2e_sites.py
  (``$OG_E2E_SITE``) - other platforms' tasks run beside the YouTube ones;
* builds a fake YouTube from the JSON file ``$OG_E2E_YT``, read when the task starts (a test changes a channel between
  two updates by rewriting it): ``tests/yt_local.FakeYouTube`` replaces yt-dlp's YoutubeIE / YoutubeTabIE; the
  videos' formats point at the test's fake googlevideo (127.0.0.1, its port and blob sizes in the file); a video can
  be an error text (yt-dlp's ``ExtractorError``), a geo block, or carry warnings (the JS-challenge solve failures);
  channel tabs and playlists are lazy pages, a page can raise (429 / incomplete data / the bot check);
* appends every video extraction (wall time, id, pid) to ``stamps``, every wait of the engine (wall time, seconds,
  pid) to ``sleeps`` and the TaskSpec it got to ``specs``; shortens the wait between a listing's videos to ``pace``
  ('safe') / ``fast`` seconds - a faster clock; everything else is the
  app's own code, the solver checks included (deno and yt-dlp-ejs of og\\venv-test, deno's cache in the test's
  %APPDATA%);
* then runs ``cozone.__main__.main()`` with ``--worker`` - what ``OmniGrab.exe --worker`` runs.

This module stays light (no Qt, no pytest): every worker of the e2e imports it.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.parse
from pathlib import Path

import test_v012_e2e_sites as SITES

TESTS = Path(__file__).resolve().parent
YT_ENV = "OG_E2E_YT"
BOT = ("Sign in to confirm you’re not a bot. Use --cookies-from-browser or --cookies for the authentication.")


def worker_command(code_root: Path | str = SITES.ROOT) -> list[str]:
    """The worker the scheduler starts (``scheduler.worker_command`` returns ``(this, None)``)."""
    code = ("import sys; sys.path[:0] = [{root!r}, {tests!r}]; import test_v014_e2e_youtube_sites as T; "
            "raise SystemExit(T.child_main())").format(root=str(code_root), tests=str(TESTS))
    return [sys.executable, "-X", "utf8", "-c", code]


class _Patch:
    """The one ``setattr`` FakeYouTube needs (a pytest MonkeyPatch without pytest: the process ends with the task)."""

    @staticmethod
    def setattr(obj, name, value) -> None:
        setattr(obj, name, value)


class _Remote:
    """The test's fake googlevideo as the format builders see it (``yt_local.ladder`` / ``fmt``): its port and the
    sizes of the blobs it serves."""

    def __init__(self, port: int, sizes: dict):
        self.port, self.sizes = int(port), {str(k): int(v) for k, v in sizes.items()}

    def size(self, key: str) -> int:
        return self.sizes[key]

    def add(self, key: str, data: bytes) -> str:
        raise RuntimeError(f"the blob {key} is not on the test's fake googlevideo")

    def url(self, key: str, itag, client: str = "TVHTML5", expire=None, **query) -> str:
        q = {"id": key, "itag": str(itag), "c": client, "n": "solved", **{k: str(v) for k, v in query.items()}}
        if expire is not None:
            q["expire"] = str(int(expire))
        return f"http://127.0.0.1:{self.port}/videoplayback?" + urllib.parse.urlencode(q)


def _error(what: str):
    import yt_local as YT
    from yt_dlp.utils import ExtractorError

    if what == "incomplete":
        return YT.incomplete_error()
    if what in ("429", "403", "404"):
        return YT.http_error(int(what))
    if what == "bot":
        return ExtractorError(BOT, expected=True)
    return ExtractorError(what, expected=True)


def _append(path: str, line: str) -> None:
    """One line to ``<path>.<pid>`` (a file per worker: two workers at once never write into one file)."""
    if path:
        with open(f"{path}.{os.getpid()}", "a", encoding="utf-8") as f:
            f.write(line + "\n")


def install_youtube(site: dict) -> None:
    """The fake YouTube of ``site`` (module docstring) in this process."""
    import yt_local as YT
    from yt_dlp.utils import ExtractorError, GeoRestrictedError

    from cozone.engines import youtube_engine as YE

    remote = _Remote(site.get("port") or 0, site.get("sizes") or {})
    fake = YT.FakeYouTube(_Patch())
    real_video = fake._video
    stamps = str(site.get("stamps") or "")

    def video(ie, url):
        _append(stamps, f"{time.time():.6f} {fake.vid_of(url)} {os.getpid()}")
        return real_video(ie, url)

    fake._video = video                    # (the patched extractor calls fake._video)
    for vid, d in (site.get("videos") or {}).items():
        if d.get("error"):
            fake.videos[vid] = ExtractorError(d["error"], expected=True, video_id=vid)
        elif d.get("geo"):
            fake.videos[vid] = GeoRestrictedError("The uploader has not made this video available in your country",
                                                  countries=["US"])
        else:
            fm = YT.ladder(remote, vid, **(d.get("ladder") or {}))
            fake.videos[vid] = YT.video_info(vid, fm, **(d.get("info") or {}))
    fake.warnings.update({k: list(v) for k, v in (site.get("warnings") or {}).items()})

    def listed(d: dict):
        pages = []
        for p in d.get("pages") or [[]]:
            if isinstance(p, dict):
                pages.append(YT.Page(error=_error(p["error"]) if p.get("error") else None, loop=bool(p.get("loop"))))
            else:
                pages.append(YT.Page(p))
        return YT.Listed(pages, title=d.get("title") or "测试频道 - Videos", webpage_url=d.get("webpage_url") or "",
                         meta=d.get("meta") or {})

    later = {}
    for key, d in (site.get("listings") or {}).items():
        if "tabs" in d:
            later[key] = d["tabs"]
        elif d.get("error"):
            fake.listings[key] = _error(d["error"])
        else:
            fake.listings[key] = listed(d)
    for key, tabs in later.items():
        fake.listings[key] = [(name, fake.listings[k]) for name, k in tabs if k in fake.listings]
    lo, hi = (site.get("pace") or (10.0, 20.0))[:2]
    fast = float(site.get("fast", 3.0))
    YE.YT_PACE_WAIT = {"safe": (float(lo), float(hi)), "fast": (fast, fast)}
    sleeps, real_sleep = str(site.get("sleeps") or ""), YE._sleep

    def sleep(secs):
        _append(sleeps, f"{time.time():.6f} {float(secs)!r} {os.getpid()}")
        real_sleep(secs)

    YE._sleep = sleep


def child_main() -> int:
    """The worker subprocess: guard, the fake sites, then ``omnigrab --worker`` with the TaskSpec from stdin."""
    SITES._guard_sockets(os.environ.get(SITES.NETLOG_ENV, ""))
    try:
        site = json.loads(Path(os.environ[SITES.SITE_ENV]).read_text("utf-8"))
    except (KeyError, OSError, ValueError):
        site = {}
    try:
        yt = json.loads(Path(os.environ[YT_ENV]).read_text("utf-8"))
    except (KeyError, OSError, ValueError):
        yt = {}
    data = sys.stdin.buffer.read()
    try:
        spec = json.loads(data.decode("utf-8-sig"))
        url = str(spec.get("url") or "")
    except ValueError:
        spec, url = {}, ""
    _append(str(yt.get("specs") or ""), json.dumps(spec, ensure_ascii=False))
    from cozone.engines import bilibili_engine as BLE
    from cozone.engines import weibo_engine as WBE
    from cozone.engines import x_engine as XE

    SITES._bili(site, BLE)
    SITES._weibo(site, WBE)
    SITES._x(site, XE, url)
    if spec.get("platform") == "youtube":
        install_youtube(yt)
    SITES.hand_on_spec(data)
    sys.argv = [sys.argv[0], "--worker"]
    from cozone.__main__ import main

    return int(main() or 0)
