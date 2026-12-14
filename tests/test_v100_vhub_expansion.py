"""COZONE v1.0.0 Vhub Expansion offline gate suite (34 compliant active sources: 32 Lite + 2 WebEngine).

Strictly 100% offline: zero public network requests, full env/app_dir isolation under ``tmp_path``,
verifying all 6 newly added verified sources (``maccms_naixx``, ``maccms_souav``, ``youporn``, ``vjav``,
``txxx``, ``empflix``), HTTPS MacCMS mirror failover with trailing-slash preservation, compliance/SSRF
boundaries, and clean Lite-mode zero-QtWebEngine import.
"""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys

import pytest

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "vhub"

EXPECTED_34_KEYS: tuple[str, ...] = (
    "maccms_shayu",
    "maccms_fanhao",
    "maccms_hsck",
    "maccms_155zy",
    "maccms_91md",
    "maccms_kxgav",
    "maccms_jkun",
    "maccms_xingba",
    "maccms_lebo",
    "maccms_yutu",
    "maccms_lajiao",
    "maccms_didi",
    "maccms_aosika",
    "maccms_senlin",
    "maccms_naixx",
    "maccms_souav",
    "missav",
    "njavtv",
    "mw",
    "p91",
    "eporner",
    "xvideos",
    "xhamster",
    "porntrex",
    "javbangers",
    "hqporner",
    "redtube",
    "tnaflix",
    "youporn",
    "vjav",
    "txxx",
    "empflix",
    "jable",
    "avple",
)
EXPECTED_WEBENGINE_KEYS: frozenset[str] = frozenset({"jable", "avple"})


@pytest.fixture(autouse=True)
def _isolated_vhub_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from cozone.core import settings, vhub_models, vhub_registry

    app_root = tmp_path / "app"
    for name in ("APPDATA", "LOCALAPPDATA", "USERPROFILE", "HOME", "TEMP", "TMP"):
        sub = tmp_path / name.lower()
        sub.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv(name, str(sub))
    app_root.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(settings, "app_dir", lambda: app_root)
    monkeypatch.setattr(vhub_registry, "app_dir", lambda: app_root)
    with vhub_models._SETTINGS_CACHE_LOCK:
        vhub_models._SETTINGS_CACHE_KEY = None
        vhub_models._SETTINGS_CACHE_OBJ = None

    vhub_registry.reload_registry()
    vhub_registry.health_tracker().reset()
    try:
        yield app_root
    finally:
        vhub_registry.health_tracker().reset()
        vhub_registry.reload_registry()


def test_v100_34_builtin_sources_lite_32_and_zero_webengine_import() -> None:
    from cozone.core import vhub_registry as vr
    from cozone.core.vhub_models import FORBIDDEN_HOST_SUFFIXES, FORBIDDEN_SITE_TOKENS, validate_vhub_url

    full_sources = vr.active_sources(lite_mode=False)
    lite_sources = vr.active_sources(lite_mode=True)
    full_keys = tuple(s.key for s in full_sources)
    lite_keys = tuple(s.key for s in lite_sources)
    expected_lite_prefix = tuple(k for k in EXPECTED_34_KEYS if k not in EXPECTED_WEBENGINE_KEYS)

    assert len(full_sources) == 60
    assert full_keys[: len(EXPECTED_34_KEYS)] == EXPECTED_34_KEYS
    assert set(EXPECTED_34_KEYS).issubset(full_keys)
    assert len(lite_sources) == 58
    assert lite_keys[: len(expected_lite_prefix)] == expected_lite_prefix
    assert set(lite_keys) == set(full_keys) - EXPECTED_WEBENGINE_KEYS

    # Every built-in source has a crisp non-empty reason, valid public URL, and zero forbidden domains/tokens.
    for entry in full_sources:
        assert entry.enabled is True
        assert entry.reason and len(entry.reason) >= 6
        adapter = vr.get_adapter(entry.key)
        assert adapter is not None
        for mirror in adapter.mirrors:
            safe = validate_vhub_url(mirror)
            low = safe.lower()
            assert not any(suf in low for suf in FORBIDDEN_HOST_SUFFIXES)
            assert not any(tok in low for tok in FORBIDDEN_SITE_TOKENS)

    # Verify clean Lite subprocess loads all 58 Lite adapters with zero QtWebEngine imports.
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; from cozone.core import vhub_registry as r; "
                "ents = r.active_sources(lite_mode=True); "
                "assert len(ents) == 58, len(ents); "
                "[r.get_adapter(e.key) for e in ents]; "
                "assert 'PySide6.QtWebEngineCore' not in sys.modules; "
                "assert 'PySide6.QtWebEngineWidgets' not in sys.modules"
            ),
        ],
        capture_output=True,
        text=True,
        cwd=str(Path(__file__).resolve().parent.parent),
        timeout=20,
        check=False,
    )
    assert probe.returncode == 0, f"Lite subprocess check failed: {probe.stderr}"


