"""COZONE v1.1.7 R18 verification suite: Lyrics Accuracy, Similarity Guard, Fast Overseas Fetch & Zero-Pos Clamp.

Covers:
1. Pure-instrumental classical & acoustic-reference skip rules (``Symphony No.``, ``Concerto``,
   ``Sonata``, ``Nocturne``, ``Prelude``, ``纯音乐``, ``Acoustic Reference``, ``校准``, ``扫频``)
   with zero false-positive pop lyrics on Mahler Symphony No. 5 or reference WAVs, while keeping
   vocal tracks (``夜曲 - 周杰伦``, ``Ditto - NewJeans``, ``大鱼 - 周深``, ``红豆 - 王菲``) enabled.
2. Title/artist similarity guard (``_is_lyrics_candidate_match``) across LRCLIB, NetEase, and QQ
   search hits + foreign-provider ``rid`` isolation.
3. Overseas-friendly fast bilingual ``.lrc`` fetch via LRCLIB (``/api/search`` & ``/api/get``),
   NetEase (``lrc`` + ``tlyric``), and QQ (base64 ``lyric`` + ``trans``) with ``2.5s`` default
   timeout, bilingual grace window, and per-host circuit breakers.
4. Zero-position clamp in ``active_lrc_index(lines, pos_ms)`` consistent with
   ``music_library_store.active_lrc_index``.
"""
from __future__ import annotations

import base64
import inspect
import socket
import time
from urllib.parse import parse_qs, urlsplit

import pytest

from cozone.core import music_lyrics as lrc_mod
from cozone.core.media_transport import MediaTransportError, MetadataResponse
from cozone.core.music_library_store import (
    LrcLine,
    active_lrc_index as store_active_lrc_index,
)
from cozone.core.music_lyrics import (
    _is_lyrics_candidate_match,
    active_lrc_index,
    clear_lyrics_cache,
    fetch_lyrics_for_track,
    is_instrumental_track,
    merge_bilingual_lrc,
    score_lrclib_candidate,
    select_best_lrclib_lyrics,
)
from cozone.core.qing_music_provider import (
    is_qing_node_tripped,
    reset_qing_circuit_breakers,
)


@pytest.fixture(autouse=True)
def _offline_isolated_lyrics_env(monkeypatch: pytest.MonkeyPatch):
    """Forbid real sockets and reset lyrics cache & circuit breakers per test."""

    def _forbid_network(*args, **kwargs):
        raise AssertionError(f"R18 offline test attempted real socket/DNS call: {args!r}")

    monkeypatch.setattr(socket, "create_connection", _forbid_network)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid_network)
    clear_lyrics_cache()
    reset_qing_circuit_breakers()
    yield
    clear_lyrics_cache()
    reset_qing_circuit_breakers()


# ============================================================================
# 1. Pure-Instrumental Classical & Reference WAV Rejection
# ============================================================================


@pytest.mark.parametrize(
    ("title", "artist", "album"),
    [
        ("Mahler: Symphony No. 5 in C-sharp Minor", "Gustav Mahler", "Berliner Philharmoniker"),
        ("Symphony No. 9 in D Minor, Op. 125", "Ludwig van Beethoven", ""),
        ("Piano Concerto No. 2 in C Minor, Op. 18", "Sergei Rachmaninoff", ""),
        ("Moonlight Sonata (Piano Sonata No. 14)", "Beethoven", ""),
        ("Nocturne in E-flat Major, Op. 9 No. 2", "Frédéric Chopin", ""),
        ("Prelude in C Major, BWV 846", "Johann Sebastian Bach", ""),
        ("天空之城 (纯音乐)", "久石让", ""),
        ("Acoustic Reference 24bit/96kHz Master", "Audio Lab", ""),
        ("耳机频响相位校准 Reference", "Test Bench", ""),
        ("20Hz-20kHz 对数扫频 WAV", "Signal Generator", ""),
    ],
)
def test_instrumental_classical_and_reference_tracks_skip_vocal_lookup(
    monkeypatch: pytest.MonkeyPatch,
    title: str,
    artist: str,
    album: str,
) -> None:
    """Classical instrumental works & acoustic reference WAVs skip vocal lyric lookup with 0 network calls."""
    network_calls: list[str] = []

    def _fail_if_called(url: str, **_kw):
        network_calls.append(url)
        return [
            {
                "trackName": "Random Pop Song",
                "artistName": "Pop Star",
                "syncedLyrics": "[00:05.00] Wrong pop lyric that must never appear",
            }
        ]

    monkeypatch.setattr(lrc_mod, "_fetch_json_safe", _fail_if_called)
    monkeypatch.setattr(lrc_mod, "_fetch_json_pinned", _fail_if_called)

    assert is_instrumental_track(title, artist, album) is True
    lines = fetch_lyrics_for_track(title, artist, album=album, source="wy", rid="186016", timeout=2.5)
    assert lines == []
    assert network_calls == [], f"Expected 0 network calls for instrumental track {title!r}, got {network_calls}"


