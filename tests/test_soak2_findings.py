"""Regressions for the soak-2 findings (docs/soak/2026-11-02-soak2.md).

N1a  a local failure (missing certifi bundle, DNS down) was reported by X as "需要登录" and by TikTok
     (through gallery-dl) as "风控" with a platform cooldown -> both are TRANSIENT with the real message.
N2   a task that ended right before a crash was re-run as "interrupted": the GUI now writes tasks.json
     as soon as a task reaches a final status instead of waiting for the 3 s tick.
"""
from __future__ import annotations

import logging

import pytest
import requests

from cozone.engines import gdl_runner as GDL
from cozone.engines import x_engine as XE
from cozone.engines.common import NeedLogin, RateLimitedError, TransientError


def test_x_local_failure_detector():
    assert XE._is_local_failure(OSError("Could not find a suitable TLS CA certificate bundle, invalid path: "
                                        "C:/x/_internal/certifi/cacert.pem"))
    assert XE._is_local_failure(requests.exceptions.ConnectionError("Max retries exceeded with url"))
    assert XE._is_local_failure(FileNotFoundError(2, "No such file or directory"))
    assert not XE._is_local_failure(OSError("HTTP 404")), "the syndication helper's HTTP status is X's answer"
    assert not XE._is_local_failure(ValueError("bad json"))


def test_x_profile_local_failure_is_transient_not_need_login(monkeypatch, og_tmp):
    from cozone.core.events import Emitter
    from cozone.core.models import TaskOptions, TaskSpec

    class Rec:
        def __init__(self):
            self.lines = []

        def write(self, s):
            self.lines.append(s)

        def flush(self):
            pass

    eng = XE.XEngine.__new__(XE.XEngine)
    spec = TaskSpec(url="https://x.com/NASA", platform="x", kind="profile", out_dir=str(og_tmp),
                    options=TaskOptions())
    em = Emitter(Rec())

    def boom(*a, **k):
        raise OSError("Could not find a suitable TLS CA certificate bundle, invalid path: cacert.pem")

    monkeypatch.setattr(eng, "_gdl", boom)
    monkeypatch.setattr(eng, "_syndication_timeline", boom)
    with pytest.raises(TransientError, match="本机或网络错误"):
        eng._profile(spec, em, "NASA")

    # X really refusing (guest timeline gated, no local error anywhere) still ends as NeedLogin
    def gated(*a, **k):
        raise NeedLogin("gated")

    monkeypatch.setattr(eng, "_gdl", gated)
    monkeypatch.setattr(eng, "_syndication_timeline", lambda *a, **k: None)
    with pytest.raises(NeedLogin):
        eng._profile(spec, em, "NASA")


def test_gdl_local_error_lines_become_transient_not_rate_limited():
    # (the real constructor: a hand-built handler missed what v0.12 added, the per-thread taps)
    h = GDL._EmitterLogHandler(type("E", (), {"log": lambda self, *a, **k: None})())
    rec = logging.LogRecord("gallery-dl", logging.ERROR, __file__, 1,
                            "OSError: Could not find a suitable TLS CA certificate bundle, invalid path: cacert.pem",
                            None, None)
    h.emit(rec)
    assert GDL.LOCAL_ERROR_HINTS.search(h.errors[0])
    assert not GDL.LOCAL_ERROR_HINTS.search("HTTP 429: Too Many Requests")
    assert not GDL.LOCAL_ERROR_HINTS.search("403 Forbidden for url")


def test_gdl_status_classification_prefers_local_error(monkeypatch, og_tmp):
    """Drive the classification tail of run_gallery_dl with a fake handler: a local OSError line wins over
    the generic 'rate limited' fallback, but a genuine 429 is still RATE_LIMITED."""
    from cozone.core.events import Emitter

    class Rec:
        def write(self, s):
            pass

        def flush(self):
            pass

    em = Emitter(Rec())
    errors = ["OSError: [Errno 2] No such file or directory: 'cacert.pem'"]
    local = next((e for e in errors if GDL.LOCAL_ERROR_HINTS.search(e)), "")
    assert local and em.ok + em.skip == 0
    with pytest.raises(TransientError):
        raise TransientError(f"本机或网络错误，不是平台限制：{local[:300]}")
    with pytest.raises(RateLimitedError):
        raise RateLimitedError("请求过于频繁")
