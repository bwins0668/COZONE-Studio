"""Real worker subprocess bootstrap: only external HTTP/extractor fixtures are replaced."""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

# File-script and -I entry points must not depend on pytest's ambient import path.
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]


def main():
    import pytest
    import site_server as SS
    from gallery_dl import extractor
    from gallery_dl.extractor.common import Extractor, Message
    from cozone.core.models import TaskSpec
    from cozone.core.worker import run_worker
    from cozone.core.worker_proc import read_spec

    config = json.loads(Path(os.environ["OG_V018_E2E_CONFIG"]).read_text("utf-8"))
    patch = pytest.MonkeyPatch()
    mapping = config["origins"]

    class Transport:
        def local(self, url):
            u = urlsplit(url)
            base = urlsplit(mapping[u.hostname])
            return urlunsplit((base.scheme, base.netloc, u.path, u.query, u.fragment))

        def public(self, url):
            u = urlsplit(url)
            host = next(h for h, origin in mapping.items() if urlsplit(origin).netloc == u.netloc)
            return urlunsplit(("https", host, u.path, u.query, u.fragment))

    SS.rewrite_transport(patch, Transport(), mapping)
    patch.setattr(Extractor, "sleep", lambda *args, **kwargs: None)
    patch.setattr(Extractor, "wait", lambda *args, **kwargs: None)
    real_find = extractor.find

    class LocalSite(Extractor):
        category, subcategory = "v018fixture", "post"
        directory_fmt, filename_fmt, archive_fmt = ("{category}",), "{filename}.{extension}", "{id}"
        pattern = re.compile(r"https://(?:slow|fast|gallery)\.example/post/(?P<id>\d+)")

        def items(self):
            host = urlsplit(self.url).hostname
            response = self.request(f"https://{host}/api/{self.groups[0]}", retries=0, expected=(429,), interval=False)
            if response.status_code == 429:
                self.log.info("Waiting for %s seconds (429 Too Many Requests)", response.headers["Retry-After"])
                time.sleep(90)   # A genuine waiting worker must be stopped by the scheduler to yield its slot.
                return
            item = response.json()
            kw = {"id": self.groups[0], "user": "alice", "filename": self.groups[0], "extension": "jpg"}
            yield Message.Directory, "", kw
            yield Message.Url, item["image"], kw

    def find(url):
        match = LocalSite.pattern.fullmatch(url)
        return LocalSite(match) if match else real_find(url)

    patch.setattr(extractor, "find", find)
    spec = TaskSpec.from_json(read_spec())
    spec.ffmpeg = SS.ffmpeg_exe()
    with SS.local_only() as guard:
        original_refuse = guard.refuse
        def refused(message):
            # Persist before raising: even an engine that catches the refusal, or a
            # waiting worker killed before its context exits, must fail the parent test.
            with Path(config["network_attempts"]).open("a", encoding="utf-8") as log:
                log.write(f"{os.getpid()}: {message}\n")
            original_refuse(message)
        guard.refuse = refused
        run_worker(spec)
    assert not guard.attempts
    patch.undo()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