@pytest.mark.parametrize(
    ("title", "artist"),
    [
        ("Ditto", "NewJeans"),
        ("大鱼", "周深"),
        ("红豆", "王菲"),
        ("夜曲", "周杰伦"),
        ("Yellow", "Coldplay"),
        ("Symphony", "Clean Bandit"),
        ("Bohemian Rhapsody", "Queen"),
        ("渡口", "蔡琴"),
    ],
)
def test_vocal_tracks_are_not_false_flagged_as_instrumental(title: str, artist: str) -> None:
    """Popular vocal songs (including 周杰伦《夜曲》 and Clean Bandit 'Symphony') must stay enabled."""
    assert is_instrumental_track(title, artist) is False


def test_classical_exact_match_guard_and_hard_instrumental_unconditional_rejection() -> None:
    """Classical titles require confirmed exact title+artist match; reference/纯音乐 tags always reject."""
    # Fuzzy / partial / wrong-artist candidates for classical titles MUST be rejected
    assert _is_lyrics_candidate_match(
        "Mahler: Symphony No. 5 in C-sharp Minor",
        "Gustav Mahler",
        "No. 5",
        "Mambo Pop",
    ) is False
    assert _is_lyrics_candidate_match(
        "Mahler: Symphony No. 5",
        "Berliner Philharmoniker",
        "Symphony",
        "Clean Bandit",
    ) is False
    assert _is_lyrics_candidate_match(
        "Nocturne in E-flat Major, Op. 9 No. 2",
        "Frédéric Chopin",
        "Nocturne",
        "Secret Garden",
    ) is False
    assert _is_lyrics_candidate_match(
        "Prelude in C Major",
        "Johann Sebastian Bach",
        "Prelude",
        "Bach",
    ) is False

    # Confirmed exact title + artist match on a classical-named vocal work is allowed in candidate check
    assert _is_lyrics_candidate_match(
        "Nocturne",
        "Secret Garden",
        "Nocturne",
        "Secret Garden",
    ) is True

    # Hard instrumental / acoustic reference / calibration / sweep ALWAYS reject even on exact strings
    for hard_title, hard_artist in (
        ("天空之城 (纯音乐)", "久石让"),
        ("Acoustic Reference 24bit/96kHz", "Reference Lab"),
        ("相位校准测试音", "Lab"),
        ("20Hz-20kHz 扫频", "Lab"),
        ("Ditto (Instrumental)", "NewJeans"),
    ):
        assert _is_lyrics_candidate_match(hard_title, hard_artist, hard_title, hard_artist) is False


