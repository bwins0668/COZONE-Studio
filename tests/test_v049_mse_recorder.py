"""v0.49 P6 MSE 录制组装：合成 fMP4/EBML 字节验证 init 识别/run 切分/去重/上限（纯逻辑，禁网）。"""
from __future__ import annotations

from cozone.core import mse_recorder as R


def box(kind: bytes, payload: bytes, *, large: bool = False) -> bytes:
    if large:
        return (1).to_bytes(4, "big") + kind + (16 + len(payload)).to_bytes(8, "big") + payload
    return (8 + len(payload)).to_bytes(4, "big") + kind + payload


def fmp4_init(pad: int = 5000) -> bytes:
    return box(b"ftyp", b"isom" + b"\x00" * 8) + box(b"moov", b"\x00" * pad)


def fmp4_media(tag: bytes = b"a", pad: int = 2000) -> bytes:
    return box(b"moof", tag * 16) + box(b"mdat", tag * pad)


def vint(value: int, length: int) -> bytes:
    marker = 1 << (7 * length)
    return (value | marker).to_bytes(length, "big")


def ebml_init(pad: int = 5000) -> bytes:
    header = b"\x1a\x45\xdf\xa3" + vint(4, 1) + b"\x00" * 4
    segment = b"\x18\x53\x80\x67" + b"\x01\xff\xff\xff\xff\xff\xff\xff"  # unknown size
    void = b"\xec" + vint(pad, 2) + b"\x00" * pad
    return header + segment + void


def ebml_cluster(tag: bytes = b"c", pad: int = 2000) -> bytes:
    return b"\x1f\x43\xb6\x75" + vint(pad, 2) + tag * pad


# ---------------------------------------------------------------- init recognition
def test_is_init():
    assert R.is_init(fmp4_init())
    assert R.is_init(box(b"moov", b"x" * 32))
    assert R.is_init(ebml_init())
    assert not R.is_init(fmp4_media())
    assert not R.is_init(b"random bytes here")


def test_fmp4_init_length():
    init = fmp4_init()
    assert R.fmp4_init_length(init) == len(init)
    assert R.fmp4_init_length(init + fmp4_media()) == len(init)
    assert R.fmp4_init_length(box(b"ftyp", b"isom")) is None  # no moov
    large = box(b"ftyp", b"isom") + box(b"moov", b"\x00" * 100, large=True)
    assert R.fmp4_init_length(large) == len(large)
    assert R.fmp4_init_length(b"\x00\x00") is None


def test_webm_init_length():
    init = ebml_init()
    cluster = ebml_cluster()
    assert R.webm_init_length(init + cluster) == len(init)
    assert R.webm_init_length(init) == len(init)  # no cluster: whole data is init
    assert R.webm_init_length(b"not ebml") is None


def test_extension_for():
    assert R.extension_for("video/webm") == "webm"
    assert R.extension_for("video/mp2t") == "ts"
    assert R.extension_for("audio/mp4; codecs=mp4a.40.2") == "m4a"
    assert R.extension_for("video/mp4") == "mp4"
    assert R.extension_for("") == "mp4"


# ---------------------------------------------------------------- recorder assembly
def test_init_then_media_forms_one_run():
    rec = R.MSERecorder()
    init, media = fmp4_init(), fmp4_media()
    assert rec.append("sb0", "video/mp4", init)
    assert rec.append("sb0", "video/mp4", media)
    results = rec.finish()
    assert len(results) == 1
    assert results[0].data == init + media
    assert results[0].extension == "mp4" and not results[0].switched


def test_duplicate_init_stripped():
    rec = R.MSERecorder()
    init = fmp4_init()
    assert rec.append("sb0", "video/mp4", init)
    assert not rec.append("sb0", "video/mp4", init)  # repeated init dropped
    assert rec.append("sb0", "video/mp4", fmp4_media())
    assert rec.finish()[0].data == init + fmp4_media()


def test_different_init_starts_new_run_and_finish_picks_largest():
    rec = R.MSERecorder()
    init_a, init_b = fmp4_init(5000), fmp4_init(6000)
    rec.append("sb0", "video/mp4", init_a)
    rec.append("sb0", "video/mp4", fmp4_media(b"a", 1000))
    rec.append("sb0", "video/mp4", init_b)  # resolution switch
    rec.append("sb0", "video/mp4", fmp4_media(b"b", 9000))
    results = rec.finish()
    assert len(results) == 1 and results[0].switched
    assert results[0].data == init_b + fmp4_media(b"b", 9000)  # largest run wins


def test_media_before_init_dropped():
    rec = R.MSERecorder()
    assert not rec.append("sb0", "video/mp4", fmp4_media())
    assert rec.finish() == []


def test_change_type_clears_init():
    rec = R.MSERecorder()
    rec.append("sb0", "video/mp4", fmp4_init())
    rec.append("sb0", "video/mp4", fmp4_media())
    rec.change_type("sb0", "video/webm")
    assert not rec.append("sb0", "video/webm", ebml_cluster())  # no init after change
    rec.append("sb0", "video/webm", ebml_init())
    rec.append("sb0", "video/webm", ebml_cluster(b"c", 9000))
    results = rec.finish()
    assert len(results) == 1 and results[0].extension == "webm"
    assert results[0].data == ebml_init() + ebml_cluster(b"c", 9000)


def test_cap_stops_recording():
    rec = R.MSERecorder(max_bytes=10000)
    rec.append("sb0", "video/mp4", fmp4_init(5000))
    rec.append("sb0", "video/mp4", fmp4_media(b"a", 9000))  # crosses cap
    assert rec.capped
    assert not rec.append("sb0", "video/mp4", fmp4_media(b"b", 100))


def test_finish_drops_tiny_tracks():
    rec = R.MSERecorder()
    rec.append("sb0", "video/mp4", box(b"ftyp", b"isom") + box(b"moov", b"x" * 16))
    rec.append("sb0", "video/mp4", fmp4_media(b"a", 10))
    assert rec.finish() == []  # below 4096 bytes


def test_multiple_tracks_independent():
    rec = R.MSERecorder()
    rec.append("v", "video/mp4", fmp4_init())
    rec.append("v", "video/mp4", fmp4_media(b"v", 3000))
    rec.append("a", "audio/mp4", fmp4_init(4500))
    rec.append("a", "audio/mp4", fmp4_media(b"a", 3000))
    results = {r.sb: r for r in rec.finish()}
    assert set(results) == {"v", "a"}
    assert results["a"].extension == "m4a"
    assert results["v"].data.startswith(fmp4_init())