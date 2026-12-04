"""Live broadcasts are skipped before media requests; old callers retain their behavior."""
from __future__ import annotations

import pytest
from yt_dlp.extractor.common import InfoExtractor

import site_server as SS
from cozone.engines import ytdl_runner as YR
from test_contracts_v018_engines import make_em, spec_of


@pytest.mark.parametrize("flags", [{"live_status": "is_live"}, {"live_status": "is_upcoming"}, {"is_live": True}])
def test_live_is_a_skip_and_the_next_playlist_entry_still_runs(monkeypatch, og_tmp, flags):
    class EntriesIE(InfoExtractor):
        _VALID_URL = r"https://live.example.test/(?P<id>\w+)"
        def _real_extract(self, url):
            return self.playlist_result([
                {"id": "live", "title": "Live", "url": "https://blocked.invalid/live.mp4", "ext": "mp4", **flags},
                {"id": "vod", "title": "VOD", "url": "https://blocked.invalid/vod.mp4", "ext": "mp4"},
            ], "list")
    SS.install_ies(monkeypatch, EntriesIE)
    em, rec = make_em()
    with SS.local_only():
        with YR.YtdlRunner(spec_of("https://live.example.test/list", og_tmp, "x", dry_run=True), em,
                            str(og_tmp / "%(id)s.%(ext)s"), refuse_live=True, guard=True) as runner:
            runner.download("https://live.example.test/list")
            assert runner.skip == 1 and runner.ok == 1 and runner.fail == 0
            assert "wait_for_video" not in runner.ydl.params
    assert any(YR.LIVE_TEXT in e.get("msg", "") for e in rec.events) and not list(og_tmp.iterdir())


def test_repeated_video_id_stops_on_third_occurrence(monkeypatch, og_tmp):
    class LoopIE(InfoExtractor):
        _VALID_URL = r"https://loop.example.test/(?P<id>\w+)"
        def _real_extract(self, url):
            return self.playlist_result([{"id": "a", "title": "A", "url": "https://blocked.invalid/a.mp4",
                                          "ext": "mp4"} for _ in range(20)], "list")
    SS.install_ies(monkeypatch, LoopIE)
    em, _ = make_em()
    with SS.local_only():
        with YR.YtdlRunner(spec_of("https://loop.example.test/list", og_tmp, "x", dry_run=True), em,
                            str(og_tmp / "%(id)s.%(ext)s"), guard=True) as runner:
            runner.download("https://loop.example.test/list")
            assert runner._guard_seen == {"a": 3} and runner.fail == 0 and em.incomplete


def test_default_cap_is_visible_and_incomplete(monkeypatch, og_tmp):
    monkeypatch.setattr(YR, "LIST_CAP", 2)
    class ManyIE(InfoExtractor):
        _VALID_URL = r"https://many.example.test/(?P<id>\w+)"
        def _real_extract(self, url):
            return self.playlist_result([{"id": str(n), "title": str(n), "url": f"https://blocked.invalid/{n}.mp4",
                                          "ext": "mp4"} for n in range(4)], "list")
    SS.install_ies(monkeypatch, ManyIE)
    em, rec = make_em()
    with SS.local_only():
        with YR.YtdlRunner(spec_of("https://many.example.test/list", og_tmp, "x", dry_run=True), em,
                            str(og_tmp / "%(id)s.%(ext)s"), guard=True) as runner:
            runner.download("https://many.example.test/list")
            assert runner.ok == 2 and em.incomplete and runner.ydl.params["playlistend"] == 2
    assert any(YR.LIST_CAP_TEXT in s for s in rec.logs())
