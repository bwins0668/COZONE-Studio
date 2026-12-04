"""Offline input, execution, child and recovery behavior for per-link kernel faults."""
import pytest

from cozone.core import sites
from cozone.core.errors import PermanentError
from cozone.core.input_analysis import analyse_input, candidates_from_text
from cozone.engines.sites_engine import SitesEngine
from tests.test_gdl_media import make_em, spec_for

URL = "https://public-matcher.example/watch/17"


class PublicVideo:
    IE_NAME = "public-video"

    @classmethod
    def ie_key(cls):
        return "PublicVideo"

    @classmethod
    def suitable(cls, url):
        return url == URL

    @classmethod
    def working(cls):
        return True


def fault(*args):
    raise RuntimeError("private-fault-detail-must-not-appear")


@pytest.fixture
def kernels(monkeypatch):
    tables = sites._Kernels()
    tables.gdl_find = lambda url: None
    tables.ytdl_owned = []
    tables.ytdl_free = [PublicVideo]
    tables.ytdl_by_key = {}
    tables.ready = True
    tables.degraded = ""
    monkeypatch.setattr(sites, "_K", tables)
    monkeypatch.setattr(sites, "_CACHE", {})
    return tables


@pytest.mark.parametrize("stage,kernel", [
    ("working", "yt-dlp"),
    ("gallery-find", "gallery-dl"),
    ("owned-pattern", "yt-dlp"),
    ("free-pattern", "yt-dlp"),
])
def test_local_failure_reaches_input_and_refuses_engine_until_repaired(monkeypatch, kernels, og_tmp, stage, kernel):
    class UnknownPattern(PublicVideo):
        suitable = classmethod(fault)

    with monkeypatch.context() as injection:
        if stage == "working":
            injection.setattr(PublicVideo, "working", classmethod(fault))
        elif stage == "gallery-find":
            injection.setattr(kernels, "gdl_find", fault)
        elif stage == "owned-pattern":
            injection.setattr(kernels, "ytdl_owned", [(UnknownPattern, "youtube")])
        else:
            injection.setattr(kernels, "ytdl_free", [UnknownPattern, PublicVideo])
        result = sites.match(URL)
        assert result.verdict == "undecided" and result.kernel == kernel
        assert kernel in result.reason and "本地" in result.reason
        assert "private-fault-detail" not in result.reason
        assert result.reason in result.label()
        row, = analyse_input(candidates_from_text(URL, 1), site_verdicts={URL: result}).rows
        assert row.decision == "needs_judgement" and row.reason == result.reason
        spec = spec_for("sites", URL, og_tmp)
        em, events = make_em()
        engine = SitesEngine()
        injection.setattr(engine, "_ytdl", lambda *args: pytest.fail("started an extractor after matcher failure"))
        injection.setattr(engine, "_gallery_dl", lambda *args: pytest.fail("started an extractor after matcher failure"))
        with pytest.raises(PermanentError) as caught:
            engine.run(spec, em)
        assert str(caught.value) == result.reason
        assert not events.files()
        assert sites.match_cached(URL) != result, "the next local check must be able to retry"
        assert sites.match("https://www.instagram.com/p/fixture/").verdict == "owned"
    repaired = sites.match(URL)
    assert repaired.verdict == "ok" and repaired.kernel == "yt-dlp"
    assert sites.match_cached(URL) == repaired


@pytest.mark.parametrize("stage", ["gallery-find", "owned-pattern"])
def test_child_and_gallery_fallback_require_a_finished_owner_check(kernels, stage):
    class MaybeOwned(PublicVideo):
        suitable = classmethod(fault)

    if stage == "gallery-find":
        kernels.gdl_find = fault
    else:
        kernels.ytdl_owned = [(MaybeOwned, "youtube")]
    reason = sites.child_reason(URL)
    assert reason and "本地" in reason and "private-fault-detail" not in reason
    assert sites.ytdl_match_filter({"webpage_url": URL})
    assert not sites.ytdl_working(URL)


def test_normal_negative_answers_and_healthy_fallback_stay_distinct(kernels, monkeypatch):
    assert sites.match(URL).verdict == "ok"
    assert sites.ytdl_working(URL) and not sites.child_reason(URL)
    assert sites.match(URL + "/no-match").verdict == "unsupported"
    monkeypatch.setattr(PublicVideo, "working", classmethod(lambda cls: False))
    monkeypatch.setattr(sites, "_CACHE", {})
    assert sites.match(URL).verdict == "broken"
    assert not sites.ytdl_working(URL)