def test_v100_new_maccms_naixx_souav_and_https_mirror_failover() -> None:
    from cozone.core import vhub_registry as vr

    # Verify upgraded HTTPS primary + fallback mirrors on fanhao, hsck, xingba
    fanhao = vr.get_adapter("maccms_fanhao")
    hsck = vr.get_adapter("maccms_hsck")
    xingba = vr.get_adapter("maccms_xingba")
    assert fanhao is not None and fanhao.mirrors[0].startswith("https://fhapi9.com/")
    assert len(fanhao.mirrors) >= 2
    assert hsck is not None and hsck.mirrors[0].startswith("https://hsckzy888.com/")
    assert len(hsck.mirrors) >= 2
    assert xingba is not None and xingba.mirrors[0].startswith("https://xingba222.com/")
    assert len(xingba.mirrors) >= 2

    # Parse sanitized fixtures for maccms_naixx & maccms_souav and verify zero-network direct stream resolution
    for key, fixture_name, expected_code in (
        ("maccms_naixx", "maccms_naixx_detail.json", "STARS-901"),
        ("maccms_souav", "maccms_souav_detail.json", "ABF-121"),
    ):
        adapter = vr.get_adapter(key)
        assert adapter is not None
        fx_path = FIXTURES_DIR / fixture_name
        assert fx_path.is_file() and fx_path.stat().st_size <= 512 * 1024
        page = adapter.parse_catalog_html(fx_path.read_text(encoding="utf-8"), page=1)
        assert page.site_key == key
        assert len(page.items) == 12
        assert page.has_next is True
        assert page.items[0].code == expected_code
        assert page.items[0].direct_play_url.endswith(".m3u8")

        class _NoNetSession:
            def get(self, *_a, **_kw):
                raise AssertionError("direct_play_url must not hit network")

        stream = adapter.resolve_stream_static(page.items[0], session=_NoNetSession())
        assert stream is not None
        assert stream.is_hls is True
        assert stream.url == page.items[0].direct_play_url

    # Multi-mirror MacCMS failover preserves trailing slashes and promotes faster/healthy mirror via SiteHealthTracker
    tracker = vr.health_tracker()
    tracker.record_failure("maccms_hsck", "https://hsckzy888.com/api.php/provide/vod", "timeout-1")
    tracker.record_failure("maccms_hsck", "https://hsckzy888.com/api.php/provide/vod", "timeout-2")
    tracker.record_success("maccms_hsck", "https://hsckzy.vip/api.php/provide/vod", 120)

    ordered = hsck._ordered_maccms_mirrors()
    assert ordered[0] == "https://hsckzy.vip/api.php/provide/vod/"
    assert ordered[-1] == "https://hsckzy888.com/api.php/provide/vod/"


def test_v100_four_new_dedicated_adapters_offline_roundtrip() -> None:
    from cozone.core import vhub_registry as vr

    # 1. YouPorn
    yp = vr.get_adapter("youporn")
    assert yp is not None
    yp_cat = yp.parse_catalog_html((FIXTURES_DIR / "youporn_list.html").read_text(encoding="utf-8"), page=1)
    assert len(yp_cat.items) == 20
    yp_res = yp.parse_media_json((FIXTURES_DIR / "youporn_hls.json").read_text(encoding="utf-8"), yp_cat.items[0])
    assert yp_res is not None and yp_res.is_hls is True and yp_res.candidates[0].quality == "1080P"

    # 2. VJAV
    vj = vr.get_adapter("vjav")
    assert vj is not None
    vj_cat = vj.parse_catalog_html((FIXTURES_DIR / "vjav_list.json").read_text(encoding="utf-8"), page=1)
    assert len(vj_cat.items) == 16
    vj_res = vj.parse_stream_html((FIXTURES_DIR / "vjav_videofile.json").read_text(encoding="utf-8"), vj_cat.items[0])
    assert vj_res is not None and vj_res.candidates[0].quality == "1080P"

    # 3. TXXX
    tx = vr.get_adapter("txxx")
    assert tx is not None
    tx_cat = tx.parse_catalog_html((FIXTURES_DIR / "txxx_list.json").read_text(encoding="utf-8"), page=1)
    assert len(tx_cat.items) == 16
    tx_res = tx.parse_stream_html((FIXTURES_DIR / "txxx_videofile.json").read_text(encoding="utf-8"), tx_cat.items[0])
    assert tx_res is not None and tx_res.candidates[0].quality == "4K"

    # 4. EmpFlix
    ef = vr.get_adapter("empflix")
    assert ef is not None
    ef_cat = ef.parse_catalog_html((FIXTURES_DIR / "empflix_list.html").read_text(encoding="utf-8"), page=1)
    assert len(ef_cat.items) == 20
    ef_res = ef.parse_stream_html((FIXTURES_DIR / "empflix_detail.html").read_text(encoding="utf-8"), ef_cat.items[0])
    assert ef_res is not None and ef_res.candidates[0].quality == "1080P"