def test_lrclib_instrumental_flag_and_platform_placeholder_lyrics_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LRCLIB rows flagged instrumental=True and NetEase/QQ '纯音乐，请欣赏' placeholders are discarded."""
    rows = [
        {
            "trackName": "Ditto",
            "artistName": "NewJeans",
            "duration": 185.0,
            "instrumental": True,
            "syncedLyrics": "[00:05.00] Fake instrumental text",
        }
    ]
    assert score_lrclib_candidate(rows[0], title="Ditto", artist="NewJeans", duration_s=185.0) < 0
    assert select_best_lrclib_lyrics(rows, title="Ditto", artist="NewJeans", duration_s=185.0) == ([], False)

    # Platform placeholder '纯音乐，请欣赏' must return []
    def _fake_placeholder(url: str, **_kw):
        if "music.163.com" in url:
            return {"lrc": {"lyric": "[99:00.00]纯音乐，请欣赏"}}
        return []

    monkeypatch.setattr(lrc_mod, "_fetch_json_safe", _fake_placeholder)
    monkeypatch.setattr(lrc_mod, "_fetch_lrc_plain_safe", lambda *_a, **_kw: "")
    monkeypatch.setattr(lrc_mod, "_lookup_netease_song_id", lambda *_a, **_kw: "")
    monkeypatch.setattr(lrc_mod, "_lookup_qq_songmid", lambda *_a, **_kw: "")

    assert fetch_lyrics_for_track("Cloud Atlas", "Tom Tykwer", source="wy", rid="123456", timeout=1.5) == []


# ============================================================================
# 2. Title/Artist Similarity Guard across LRCLIB, NetEase & QQ + Foreign RID Isolation
# ============================================================================


def test_candidate_similarity_accepts_legitimate_variants_and_rejects_mismatches() -> None:
    """Verify _is_lyrics_candidate_match accepts real title/artist variants and blocks wrong tracks."""
    # Legitimate matches
    assert _is_lyrics_candidate_match("Ditto", "NewJeans", "Ditto", "NewJeans") is True
    assert _is_lyrics_candidate_match("Ditto", "NewJeans", "Ditto", "New Jeans") is True
    assert _is_lyrics_candidate_match(
        "大鱼", "周深", "大鱼 (动画电影《大鱼海棠》印象曲)", "周深"
    ) is True
    assert _is_lyrics_candidate_match("红豆", "王菲", "红豆", "王菲 (Faye Wong)") is True
    assert _is_lyrics_candidate_match(
        "Stay With Me", "Miki", "Mayonaka no Door / Stay With Me", "Miki Matsubara"
    ) is True
    assert _is_lyrics_candidate_match(
        "Yellow", "Coldplay", "Yellow - 2020 Remaster", "Coldplay"
    ) is True

    # Mismatches that MUST be rejected
    assert _is_lyrics_candidate_match("Yellow", "Coldplay", "Yellow", "Other Tribute Band") is False
    assert _is_lyrics_candidate_match("Yellow", "Coldplay", "Yellow Submarine", "The Beatles") is False
    assert _is_lyrics_candidate_match("Ditto", "NewJeans", "Hype Boy", "NewJeans") is False
    assert _is_lyrics_candidate_match("Ditto", "NewJeans", "Ditto (Instrumental)", "NewJeans") is False
    assert _is_lyrics_candidate_match("大鱼", "周深", "大鱼 (伴奏)", "周深") is False
    assert _is_lyrics_candidate_match("红豆", "王菲", "红豆生南国的故事很长很长", "路人甲") is False
    assert _is_lyrics_candidate_match("大鱼", "周深", "大鱼", "周杰伦") is False
    assert _is_lyrics_candidate_match("Ditto", "", "Dittos Around The World", "Unknown") is False


def test_qq_and_netease_search_reject_unrelated_first_hit_and_select_true_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """QQ and NetEase search lookups must reject unrelated first hits and return '' instead of false positives."""
    deadline = time.monotonic() + 2.0

    # QQ returns only unrelated songs -> MUST return "" (not the first unrelated mid!)
    qq_unrelated = {
        "req": {
            "data": {
                "body": {
                    "song": {
                        "list": [
                            {
                                "mid": "001Unrelated1",
                                "name": "完全无关的流行歌",
                                "singer": [{"name": "某网红歌手"}],
                                "interval": 210,
                            },
                            {
                                "mid": "002WrongArtist",
                                "name": "红豆",
                                "singer": [{"name": "方大同"}],
                                "interval": 240,
                            },
                        ]
                    }
                }
            }
        }
    }
    monkeypatch.setattr(lrc_mod, "_fetch_json_pinned", lambda *_a, **_kw: qq_unrelated)
    assert lrc_mod._lookup_qq_songmid("红豆", "王菲", deadline, duration_s=255.0) == ""

    # QQ includes a valid match among unrelated items -> picks the matching mid
    qq_mixed = {
        "req": {
            "data": {
                "body": {
                    "song": {
                        "list": [
                            {
                                "mid": "001WrongCover",
                                "name": "红豆 (伴奏)",
                                "singer": [{"name": "王菲"}],
                                "interval": 255,
                            },
                            {
                                "mid": "003ValidFayeMid",
                                "name": "红豆",
                                "singer": [{"name": "王菲"}],
                                "interval": 256,
                            },
                        ]
                    }
                }
            }
        }
    }
    monkeypatch.setattr(lrc_mod, "_fetch_json_pinned", lambda *_a, **_kw: qq_mixed)
    assert lrc_mod._lookup_qq_songmid("红豆", "王菲", deadline, duration_s=255.0) == "003ValidFayeMid"

    # NetEase returns only wrong artist -> MUST return ""
    wy_unrelated = {
        "result": {
            "songs": [
                {"id": 999001, "name": "大鱼", "ar": [{"name": "翻唱路人"}], "dt": 313000},
                {"id": 999002, "name": "大鱼海棠配乐大合集", "ar": [{"name": "吉田洁"}], "dt": 420000},
            ]
        }
    }
    monkeypatch.setattr(lrc_mod, "_fetch_json_pinned", lambda *_a, **_kw: wy_unrelated)
    assert lrc_mod._lookup_netease_song_id("大鱼", "周深", deadline, duration_s=313.0) == ""

    # NetEase includes exact match with movie-OST parenthetical -> picks the exact ID
    wy_mixed = {
        "result": {
            "songs": [
                {"id": 999001, "name": "大鱼 (伴奏)", "ar": [{"name": "周深"}], "dt": 313000},
                {
                    "id": 413812448,
                    "name": "大鱼 (动画电影《大鱼海棠》印象曲)",
                    "ar": [{"name": "周深"}],
                    "dt": 313400,
                },
            ]
        }
    }
    monkeypatch.setattr(lrc_mod, "_fetch_json_pinned", lambda *_a, **_kw: wy_mixed)
    assert lrc_mod._lookup_netease_song_id("大鱼", "周深", deadline, duration_s=313.0) == "413812448"


def test_foreign_provider_numeric_rid_never_hits_netease_or_qq_directly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Numeric IDs from Deezer/iTunes/Jamendo/CNHiFi must NEVER be queried as NetEase song IDs."""
    called_urls: list[str] = []

    def _fake_json(url: str, **_kw):
        called_urls.append(url)
        if "lrclib.net/api/search" in url:
            return [
                {
                    "trackName": "Ditto",
                    "artistName": "NewJeans",
                    "duration": 185.0,
                    "syncedLyrics": "[00:08.50] Hoo-ooh, ooh-ooh\n[00:12.20] Stay in the middle",
                }
            ]
        return None

    monkeypatch.setattr(lrc_mod, "_fetch_json_safe", _fake_json)
    monkeypatch.setattr(lrc_mod, "_lookup_netease_song_id", lambda *_a, **_kw: "")
    monkeypatch.setattr(lrc_mod, "_lookup_qq_songmid", lambda *_a, **_kw: "")

    lines = fetch_lyrics_for_track(
        "Ditto",
        "NewJeans",
        source="deezer_music",
        rid="2081805412",
        duration_s=185,
        timeout=2.5,
    )
    assert len(lines) == 2
    assert lines[0].text == "Hoo-ooh, ooh-ooh"
    assert not any("music.163.com/api/song/lyric?id=2081805412" in u for u in called_urls)
    assert not any("c.y.qq.com" in u for u in called_urls)


