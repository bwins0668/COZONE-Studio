"""v0.16 G2 P1: an anonymous Instagram grid that the server cuts with ``field_exception`` after some pages is
a cut at that depth, like the 429 wall - offline: the real worker (``run_worker``) -> the real Instagram engine -> the
real ``IGClient`` over a fake session that answers like www.instagram.com (HTTP 200, errors[field_exception], no data)
from post 120 on; a fake clock; five subscription-style updates 8 hours apart.

Before v0.16 every update was a forced full scan (GraphQL POSTs 11, 11, 11, 11, 11); now the depth is recorded, and
after two rounds at the same depth the listing rests (11, 11, 11, 1, 1) - the 429 wall's path stays as it was (pin
ig_429).
A one-off server error mid-grid still gets its forced rescans until the second round at the same depth.
"""
from __future__ import annotations

import io
import json
import random
import time
from types import SimpleNamespace

import pytest

from cozone.core import worker
from cozone.core.events import Emitter
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import base, common, ig_api
from cozone.engines import instagram_engine as ie
from test_engine_parsers import FakeResponse, FakeSession

T0 = 1_800_000_000.0
CONN = "xdt_get_owner_to_timeline_media_logged_out"
FIELD = {"errors": [{"message": "A server error field_exception occured. Check server logs for details.",
                     "severity": "ERROR", "path": [CONN, "edges"]}], "extensions": {"is_final": True}}


class _WritingDownloader:
    """MediaDownloader stand-in: a new file is written (1 byte) at once; nothing is fetched."""

    def __init__(self, spec, em, session=None, retries=3):
        self.em = em

    def add(self, url, path, headers=None, size=None) -> bool:
        self.em.add_total(1)
        existed = base.file_exists(path)
        if not existed:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")
        self.em.file("skip" if existed else "ok", str(path), "已存在" if existed else "")
        return existed

    def submit(self, fn, *a, count=True, **k):
        fn(*a, **k)

    def wait(self):
        pass

    def close(self):
        pass


@pytest.fixture
def grid(monkeypatch, og_tmp):
    clock = {"t": T0}
    posts: list = []

    def make(n_posts: int, wall: int, wall_runs=None):
        user = "deep_one"

        def node(k):
            code = f"DE{k:04d}"
            return {"code": code, "taken_at": int(T0 - 3600 * k), "media_type": 1,
                    "image_versions2": {"candidates": [{"url": f"https://ig.invalid/{code}.jpg", "width": 9,
                                                        "height": 9}]}}

        def handler(method, url, kw):
            if method == "POST":
                after = json.loads(kw["data"]["variables"]).get("after")
                posts.append(after)
                start = int(after[1:]) if after else 0
                if start >= wall and (wall_runs is None or state["run"] in wall_runs):
                    return FakeResponse(200, body=FIELD, url=url)
                end = min(start + 12, n_posts)
                info = {"has_next_page": end < n_posts}
                if end < n_posts:
                    info["end_cursor"] = f"c{end}"
                return FakeResponse(200, url=url, body={"data": {CONN: {"edges": [{"node": node(k)}
                                                                                  for k in range(start, end)],
                                                                        "page_info": info}}})
            return FakeResponse(200, '<html><script>"LSD",[],{"token":"lsd"}</script>'
                                     '<script>{"profile_id":"4242","is_private":false}</script></html>', url)

        def session(spec, headers=None):
            s = FakeSession()
            s.route(lambda m, u, kw: True, handler)
            return s

        state = {"run": 0}
        monkeypatch.setattr(common, "clock", lambda: clock["t"])
        monkeypatch.setattr(ig_api, "time", SimpleNamespace(sleep=lambda s: None, time=lambda: clock["t"],
                                                            monotonic=time.monotonic))
        monkeypatch.setattr(ie, "make_session", session)
        monkeypatch.setattr(ie, "MediaDownloader", _WritingDownloader)
        monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: None)
        monkeypatch.setattr(base, "DRY_RUN", False)

        def updates(n: int) -> list[int]:
            out = []
            for k in range(n):
                state["run"] = k
                clock["t"] = T0 + k * 8 * 3600
                random.seed(16 + k)
                mark = len(posts)
                spec = TaskSpec(url=f"https://www.instagram.com/{user}/", platform="instagram", kind="profile",
                                out_dir=str(og_tmp / "dl"), id=f"g2fc_{k}",
                                options=TaskOptions(stop_on_existing=10, sleep=0.0, captions=False, file_workers=1,
                                                    chunks=1))
                worker.run_worker(spec, Emitter(io.StringIO()))
                out.append(len(posts) - mark)
            return out

        return SimpleNamespace(updates=updates, folder=og_tmp / "dl" / "instagram" / user)

    return make


def test_a_field_exception_wall_rests_after_two_rounds(grid):
    g = grid(240, 120)
    assert g.updates(5) == [11, 11, 11, 1, 1]
    st = common.IncompleteMarker(g.folder).read()
    assert (st["depth"], st["stuck"]) == (120, common.STUCK_ROUNDS) and common._resting(st, T0 + 4 * 8 * 3600), st


def test_a_one_off_server_error_mid_grid_still_gets_its_rescan(grid):
    g = grid(60, 36, wall_runs={0})                  # only the first download is cut
    # the cut (3 pages + the refusal), then a full scan to the end (5 pages), then the incremental update
    assert g.updates(3) == [4, 5, 1]
    st = common.IncompleteMarker(g.folder).read()
    assert not st or not st.get("kind"), st              # complete again: no marker left
