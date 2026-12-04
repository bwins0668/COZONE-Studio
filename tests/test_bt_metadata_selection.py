"""Native loopback regression: selected magnets may fetch metadata, but no unchosen payload first."""
from __future__ import annotations

import time
from pathlib import Path

import pytest

import bt_local as BL
import native_deps
from cozone.core import torrent_meta as TM
from cozone.core.errors import DiskFullError
from cozone.engines import base
from cozone.engines import bt_engine as BE
from cozone.engines import bt_session

pytestmark = [native_deps.requires_libtorrent, pytest.mark.bt_open]


@pytest.fixture(autouse=True)
def isolated_bt(fresh_appdata, monkeypatch):
    monkeypatch.setattr(base, "DRY_RUN", False)
    first = len(bt_session.opened)
    yield
    for session in bt_session.opened[first:]:
        BL.assert_loopback(session)


def _selected_torrent(og_tmp, version):
    source = BL.payload(og_tmp / "source", {"show/a.mkv": 3 * BL.MB + 5,
                                            "show/sub/b.mkv": 2 * BL.MB + 9})
    data = BL.make_torrent(source, "show", version)
    info = TM.read_torrent(data)
    selected = next(i for i, f in enumerate(info.files) if f.path[-1] == "b.mkv")
    return source, data, info, selected


@pytest.mark.parametrize("version", ["v1", "v2", "hybrid"])
@pytest.mark.parametrize("metadata_alert", ["normal", "dropped"])
def test_selected_magnet_waits_for_safe_metadata_before_any_payload(
        og_tmp, monkeypatch, version, metadata_alert):
    """Hold the Python metadata handler while the native network thread is free to transfer.  This reproduces
    the selection race even without suite load; a status-loop fallback must release the hold as well."""
    source, data, info, selected = _selected_torrent(og_tmp, version)
    original = BE._Run.on_metadata
    held, released = [], []

    def delayed_metadata(run):
        if run.info is None:
            deadline = time.monotonic() + 0.4
            while True:
                status = run.handle.status()
                held.append((status.has_metadata, int(status.total_payload_download), int(status.flags)))
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.01)
        original(run)
        released.append(int(run.handle.flags()))

    monkeypatch.setattr(BE._Run, "on_metadata", delayed_metadata)
    if metadata_alert == "dropped":
        original_alert = BE._Run.on_alert

        def drop_metadata_alert(run, alert):
            if type(alert).__name__ != "metadata_received_alert":
                original_alert(run, alert)

        monkeypatch.setattr(BE._Run, "on_alert", drop_metadata_alert)
    seeder = BL.Seeder(data, source)
    try:
        root = og_tmp / "download" / "bt"
        events, _ = BL.run_engine(BL.bt_spec(BL.magnet_of(data), root,
                                             peers=[seeder.peer], files=[selected]))
    finally:
        seeder.close()
    flags = BL.lt().torrent_flags
    assert held and all(metadata for metadata, _, _ in held), events.lines[-20:]
    assert max(payload for _, payload, _ in held) == 0, "metadata handler must not race native payload requests"
    assert all(mask & int(flags.upload_mode) and not mask & int(flags.auto_managed) for _, _, mask in held)
    assert released and all(not mask & int(flags.upload_mode) for mask in released)
    assert not events.of("error") and events.of("done")[-1]["incomplete"] is False, events.lines[-20:]
    files = events.of("file")
    assert len(files) == 1 and Path(files[0]["path"]).name == "b.mkv"
    assert BL.digest(Path(files[0]["path"])) == BL.digest(source / "show" / "sub" / "b.mkv")
    fetched = max(int(event["got"]) for event in events.of("transfer"))
    assert info.files[selected].size <= fetched < info.files[selected].size + info.piece_length
    assert sorted(path.name for path in (root / "show").rglob("*") if path.is_file()) == ["b.mkv"]


def test_selected_magnet_rejected_for_space_never_releases_payload(og_tmp, monkeypatch):
    """Metadata can reveal a larger disk requirement: reject it while the payload hold is still in place."""
    source, data, _, selected = _selected_torrent(og_tmp, "v2")
    refused = []

    def no_room(run, remaining):
        status = run.handle.status()
        refused.append((remaining, int(status.total_payload_download), int(status.flags)))
        raise DiskFullError("test: metadata exceeds available space")

    monkeypatch.setattr(BE._Run, "_room", no_room)
    seeder = BL.Seeder(data, source)
    try:
        events, _ = BL.run_engine(BL.bt_spec(BL.magnet_of(data), og_tmp / "download" / "bt",
                                             peers=[seeder.peer], files=[selected]))
    finally:
        seeder.close()
    assert len(refused) == 1 and refused[0][0] > 0 and refused[0][1] == 0
    assert refused[0][2] & int(BL.lt().torrent_flags.upload_mode)
    assert not events.of("file")
    assert len(events.of("error")) == 1 and events.of("error")[0]["kind"] == "local"
    assert events.of("error")[0]["local"] == "disk"