# ============================================================================
# 3. Overseas-Friendly Fast Bilingual LRC Fetch (Ditto / 大鱼 / 红豆)
# ============================================================================


def test_overseas_lrclib_search_get_and_bilingual_netease_qq_merge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ditto - NewJeans, 大鱼 - 周深, and 红豆 - 王菲 resolve cleanly via LRCLIB /api/search, /api/get, NetEase & QQ."""
    seen_urls: list[str] = []

    qq_orig_b64 = base64.b64encode(
        "[00:14.20] 还没好好的感受\n[00:19.80] 雪花绽放的气候".encode("utf-8")
    ).decode("ascii")
    qq_trans_b64 = base64.b64encode(
        "[00:14.32] Haven't truly felt yet\n[00:19.90] The season when snowflakes bloom".encode("utf-8")
    ).decode("ascii")

    def _fake_json_safe(url: str, **_kw):
        seen_urls.append(url)
        parsed = urlsplit(url)
        qs = parse_qs(parsed.query)

        # 1) Ditto - NewJeans: LRCLIB /api/search returns Korean/English synced; NetEase supplies bilingual tlyric
        if parsed.hostname == "lrclib.net" and parsed.path == "/api/search":
            q = (qs.get("q") or qs.get("track_name") or [""])[0]
            if "Ditto" in q:
                return [
                    {
                        "trackName": "Ditto",
                        "artistName": "NewJeans",
                        "duration": 185.5,
                        "syncedLyrics": (
                            "[00:08.50] Stay in the middle\n"
                            "[00:12.10] Like you a little"
                        ),
                    }
                ]
            # 大鱼 misses /api/search to exercise /api/get exact lookup!
            return []

        if parsed.hostname == "lrclib.net" and parsed.path == "/api/get":
            if qs.get("track_name") == ["大鱼"] and qs.get("artist_name") == ["周深"]:
                return {
                    "trackName": "大鱼",
                    "artistName": "周深",
                    "duration": 313.0,
                    "instrumental": False,
                    "syncedLyrics": (
                        "[00:25.10] 海浪无声将夜幕深深淹没\n"
                        "[00:31.80] 漫过天空尽头的角落"
                    ),
                }
            return None

        if parsed.hostname == "music.163.com" and "id=2005565441" in url:
            return {
                "lrc": {"lyric": "[00:08.50] Stay in the middle\n[00:12.10] Like you a little"},
                "tlyric": {"lyric": "[00:08.62] 停留在中间地带\n[00:12.25] 有点喜欢你"},
            }

        if parsed.hostname == "c.y.qq.com" and "003FayeRedBean" in url:
            return {"lyric": qq_orig_b64, "trans": qq_trans_b64}

        return None

    def _fake_pinned(url: str, *, payload=None, **_kw):
        if "music.163.com/api/cloudsearch/pc" in url:
            qs = parse_qs(urlsplit(url).query)
            s = (qs.get("s") or [""])[0]
            if "Ditto" in s:
                return {
                    "result": {
                        "songs": [
                            {"id": 2005565441, "name": "Ditto", "ar": [{"name": "NewJeans"}], "dt": 185500}
                        ]
                    }
                }
            return {"result": {"songs": []}}
        if "u.y.qq.com" in url and isinstance(payload, dict):
            q = payload.get("req", {}).get("param", {}).get("query", "")
            if "红豆" in q:
                return {
                    "req": {
                        "data": {
                            "body": {
                                "song": {
                                    "list": [
                                        {
                                            "mid": "003FayeRedBean",
                                            "name": "红豆",
                                            "singer": [{"name": "王菲"}],
                                            "interval": 255,
                                        }
                                    ]
                                }
                            }
                        }
                    }
                }
        return None

    monkeypatch.setattr(lrc_mod, "_fetch_json_safe", _fake_json_safe)
    monkeypatch.setattr(lrc_mod, "_fetch_json_pinned", _fake_pinned)

    # Track 1: Ditto - NewJeans -> upgraded to synced bilingual (original + Chinese tlyric)
    ditto_lines = fetch_lyrics_for_track("Ditto", "NewJeans", duration_s=185, timeout=2.5)
    assert len(ditto_lines) == 2
    assert ditto_lines[0] == LrcLine(8500, "Stay in the middle\n停留在中间地带")
    assert ditto_lines[1] == LrcLine(12100, "Like you a little\n有点喜欢你")

    # Track 2: 大鱼 - 周深 -> resolved via LRCLIB /api/get exact lookup
    dayu_lines = fetch_lyrics_for_track("大鱼", "周深", duration_s=313, timeout=2.5)
    assert len(dayu_lines) == 2
    assert dayu_lines[0] == LrcLine(25100, "海浪无声将夜幕深深淹没")
    assert any("lrclib.net/api/get?" in u for u in seen_urls)

    # Track 3: 红豆 - 王菲 -> LRCLIB misses, QQ search + base64 lyric/trans bilingual merge succeeds
    hongdou_lines = fetch_lyrics_for_track("红豆", "王菲", duration_s=255, timeout=2.5)
    assert len(hongdou_lines) == 2
    assert hongdou_lines[0] == LrcLine(14200, "还没好好的感受\nHaven't truly felt yet")
    assert hongdou_lines[1] == LrcLine(19800, "雪花绽放的气候\nThe season when snowflakes bloom")


def test_bilingual_lrc_merge_drifted_timestamps_and_placeholder_cleanup() -> None:
    """merge_bilingual_lrc aligns drifted NetEase/QQ timestamps and drops '//' placeholder lines."""
    orig = "[00:08.500] Stay in the middle\n[00:12.100] Like you a little\n[00:16.000] Don't want no riddle"
    trans = "[00:08.700] 停留在中间地带\n[00:12.100] //\n[00:16.250] 不想再猜哑谜"
    merged = merge_bilingual_lrc(orig, trans, tolerance_ms=350)
    assert merged == [
        {"time_ms": 8500, "text": "Stay in the middle", "translation": "停留在中间地带"},
        {"time_ms": 12100, "text": "Like you a little", "translation": ""},
        {"time_ms": 16000, "text": "Don't want no riddle", "translation": "不想再猜哑谜"},
    ]


# ============================================================================
# 4. Tight 2.5s Timeout Handling & Per-Host Circuit Breakers
# ============================================================================


def test_default_timeout_is_2_5s_and_fast_lrclib_does_not_block_on_hung_platform(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default timeout is 2.5s; fast overseas LRCLIB returns within grace window even if NetEase hangs."""
    sig = inspect.signature(fetch_lyrics_for_track)
    assert sig.parameters["timeout"].default == pytest.approx(2.5)

    def _hung_primary(*_a, **_kw):
        time.sleep(3.5)
        return []

    def _fast_lrclib(*_a, **_kw):
        time.sleep(0.05)
        return [LrcLine(8500, "Stay in the middle"), LrcLine(12100, "Like you a little")], True

    monkeypatch.setattr(lrc_mod, "_fetch_primary_platform_lrc", _hung_primary)
    monkeypatch.setattr(lrc_mod, "_fetch_lrclib_with_kind", _fast_lrclib)
    monkeypatch.setattr(lrc_mod, "_lookup_netease_song_id", lambda *_a, **_kw: "")
    monkeypatch.setattr(lrc_mod, "_lookup_qq_songmid", lambda *_a, **_kw: "")

    t0 = time.perf_counter()
    lines = fetch_lyrics_for_track("Ditto", "NewJeans", source="wy", rid="2005565441", timeout=2.5)
    elapsed = time.perf_counter() - t0

    assert len(lines) == 2
    assert lines[0].text == "Stay in the middle"
    assert elapsed < 0.9, f"Expected fast overseas LRCLIB return (<0.9s), took {elapsed:.3f}s"


