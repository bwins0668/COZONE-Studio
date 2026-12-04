"""Existing MP4 plus real selected VTT bytes use the worker's shared media wallet."""

from pathlib import Path
import io
import time

import pytest
import yt_local as YT

from cozone.core import worker
from cozone.core.bandwidth_budget import BandwidthPool, BudgetConfig, ENV_KEY
from cozone.core.events import Emitter
from cozone.engines.bandwidth_runtime import MediaBudget, active_budget
from tests import bandwidth_evidence as BE

VID = "subtitle001"
URL = "https://www.youtube.com/watch?v=" + VID
HEADER = b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nOwned subtitle\n\nNOTE padding\n"
BODY = HEADER + b"x" * (128 * 1024 - len(HEADER))


@pytest.mark.parametrize("cancel", [False, True], ids=["existing-mp4-only-large-vtt", "real-control-cancel"])
def test_real_selected_vtt_is_charged_without_redownloading_existing_video(cancel, monkeypatch, og_tmp, fresh_appdata):
    world = YT.World(monkeypatch, og_tmp)
    try:
        info = world.video(VID)
        world.gv.add("budget-vtt", BODY)
        world.gv.add("not-selected-next", HEADER)
        info["subtitles"] = {
            "en": [{"ext": "vtt", "url": world.gv.url("budget-vtt", 0)}],
            "fr": [{"ext": "vtt", "url": world.gv.url("not-selected-next", 0)}],
        }
        first = world.run(URL)
        assert not first.errors
        movie = next(Path(item[1]) for item in first.files("ok") if Path(item[1]).suffix == ".mp4")
        movie_bytes = movie.read_bytes()
        assert not list(movie.parent.glob("*.vtt")) and world.gv.gets("budget-vtt") == []
        before = len(world.gv.gets())
        spec = world.spec(URL)
        tracks = [{"language": "en", "source": "manual"}]
        if cancel:
            tracks.append({"language": "fr", "source": "manual"})
        spec.options.youtube_subtitles = {"video_id": VID, "tracks": tracks}
        original_spec = spec.to_json()
        lease = BandwidthPool(BudgetConfig(32 * 1024, 1)).reserve(spec)
        monkeypatch.setenv(ENV_KEY, lease.worker_env({})[ENV_KEY])
        original_throttle = MediaBudget.throttle
        charged = []
        wallets = set()
        stream = io.StringIO()
        emitter = Emitter(stream)

        def observe_real_charge(self, size):
            wallets.add(id(self))
            charged.append(size)
            if cancel and sum(charged) > 0:
                emitter.control.put(dict(op="stop", why="cancel"))
            return original_throttle(self, size)

        monkeypatch.setattr(MediaBudget, "throttle", observe_real_charge)
        started = time.monotonic()
        worker.run_worker(spec, emitter)
        elapsed = time.monotonic() - started
        result = YT.Result(stream.getvalue())
        subtitle = movie.with_name(movie.stem + ".sub.manual.en.vtt")
        gets = world.gv.gets()[before:]
        BE.emit(
            "subtitle-budget-" + str(cancel),
            dict(
                seconds=elapsed,
                charged_bytes=sum(charged),
                body_bytes=len(BODY),
                wallets=len(wallets),
                requests=gets,
                events=result.events,
            ),
        )
        assert movie.read_bytes() == movie_bytes
        assert {row[1] for row in gets} == {"budget-vtt"}, "subtitle backfill cannot fetch video or unselected language"
        assert len(wallets) == 1 and active_budget() is None
        assert spec.to_json() == original_spec
        if cancel:
            assert result.done.get("stopped") and result.done["incomplete"]
            assert 0 < sum(charged) < len(BODY)
            assert not subtitle.exists() and not list(movie.parent.glob("*.subtitle-tmp"))
        else:
            assert not result.errors and not result.done["incomplete"]
            assert subtitle.read_bytes() == BODY
            assert sum(charged) == len(BODY)
            assert 3.5 <= elapsed <= 10, elapsed
    finally:
        world.close()
