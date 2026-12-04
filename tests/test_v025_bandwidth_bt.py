"""External unexecuted draft: real libtorrent session cap and loopback bytes."""

import time

import pytest

import bt_local as BL
import native_deps
from cozone.core import torrent_meta as TM
from cozone.core.bandwidth_budget import BandwidthPool, BudgetConfig, ENV_KEY
from cozone.engines import bt_session

pytestmark = [native_deps.requires_libtorrent, pytest.mark.bt_open]


def test_actual_bt_session_and_payload_obey_the_finite_worker_share(og_tmp, fresh_appdata, monkeypatch):
    src = BL.payload(og_tmp / "src", {"show/a.bin": 512 * 1024})
    data = BL.make_torrent(src, "show", "v1", piece=32 * 1024)
    seed = BL.Seeder(data, src, up_kb=4096)
    first = {id(session) for session in bt_session.opened}
    try:
        magnet = TM.store_torrent(data)
        spec = BL.bt_spec(
            magnet, og_tmp / "out", peers=[seed.peer], torrent=str(TM.torrent_path(TM.read_torrent(data).ident))
        )
        lease = BandwidthPool(BudgetConfig(64 * 1024, 1)).reserve(spec)
        monkeypatch.setenv(ENV_KEY, lease.worker_env({})[ENV_KEY])
        started = time.monotonic()
        ev, _ = BL.run_engine(spec, timeout=45)
        elapsed = time.monotonic() - started
        assert not ev.of("error"), ev.logs()
        assert (og_tmp / "out/show/a.bin").read_bytes() == (src / "show/a.bin").read_bytes()
        assert 6.0 <= elapsed <= 45, elapsed
        sessions = [session for session in bt_session.opened if id(session) not in first]
        assert len(sessions) == 1
        # Copied original settings are observed before native close, not inferred from TaskOptions.
        assert sessions[0].budget_download_bps == 64 * 1024
        BL.assert_loopback(seed.session, *sessions)
    finally:
        seed.close()