def test_circuit_breaker_trips_on_403_and_timeouts_but_never_on_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 403 trips immediately; 2 consecutive timeouts trip; HTTP 404 on LRCLIB never trips breaker."""
    calls: dict[str, int] = {"wy": 0, "lrclib_404": 0, "lrclib_to": 0}

    def _fake_fetch_metadata(url: str, **_kw):
        host = urlsplit(url).hostname or ""
        if host == "music.163.com":
            calls["wy"] += 1
            return MetadataResponse(url, b"Forbidden", "text/plain", status=403)
        if host == "lrclib.net" and "/api/get" in url:
            calls["lrclib_404"] += 1
            return MetadataResponse(url, b'{"message":"Not Found"}', "application/json", status=404)
        if host == "lrclib.net" and "/api/search" in url:
            calls["lrclib_to"] += 1
            raise MediaTransportError("Request timed out")
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(lrc_mod, "fetch_metadata", _fake_fetch_metadata)
    deadline = time.monotonic() + 2.5

    # 1) NetEase 403 trips breaker immediately -> second call skips in < 5ms with 0 extra hits
    assert lrc_mod._fetch_netease_lrc("2005565441", deadline) == []
    assert calls["wy"] == 1
    assert is_qing_node_tripped("music.163.com") is True

    t0 = time.perf_counter()
    assert lrc_mod._fetch_netease_lrc("413812448", deadline) == []
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert calls["wy"] == 1
    assert elapsed_ms < 5.0

    # 2) LRCLIB /api/get 404 MUST NOT trip breaker
    assert lrc_mod._fetch_lrclib_get("Unknown Song", "Unknown Artist", deadline) == ([], False, False)
    assert calls["lrclib_404"] == 1
    assert is_qing_node_tripped("lrclib.net") is False

    # 3) 2 consecutive timeouts on lrclib.net trip breaker -> 3rd call skips in < 5ms
    lrc_mod._fetch_lrc_plain_safe("https://lrclib.net/api/search?q=a", referer="https://lrclib.net/", deadline=deadline)
    assert is_qing_node_tripped("lrclib.net") is False
    lrc_mod._fetch_lrc_plain_safe("https://lrclib.net/api/search?q=b", referer="https://lrclib.net/", deadline=deadline)
    assert is_qing_node_tripped("lrclib.net") is True
    assert calls["lrclib_to"] == 2

    t1 = time.perf_counter()
    assert lrc_mod._fetch_lrclib_with_kind("Ditto", "NewJeans", deadline) == ([], False)
    assert (time.perf_counter() - t1) * 1000.0 < 5.0
    assert calls["lrclib_to"] == 2


def test_fast_wall_clock_timeout_bound_when_all_sources_stall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When all lyric providers stall past budget, fetch_lyrics_for_track exits cleanly within timeout."""

    def _stall_primary(*_a, **_kw):
        time.sleep(2.0)
        return []

    def _stall_lrclib(*_a, **_kw):
        time.sleep(2.0)
        return [], False

    monkeypatch.setattr(lrc_mod, "_fetch_primary_platform_lrc", _stall_primary)
    monkeypatch.setattr(lrc_mod, "_fetch_lrclib_with_kind", _stall_lrclib)
    monkeypatch.setattr(lrc_mod, "_lookup_netease_song_id", lambda *_a, **_kw: "")
    monkeypatch.setattr(lrc_mod, "_lookup_qq_songmid", lambda *_a, **_kw: "")

    t0 = time.perf_counter()
    lines = fetch_lyrics_for_track("红豆", "王菲", source="wy", rid="299001", timeout=0.35)
    elapsed = time.perf_counter() - t0
    assert lines == []
    assert elapsed < 0.75, f"Expected timeout-bounded return (<0.75s for 0.35s budget), took {elapsed:.3f}s"


