"""Real yt-dlp/local-CDN destinations with legal Windows roots longer than 120.

The outer og_tmp owns every possible truncated sibling, including the baseline
failure. No public endpoint or account is contacted; extraction is a local fake
while the real downloader, filename policy and skip/size decisions execute.
"""
from pathlib import Path
import re
from types import SimpleNamespace

import pytest

from cozone.core import trash
from cozone.engines import bilibili_engine as BLE
from cozone.engines import ytdl_runner as YR
from tests import test_quality_caps as QC
from tests import test_sites_engine as ST
from tests.test_sites_engine import _offline as _offline, cdn as cdn


def _long_root(og_tmp, literal_suffix=""):
    # Every truncated destination still shares og_tmp's complete owned prefix.
    assert len(str(og_tmp)) < 120
    folder = og_tmp / ("p" * (126 - len(str(og_tmp)) - 1 - len(literal_suffix)) + literal_suffix)
    assert len(str(folder)) == 126
    folder.mkdir()
    return folder


def _video(cdn, title, **metadata):
    def result(ie, url):
        info = ST._video(cdn)(ie, url)
        info["title"] = title() if callable(title) else title
        return dict(info, **metadata)
    return result


def test_long_static_root_keeps_payload_hook_target_and_deleted_retry(cdn, og_tmp, monkeypatch):
    folder = _long_root(og_tmp)
    title = ["A" * 190]
    ST.install_ie(monkeypatch, r"https?://tube\.example/v/(?P<id>\w+)", _video(cdn, lambda: title[0]))
    spec = ST.sites_spec("https://tube.example/v/abc", folder)
    template = str(folder / "%(upload_date)s_%(id)s_%(title)s.%(ext)s")
    em, _ = ST.make_em()
    observed = []

    def target_before_filter(info):
        observed.append(Path(yr.ydl.prepare_filename(info)))

    with YR.YtdlRunner(spec, em, template, info_hook=target_before_filter) as yr:
        assert yr.download(spec.url)
    files = list(folder.glob("*.mp4"))
    assert len(files) == 1 and files[0].read_bytes() == cdn.files["v.mp4"]
    saved = files[0]
    assert len(saved.stem) == 120 and len(str(saved) + ".part") < 260
    assert re.match(r"\d{8}_abc_", saved.name)
    assert observed and all(path.parent == folder for path in observed)
    assert em.ok == 1 and em.fail == 0

    trash.record_deleted([str(saved)])
    saved.unlink()
    before = len(cdn.stats.requests)
    title[0] = "Changed title" * 20
    em2, _ = ST.make_em()
    with YR.YtdlRunner(spec, em2, template) as retry:
        retry.download(spec.url)
    assert retry.skip == em2.skip == 1 and em2.ok == em2.fail == 0
    assert len(cdn.stats.requests) == before and not list(folder.glob("*.mp4"))


def test_long_static_cap_reports_the_intact_target(og_tmp):
    folder = _long_root(og_tmp)
    runner, em = QC._runner(folder, max_file_mb=1)
    with runner:
        info = runner.ydl.process_ie_result(QC._bili_info(), download=False)
        for stream in info["requested_formats"]:
            stream["filesize"] = 700 * 1024
        runner._announce(info)
        assert runner._match_filter(info) == "超过大小上限 1 MB"
    assert em.files == [("skip", str(folder / "BV1wP4y1P72h.mp4"), "超过大小上限 1 MB")]
    assert not list(folder.glob("*.mp4"))


@pytest.mark.parametrize("site,author,fallback", [
    ("tube.example", "bob", False),
    ("fakesite.example", "carol", True),
    ("tube.example", "literal%OG_V026_PATH_TOKEN%$OG_V026_PATH_TOKEN", False),
    ("tube.example", "O'Connor%OG_V026_PATH_TOKEN%$OG_V026_PATH_TOKEN", False),
], ids=["native", "gallery-fallback", "literal-author", "quoted-literal-author"])
def test_long_sites_root_preserves_site_and_author(cdn, og_tmp, monkeypatch, site, author, fallback):
    folder = _long_root(og_tmp)
    monkeypatch.setenv("OG_V026_PATH_TOKEN", "EXPANDED")
    ST.install_ie(monkeypatch, r"https?://" + re.escape(site) + r"/v/(?P<id>\w+)",
                  _video(cdn, "Hello world", uploader=author))
    if fallback:
        ST.install_site(monkeypatch, [])
    em, _ = ST.run(ST.sites_spec("https://" + site + "/v/abc", folder))
    expected = folder / "sites" / site / author
    files = list(expected.glob("*.mp4"))
    assert em.ok == 1 and em.fail == 0 and len(files) == 1
    assert files[0].parent == expected and files[0].read_bytes() == cdn.files["v.mp4"]
    assert re.fullmatch(r"\d{8}_abc_Hello world\.mp4", files[0].name)
    assert len(str(files[0]) + ".part") < 260


def test_long_sites_root_keeps_literal_percent_prefix(cdn, og_tmp, monkeypatch):
    folder = _long_root(og_tmp, "%%root")
    ST.install_ie(monkeypatch, r"https?://tube\.example/v/(?P<id>\w+)", _video(cdn, "Hello world"))
    em, _ = ST.run(ST.sites_spec("https://tube.example/v/abc", folder))
    expected = folder / "sites" / "tube.example" / "bob"
    files = list(expected.glob("*.mp4"))
    assert em.ok == 1 and em.fail == 0 and len(files) == 1
    assert files[0].read_bytes() == cdn.files["v.mp4"]
    assert len(str(files[0]) + ".part") < 260


def test_long_bilibili_dynamic_series_keeps_its_folder(cdn, og_tmp, monkeypatch):
    folder = _long_root(og_tmp, "%%root")
    monkeypatch.setenv("OG_V026_PATH_TOKEN", "EXPANDED")
    series = "literal%OG_V026_PATH_TOKEN%$OG_V026_PATH_TOKEN"
    ST.install_ie(monkeypatch, r"https?://www\.bilibili\.com/cheese/play/(?P<id>\w+)",
                  _video(cdn, "Hello world", series=series))
    monkeypatch.setattr(BLE, "_patch_ytdlp_mirrors", lambda: None)
    em, _ = ST.make_em()
    spec = ST.spec_for("bilibili", "https://www.bilibili.com/cheese/play/ep1", folder)
    engine = BLE.BilibiliEngine()
    engine.spec, engine.em, engine.api = spec, em, SimpleNamespace(prepare=lambda: None, _ready=False)
    engine._generic(spec.url, "Generic", "unused")
    expected = folder / "bilibili" / "Generic" / series
    files = list(expected.glob("*.mp4"))
    assert em.ok == 1 and em.fail == 0 and len(files) == 1
    assert files[0].parent == expected and files[0].read_bytes() == cdn.files["v.mp4"]
    assert re.fullmatch(r"\d{8}_ep1_Hello world\.mp4", files[0].name)
    assert len(str(files[0]) + ".part") < 260
