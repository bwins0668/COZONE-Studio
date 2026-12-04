"""v0.11 contract table (engines/gdl_compat.py): the gallery-dl / yt-dlp internals OmniGrab's wrappers call or replace.

* the table matches the installed gallery-dl and yt-dlp (a newer bundled version that moved a name fails here
  first, before any user sees X / TikTok break)
* ``runtime_missing`` checks the job's own attributes (``metadata_http`` …) besides the module names
* ``run_gallery_dl`` with a missing name: gallery-dl's own download path (no native MediaDownloader, no TikTok
  helpers) and a warning -- the file still arrives; with every name present the native path is used
The updater side (a downloaded version lacking a name is refused) is in tests/test_updater.py.
"""
from __future__ import annotations

import types

import pytest

from cozone.core.events import Emitter
from cozone.engines import base, gdl_compat
from cozone.engines import gdl_runner as GDL
from cozone.engines import x_engine as XE

from test_gdl_media import GDL_HEADER, LocalCDN, Recorder, install_fake_extractor, spec_for, x_messages


@pytest.fixture
def cdn():
    c = LocalCDN({"a.jpg": b"J" * 5000})
    yield c
    c.close()


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setattr(base, "DRY_RUN", False)


def test_the_table_matches_the_installed_packages():
    assert gdl_compat.missing("gallery_dl") == []
    assert gdl_compat.missing("yt_dlp") == []
    assert gdl_compat.missing("og_unknown_pkg") == []
    assert gdl_compat.runtime_missing() == []


def test_names_are_checked_on_the_job_instance_too():
    job = types.SimpleNamespace(extractor=1, pathfmt=None, hooks=(), archive=None, out=None, status=0)
    assert gdl_compat.runtime_missing(job) == ["DownloadJob().metadata_http"]
    job.metadata_http = None
    assert gdl_compat.runtime_missing(job) == []
    assert gdl_compat.missing_names({"gallery_dl.job": ("DownloadJob.no_such_hook",), "og.no.such.module": ("x",)}) \
        == ["gallery_dl.job.DownloadJob.no_such_hook", "og.no.such.module（无法导入：ModuleNotFoundError）"]
    assert gdl_compat.describe([]) is None
    assert gdl_compat.describe([f"n{i}" for i in range(8)], 3) == "n0、n1、n2 等 8 项"


def _run_x(cdn, og_tmp, monkeypatch):
    install_fake_extractor(monkeypatch, x_messages(cdn), "https://x.com", "https://x.com/i/status/")
    rec = Recorder()
    em = Emitter(rec)
    status = GDL.run_gallery_dl(spec_for("x", "u", og_tmp), em, "https://x.com/i/status/1",
                                directory=["x", "{author[name]}"], filename=XE.GDL_FILENAME,
                                post_key_fields=("tweet_id", "id"))
    return status, em, rec


def test_native_download_path_when_every_name_is_there(cdn, og_tmp, monkeypatch):
    status, em, rec = _run_x(cdn, og_tmp, monkeypatch)
    assert status == 0 and em.ok == 1
    reqs = cdn.stats.for_path("a.jpg")
    assert reqs and GDL_HEADER not in reqs[0], "MediaDownloader fetched the file"
    assert "不完全兼容" not in rec.text()


def test_other_platforms_extractor_names_do_not_matter_at_run_time(monkeypatch):
    from gallery_dl.extractor import tiktok

    monkeypatch.delattr(tiktok.TiktokExtractor, "_extract_rehydration_data_user")
    gone = ["gallery_dl.extractor.tiktok.TiktokExtractor._extract_rehydration_data_user"]
    assert gdl_compat.runtime_missing(platform="x") == []
    assert gdl_compat.runtime_missing(platform="tiktok") == gone
    assert gdl_compat.missing("gallery_dl") == gone


def test_a_missing_job_attribute_falls_back_to_gallery_dls_own_download(cdn, og_tmp, monkeypatch):
    monkeypatch.setattr(gdl_compat, "runtime_missing", lambda job=None, platform="": ["DownloadJob().metadata_http"])
    status, em, rec = _run_x(cdn, og_tmp, monkeypatch)
    assert status == 0 and em.ok == 1 and em.fail == 0
    reqs = cdn.stats.for_path("a.jpg")
    assert reqs and all(GDL_HEADER in h for h in reqs), "gallery-dl's own downloader fetched the file"
    assert "当前 gallery-dl 版本不完全兼容（缺少 DownloadJob().metadata_http）" in rec.text()


def test_a_name_missing_in_the_running_gallery_dl_is_found_and_falls_back(cdn, og_tmp, monkeypatch):
    from gallery_dl import output

    monkeypatch.delattr(output.NullOutput, "progress")        # a gallery-dl that renamed one of its hooks
    status, em, rec = _run_x(cdn, og_tmp, monkeypatch)
    assert em.ok == 1 and "gallery_dl.output.NullOutput.progress" in rec.text()
    assert all(GDL_HEADER in h for h in cdn.stats.for_path("a.jpg"))