# ============================================================================
# 5. Zero-Position Clamp (active_lrc_index)
# ============================================================================


def test_active_lrc_index_zero_position_clamp_consistent_with_library_store() -> None:
    """active_lrc_index clamps pos_ms <= 0 consistently and matches music_library_store.active_lrc_index."""
    # Empty lines always return -1
    for pos in (-500, 0, 1000):
        assert active_lrc_index([], pos) == -1
        assert store_active_lrc_index([], pos) == -1

    # First lyric starts AFTER 0ms (e.g. 5000ms instrumental intro) -> consistent -1 for all pos_ms <= 0
    delayed_lines = [
        LrcLine(time_ms=5000, text="First line after intro"),
        LrcLine(time_ms=12000, text="Second line"),
        LrcLine(time_ms=25000, text="Third line"),
    ]
    for pos, expected in (
        (-5000, -1),
        (-1, -1),
        (0, -1),
        (4999, -1),
        (5000, 0),
        (11999, 0),
        (12000, 1),
        (24999, 1),
        (25000, 2),
        (999999, 2),
    ):
        assert active_lrc_index(delayed_lines, pos) == expected
        assert store_active_lrc_index(delayed_lines, pos) == expected

    # First lyric starts AT 0ms -> negative pos_ms clamps to 0 and selects index 0
    zero_start_lines = [
        LrcLine(time_ms=0, text="Opening line at zero"),
        LrcLine(time_ms=6000, text="Next line"),
    ]
    for pos, expected in ((-1000, 0), (-1, 0), (0, 0), (5999, 0), (6000, 1)):
        assert active_lrc_index(zero_start_lines, pos) == expected
        assert store_active_lrc_index(zero_start_lines, pos) == expected

    # Non-finite / None values clamp safely to 0 without raising
    assert active_lrc_index(delayed_lines, float("nan")) == -1
    assert active_lrc_index(delayed_lines, float("-inf")) == -1
    assert active_lrc_index(zero_start_lines, float("nan")) == 0

    # Dict rows from merge_bilingual_lrc(str, str) are also supported consistently
    dict_rows = merge_bilingual_lrc("[00:05.00] Hello\n[00:12.00] World", "[00:05.00] 你好\n[00:12.00] 世界")
    assert active_lrc_index(dict_rows, -100) == -1
    assert active_lrc_index(dict_rows, 0) == -1
    assert active_lrc_index(dict_rows, 5000) == 0
    assert active_lrc_index(dict_rows, 12500) == 1
