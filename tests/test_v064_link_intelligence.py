"""v0.64 P0–P10 Link Intelligence, Share Extraction & Platform Expansion tests."""
from __future__ import annotations

import base64

import pytest

from cozone.core import input_analysis as ia
from cozone.core import share_extract as se
from cozone.engines import netdisk as nd


def test_p0_deobfuscation_anti_censorship_variants():
    text = (
        "1. 谐音点：pan点baidu点com/s/1AbCdEfG 提取码：abcd\n"
        "2. 中文句号：pan。quark。cn/s/987654xyz 提取码 4w2k\n"
        "3. 全角字符：ｈｔｔｐｓ：／／ｐａｎ．ｂａｉｄｕ．ｃｏｍ／ｓ／１ＸＹＺ１２３？ｐｗｄ＝ｋ９ｍ２\n"
        "4. 零宽断行：https://pan.ba\u200bidu.com/s/1ZwSplit99\n"
        "5. 换行断链：https://pan.xunlei.com/s/\n"
        "VP6gxQsUpsOocBDNfQsK0Mn2A1?pwd=85kr\n"
    )
    recs = se.extract_share_records(text)
    urls = [r.url for r in recs]
    assert any("pan.baidu.com/s/1AbCdEfG" in u for u in urls)
    assert any("pan.quark.cn/s/987654xyz" in u for u in urls)
    assert any("pan.baidu.com/s/1XYZ123" in u for u in urls)
    assert any("pan.baidu.com/s/1ZwSplit99" in u for u in urls)
    assert any("pan.xunlei.com/s/VP6gxQsUpsOocBDNfQsK0Mn2A1?pwd=85kr" in u for u in urls)
    assert recs[0].access_code == "abcd"
    assert recs[1].access_code == "4w2k"
    assert recs[2].access_code == "k9m2"
    assert recs[4].access_code == "85kr"
    assert all(r.restored_from == "obfuscated" for r in recs)


def test_p0_base64_and_bare_infohash_without_corrupting_url_hex():
    b64_url = base64.b64encode(b"https://pan.quark.cn/s/b64demo123?pwd=q1w2").decode("ascii")
    h40 = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
    b32 = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
    fake_all_digits = "1234567890123456789012345678901234567890"
    url_with_hex = "https://github.com/example/repo/commit/" + "deadbeef" * 5

    text = (
        f"神秘代码：{b64_url}\n"
        f"纯特征码 {h40}\n"
        f"种子特征码：{b32}\n"
        f"普通40位数字订单：{fake_all_digits}\n"
        f"正常提交链接：{url_with_hex}\n"
    )
    recs = se.extract_share_records(text)
    urls = [r.url for r in recs]
    assert "https://pan.quark.cn/s/b64demo123?pwd=q1w2" in urls
    assert f"magnet:?xt=urn:btih:{h40}" in urls
    assert f"magnet:?xt=urn:btih:{b32.lower()}" in urls
    assert f"magnet:?xt=urn:btih:{fake_all_digits}" not in urls
    assert url_with_hex in urls
    # Commit hex inside URL must NOT create a bogus extra magnet entry
    assert sum(1 for u in urls if u.startswith("magnet:?xt=urn:btih:")) == 2


def test_p0_multiline_three_stacked_links_never_bleed_codes_or_unpack_pwd():
    text = (
        "【资源一】高清视频\n"
        "https://pan.baidu.com/s/1FirstShareCode\n"
        "提取码: ab12\n"
        "解压密码：unp@ck1\n"
        "\n"
        "【资源二】无提取码直链或已带码\n"
        "https://pan.quark.cn/s/SecondShare#xy99\n"
        "解压口令: zipSecond!\n"
        "\n"
        "【资源三】阿里云盘无密码\n"
        "https://www.alipan.com/s/ThirdAliShare\n"
    )
    recs = se.extract_share_records(text)
    assert len(recs) == 3
    r1, r2, r3 = recs
    assert r1.platform == "baidu"
    assert r1.access_code == "ab12"
    assert r1.unpack_password == "unp@ck1"

    assert r2.platform == "quark"
    assert r2.access_code == "xy99"
    assert r2.unpack_password == "zipSecond!"

    assert r3.platform == "aliyun"
    assert r3.access_code == ""
    assert r3.unpack_password == ""


def test_p0_password_patterns_and_ed2k_extraction():
    assert nd.pwd_from_query("https://pan.baidu.com/s/1abc#pwd=wxyz") == "wxyz"
    assert nd.pwd_from_query("https://pan.quark.cn/s/abc#8k9m") == "8k9m"
    assert nd.text_pwd("提取码：9a8b") == "9a8b"
    assert nd.text_pwd("解压密码：mySecret") == ""
    assert nd.text_unpack_pwd("解压密码：mySecret99") == "mySecret99"
    assert nd.text_pwd("https://pan.quark.cn/s/abc#/list/share 提取码：1234") == "1234"

    ed2k = "ed2k://|file|Ubuntu.iso|123456|ABCDEF0123456789ABCDEF0123456789|/"
    assert se.extract_ed2k_links(f"电驴：{ed2k}") == (ed2k,)

    cands = ia.candidates_from_text(
        "https://pan.baidu.com/s/1Abc\n提取码 4321\n解压密码 pass#7z",
        revision=1,
    )
    assert len(cands) == 1
    assert cands[0].unpack_password == "pass#7z"


def test_p0_engine_host_admit_text_preserves_scoped_codes_unpack_and_ed2k(request, tmp_path, monkeypatch):
    from tests.qt_helpers import qapp
    from cozone.core import settings as S
    from cozone.core.settings import Settings
    from cozone.gui.studio.engine_host import StudioHost

    app = qapp(request)
    assert app is not None
    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    cfg = tmp_path / "settings.json"
    s = Settings(str(cfg))
    s.check_updates = False
    s.restore_tasks = False
    s.out_dir = str(tmp_path / "out")
    host = StudioHost(s)
    try:
        ed2k = "ed2k://|file|Demo.mkv|999|0123456789ABCDEF0123456789ABCDEF|/"
        msg = (
            "pan点baidu点com/s/1DemoOne\n提取码: qwer\n解压密码：unzipOne\n\n"
            "https://pan.quark.cn/s/DemoTwo#zxcv\n"
            f"{ed2k}"
        )
        added, dup, errs = host.admit_text(msg)
        assert added == 2
        assert dup == 0
        assert any("eD2k" in e for e in errs)
        tasks = list(host.sched.tasks.values())
        assert len(tasks) == 2
        baidu_task = next(t for t in tasks if t.spec.platform == "baidu")
        quark_task = next(t for t in tasks if t.spec.platform == "quark")
        assert "pwd=qwer" in baidu_task.spec.url
        assert baidu_task.spec.options.media.get("unpack_password") == "unzipOne"
        assert "pwd=zxcv" in quark_task.spec.url
        assert "unpack_password" not in quark_task.spec.options.media
    finally:
        host.shutdown()


# ---------------------------------------------------------------------------
# P1: Generic/Chained Short-Link Expansion + Pure-Python Offline QR Decoder
# ---------------------------------------------------------------------------

def _make_qr_matrix(text: str, *, ecc: int = 0) -> list[list[int]]:
    """Minimal self-contained ISO 18004 QR encoder (Versions 1..5, Byte mode) for real QImage tests."""
    from cozone.core import qr_decode as qd

    raw = text.encode("utf-8")
    ver = 0
    for v in range(1, 6):
        _ec_cw, specs = qd._RS_BLOCKS[v][ecc]
        data_cap = sum(cnt * d for cnt, d in specs)
        cc_bits = 8 if v < 10 else 16
        if len(raw) * 8 + 4 + cc_bits <= data_cap * 8:
            ver = v
            break
    assert ver > 0, f"payload too long for test helper: {len(raw)} bytes"

    n = 21 + 4 * (ver - 1)
    ec_cw, specs = qd._RS_BLOCKS[ver][ecc]
    data_cap = sum(cnt * d for cnt, d in specs)

    bits: list[int] = []
    def push_bits(val: int, count: int) -> None:
        for i in range(count - 1, -1, -1):
            bits.append((val >> i) & 1)

    push_bits(4, 4)  # Byte mode
    push_bits(len(raw), 8)
    for b in raw:
        push_bits(b, 8)
    push_bits(0, min(4, data_cap * 8 - len(bits)))
    while len(bits) % 8 != 0:
        bits.append(0)
    pad_toggle = 0
    while len(bits) < data_cap * 8:
        push_bits(0xEC if pad_toggle == 0 else 0x11, 8)
        pad_toggle ^= 1

    data_cws = [sum((bits[i + k] << (7 - k)) for k in range(8)) for i in range(0, len(bits), 8)]

    # Build RS generator polynomial
    gen = [1]
    for i in range(ec_cw):
        nxt = [0] * (len(gen) + 1)
        alpha_i = qd._GF_EXP[i]
        for j, coef in enumerate(gen):
            nxt[j] ^= coef
            nxt[j + 1] ^= qd._gf_mul(coef, alpha_i)
        gen = nxt

    def rs_rem(msg: list[int]) -> list[int]:
        work = list(msg) + [0] * ec_cw
        for i in range(len(msg)):
            factor = work[i]
            if factor != 0:
                for j in range(1, len(gen)):
                    work[i + j] ^= qd._gf_mul(gen[j], factor)
        return work[len(msg):]

    blocks_d: list[list[int]] = []
    blocks_e: list[list[int]] = []
    off = 0
    for cnt, d_len in specs:
        for _ in range(cnt):
            blk = data_cws[off : off + d_len]
            off += d_len
            blocks_d.append(blk)
            blocks_e.append(rs_rem(blk))

    interleaved: list[int] = []
    for col in range(max(len(b) for b in blocks_d)):
        for b in blocks_d:
            if col < len(b):
                interleaved.append(b[col])
    for col in range(ec_cw):
        for b in blocks_e:
            interleaved.append(b[col])

    mat = [[0] * n for _ in range(n)]
    reserved = [[False] * n for _ in range(n)]

    def draw_finder(r0: int, c0: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = r0 + dr, c0 + dc
                if 0 <= r < n and 0 <= c < n:
                    reserved[r][c] = True
                    if dr in (-1, 7) or dc in (-1, 7):
                        mat[r][c] = 0
                    elif dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4):
                        mat[r][c] = 1
                    else:
                        mat[r][c] = 0

    draw_finder(0, 0)
    draw_finder(0, n - 7)
    draw_finder(n - 7, 0)
    for i in range(8, n - 8):
        reserved[6][i] = reserved[i][6] = True
        mat[6][i] = mat[i][6] = 1 - (i % 2)
    mat[n - 8][8] = 1
    reserved[n - 8][8] = True
    for ar in qd._ALIGN_POS[ver]:
        for ac in qd._ALIGN_POS[ver]:
            if (ar == 6 and ac == 6) or (ar == 6 and ac == n - 7) or (ar == n - 7 and ac == 6):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    reserved[ar + dr][ac + dc] = True
                    mat[ar + dr][ac + dc] = 1 if (abs(dr) == 2 or abs(dc) == 2 or (dr == 0 and dc == 0)) else 0
    for c in (0, 1, 2, 3, 4, 5, 7, 8):
        reserved[8][c] = True
    for r in range(9):
        reserved[r][8] = True
    for r in range(n - 7, n):
        reserved[r][8] = True
    for c in range(n - 8, n):
        reserved[8][c] = True

    mask_id = 0
    bit_stream = [((cw >> shift) & 1) for cw in interleaved for shift in range(7, -1, -1)]
    bi = 0
    up = True
    col = n - 1
    while col > 0:
        if col == 6:
            col -= 1
        for r in (range(n - 1, -1, -1) if up else range(n)):
            for c in (col, col - 1):
                if not reserved[r][c]:
                    b = bit_stream[bi] if bi < len(bit_stream) else 0
                    bi += 1
                    if qd._mask_bit(mask_id, r, c):
                        b ^= 1
                    mat[r][c] = b
        col -= 2
        up = not up

    fmt = next(t for t, e, m in qd._FORMAT_INFO_DECODE if e == ecc and m == mask_id)
    fmt_bits = [(fmt >> i) & 1 for i in range(14, -1, -1)]
    for idx, c in enumerate((0, 1, 2, 3, 4, 5, 7, 8)):
        mat[8][c] = fmt_bits[idx]
    for idx, r in enumerate((7, 5, 4, 3, 2, 1, 0)):
        mat[r][8] = fmt_bits[8 + idx]
    for idx, r in enumerate(range(n - 1, n - 8, -1)):
        mat[r][8] = fmt_bits[idx]
    for idx, c in enumerate(range(n - 8, n)):
        mat[8][c] = fmt_bits[7 + idx]
    return mat


def _render_qr_qimage(text: str, *, scale: int = 8, margin: int = 4, invert: bool = False, rotate_deg: int = 0, ecc: int = 0):
    from PySide6.QtGui import QImage, QTransform

    mat = _make_qr_matrix(text, ecc=ecc)
    n = len(mat)
    side = (n + 2 * margin) * scale
    img = QImage(side, side, QImage.Format_RGB32)
    bg = 0xFF14181E if invert else 0xFFFFFFFF
    fg = 0xFFFFFFFF if invert else 0xFF000000
    img.fill(bg)
    for r in range(n):
        for c in range(n):
            if mat[r][c]:
                x0, y0 = (c + margin) * scale, (r + margin) * scale
                for py in range(y0, y0 + scale):
                    for px in range(x0, x0 + scale):
                        img.setPixel(px, py, fg)
    if rotate_deg:
        img = img.transformed(QTransform().rotate(rotate_deg))
    return img


def test_p1_short_link_generic_chained_js_and_ssrf_safety(monkeypatch):
    from cozone.core import router
    from tests.site_server import SiteServer, local_only, rewrite_transport

    # Generic shorteners register as short URLs without mutating legacy classify() platforms
    assert router.is_short_url("https://bit.ly/demo1") is True
    assert router.is_short_url("https://v.kuaishou.com/abc") is True
    assert router.is_short_url("http://127.0.0.1/secret") is True or router._is_unsafe_redirect_target("http://127.0.0.1/secret")

    with SiteServer() as server:
        # Chained: t.cn (302) -> bit.ly (HTML JS redirect) -> pan.baidu.com
        server.add("t.cn", "/chain1", status=302, headers={"Location": "https://bit.ly/step2"})
        server.add(
            "bit.ly",
            "/step2",
            '<script>window.location.replace("https://pan.baidu.com/s/1FinalShare?pwd=9k2m");</script>',
        )
        # Anti-bot captcha interstitial must NOT be scraped or followed
        server.add(
            "bit.ly",
            "/captcha",
            '<div class="cf-turnstile"></div><script>location.href="https://pan.baidu.com/s/1Never";</script>',
        )
        # Unsafe private IP redirect target must be aborted before hitting private host
        server.add("dwz.cn", "/ssrf", status=302, headers={"Location": "http://127.0.0.1/admin"})
        rewrite_transport(monkeypatch, server, ["t.cn", "bit.ly", "dwz.cn"])
        with local_only(server):
            assert router.resolve_short("https://t.cn/chain1") == "https://pan.baidu.com/s/1FinalShare?pwd=9k2m"
            assert router.resolve_short("https://bit.ly/captcha") == "https://bit.ly/captcha"
            assert router.resolve_short("https://dwz.cn/ssrf") == "https://dwz.cn/ssrf"


def test_p1_offline_qr_decode_real_qimage_and_png_variants(request, tmp_path):
    from tests.qt_helpers import qapp
    from cozone.core import qr_decode as qd
    from cozone.core.settings import Settings
    from cozone.gui.studio.engine_host import StudioHost
    from cozone.gui.studio.page_capture import CapturePage

    app = qapp(request)
    assert app is not None

    payload1 = "https://pan.baidu.com/s/1QrDemo77?pwd=abcd"
    payload2 = "pan点quark点cn/s/987xyz 提取码：k3p9"

    # Standard, inverted (dark mode), rotated 90/180, PNG on disk
    img1 = _render_qr_qimage(payload1, scale=6, margin=4, ecc=0)
    assert qd.decode_qr_image(img1) == (payload1,)

    img_inv = _render_qr_qimage(payload1, scale=5, margin=4, invert=True, ecc=1)
    assert qd.decode_qr_image(img_inv) == (payload1,)

    img_rot = _render_qr_qimage(payload1, scale=5, margin=4, rotate_deg=90, ecc=2)
    assert qd.decode_qr_image(img_rot) == (payload1,)

    png_path = tmp_path / "share_card.png"
    img2 = _render_qr_qimage(payload2, scale=6, margin=4, ecc=3)
    assert img2.save(str(png_path), "PNG")
    assert qd.decode_qr_image(png_path) == (payload2,)

    # CapturePage image drop + file drop end-to-end populates link box with offline-decoded link
    s = Settings(str(tmp_path / "settings.json"))
    s.check_updates = False
    s.out_dir = str(tmp_path / "out")
    host = StudioHost(s)
    try:
        cap = CapturePage(host)
        assert cap.handle_dropped_image(img1) == 1
        assert payload1 in cap.link_edit.toPlainText()
        cap.handle_dropped_files([str(png_path)])
        import time as _time
        from PySide6.QtWidgets import QApplication as _QApp
        _deadline = _time.perf_counter() + 5.0
        while _time.perf_counter() < _deadline:
            _QApp.processEvents()
            if not cap._qr_workers and payload2 in cap.link_edit.toPlainText():
                break
            _time.sleep(0.01)
        assert payload2 in cap.link_edit.toPlainText()
        cap.shutdown()
    finally:
        host.shutdown()


# ---------------------------------------------------------------------------
# P2: Generic Webpage Share Scraper + Dead Link Filtering + Multi-Select UI
# ---------------------------------------------------------------------------

def test_p2_webpage_scraper_html_live_probe_and_captcha_guard(request, monkeypatch):
    from tests.qt_helpers import qapp
    from cozone.core import share_probe as sp
    from cozone.core import web_share_scraper as wss
    from cozone.gui.studio.web_scrape_dialog import WebScrapePickerDialog
    from tests.site_server import SiteServer, local_only, rewrite_transport

    qapp(request)

    article_html = (
        "<html><head><title>精选软件与模型分享合集</title></head><body>"
        "<h1>开源权重镜像归档</h1>"
        "<p>百度渠道：<a href='https://pan.baidu.com/s/1AliveShare'>点击打开</a> 提取码：ab12 解压密码：openWeights!</p>"
        "<p>夸克失效备份：https://pan.quark.cn/s/DeadQuark99 提取码：9988</p>"
        "<p>防吞链接：pan点xunlei点com/s/ObfXunlei1?pwd=7744</p>"
        "<p>特征码：fedcba9876543210fedcba9876543210abcdef12</p>"
        "</body></html>"
    )
    captcha_html = "<html><body><div class='g-recaptcha'>Verify human</div></body></html>"

    def fake_probe(u: str) -> sp.ShareProbeResult:
        if "DeadQuark99" in u:
            return sp.ShareProbeResult(key=u, platform="quark", url=u, validity=sp.VALIDITY_EXPIRED, reason="分享已取消")
        return sp.ShareProbeResult(key=u, platform="baidu", url=u, validity=sp.VALIDITY_VALID, title="有效资源包", size_bytes=1200 * 1024 * 1024)

    with SiteServer() as server:
        server.add("forum.example", "/thread-1.html", article_html)
        server.add("forum.example", "/captcha.html", captcha_html)
        rewrite_transport(monkeypatch, server, ["forum.example"])
        with local_only(server):
            res = wss.scrape_webpage_shares("https://forum.example/thread-1.html", probe_fn=fake_probe)
            cap = wss.scrape_webpage_shares("https://forum.example/captcha.html", probe_fn=fake_probe)

    assert "人机验证" in cap.error
    assert res.page_title == "开源权重镜像归档"
    assert res.all_count >= 4
    assert res.dead_filtered_count == 1
    by_plat = {it.platform: it for it in res.items}
    assert by_plat["baidu"].access_code == "ab12"
    assert by_plat["baidu"].unpack_password == "openWeights!"
    assert by_plat["baidu"].alive is True
    assert by_plat["quark"].alive is False
    assert by_plat["quark"].unpack_password == ""
    assert by_plat["xunlei"].access_code == "7744"
    assert by_plat["bt"].url == "magnet:?xt=urn:btih:fedcba9876543210fedcba9876543210abcdef12"

    # Reject loopback SSRF cleanly
    bad = wss.scrape_webpage_shares("http://127.0.0.1:8080/internal", probe_fn=fake_probe)
    assert "内网" in bad.error or "拒绝" in bad.error

    # WebScrapePickerDialog loads result asynchronously, hides dead shares by default, selects alive only
    dlg = WebScrapePickerDialog("https://forum.example/thread-1.html", scrape_fn=lambda *_a, **_k: res)
    from PySide6.QtWidgets import QApplication
    for _ in range(40):
        QApplication.processEvents()
        if dlg.table.rowCount() > 0:
            break
    assert dlg.table.rowCount() == res.all_count - 1
    picks = dlg.selected_shares()
    assert all(p.alive for p in picks)
    assert not any("DeadQuark99" in p.url for p in picks)
    dlg.close()
    dlg.deleteLater()


# ---------------------------------------------------------------------------
# P3: Async Smart Intent Probe + IntentPopover Enrichment + Stale-Gen Guard
# ---------------------------------------------------------------------------

def test_p3_intent_probe_short_expansion_l1_l4_quota_and_popover_async(request, tmp_path):
    from PySide6.QtWidgets import QApplication, QWidget
    from tests.qt_helpers import qapp
    from cozone.core import intent_probe as ip
    from cozone.core import share_probe as sp
    from cozone.core.netdisk_search_models import VALIDITY_EXPIRED, VALIDITY_VALID, LocalNetdiskCapability
    from cozone.core.settings import Settings
    from cozone.gui.studio.engine_host import StudioHost
    from cozone.gui.studio.omnibar import IntentPopover

    qapp(request)

    cap_tight = LocalNetdiskCapability(logged_in_platforms=frozenset({"baidu"}), baidu_free_bytes=500 * 1024 * 1024)

    # 1. Short URL -> Baidu share with quota exceeded warning & unpack password
    res_quota = ip.probe_input_intent(
        "https://bit.ly/bigfile\n解压密码：pack3",
        resolve_short_fn=lambda u, **_k: "https://pan.baidu.com/s/1HugeArchive?pwd=xy78",
        probe_hit_fn=lambda hit, **_k: sp.ShareProbeResult(
            key=hit.key,
            url=hit.url,
            platform=hit.platform,
            validity=VALIDITY_VALID,
            title="大型数据集",
            size_bytes=4 * 1024 * 1024 * 1024,
        ),
        capability=cap_tight,
    )
    assert res_quota is not None
    assert res_quota.resolved_short is True
    assert res_quota.platform == "baidu"
    assert res_quota.access_code == "xy78"
    assert res_quota.unpack_password == "pack3"
    assert res_quota.quota_warning
    assert res_quota.badge_tone == "warn"
    assert "容量" in res_quota.badge_text

    # 2. Dead share detection triggers red alert
    res_dead = ip.probe_input_intent(
        "https://pan.quark.cn/s/DeadShare123",
        probe_hit_fn=lambda hit, **_k: sp.ShareProbeResult(
            key=hit.key,
            url=hit.url,
            platform="quark",
            validity=VALIDITY_EXPIRED,
            title="失效包",
        ),
        capability=cap_tight,
    )
    assert res_dead is not None and res_dead.dead_alert is True and res_dead.badge_tone == "err"

    # 3. IntentPopover async update + generation guard discards stale probe responses
    s = Settings(str(tmp_path / "settings.json"))
    s.check_updates = False
    s.out_dir = str(tmp_path / "out")
    host = StudioHost(s)
    anchor_host = QWidget()
    anchor_host.resize(900, 600)
    anchor = QWidget(anchor_host)
    pop = IntentPopover(anchor_host, anchor)
    try:
        pop._probe_fn = lambda raw, **_k: res_dead if "DeadShare123" in raw else res_quota
        info_dead = host.analyse_text("https://pan.quark.cn/s/DeadShare123")
        pop.show_analysis("https://pan.quark.cn/s/DeadShare123", info_dead, host)
        for _ in range(50):
            QApplication.processEvents()
            if pop._probe_worker is None and "失效" in pop.kind_badge.text():
                break
            import time as _t
            _t.sleep(0.01)
        assert "失效" in pop.kind_badge.text()
        assert "失效" in pop.probe_lbl.text()
    finally:
        pop.dismiss()
        pop.deleteLater()
        anchor_host.deleteLater()
        host.shutdown()


# ---------------------------------------------------------------------------
# P4: Subfolder Deep-Link Resolution & Xunlei Folder Preview
# ---------------------------------------------------------------------------

def test_p4_subfolder_deep_links_and_xunlei_preview_unlocked(request):
    from tests.qt_helpers import qapp
    from cozone.core import netdisk_preview as npv
    from cozone.engines import baidu, pan123, quark
    from cozone.engines.netdisk import NetdiskFile, NetdiskSession
    from cozone.engines.xunlei import XunleiResolver
    from cozone.core.netdisk_search_models import NetdiskHit
    from cozone.gui.studio.netdisk_search_widget import NetdiskSearchWidget

    qapp(request)

    assert quark.folder_id_of("https://pan.quark.cn/s/s1#/list/share/3c8b99ab-Models") == "3c8b99ab"
    assert pan123.folder_id_of("https://www.123pan.com/s/k-1?parentFileId=98765") == "98765"
    assert baidu.share_id_of("https://pan.baidu.com/share/init?surl=AbCd123") == "AbCd123"
    assert baidu.folder_path_of("https://pan.baidu.com/s/1AbCd#list/path=%2FSub%20Dir") == "/Sub Dir"
    assert XunleiResolver.folder_id_of("https://pan.xunlei.com/s/x1?fid=fld77") == "fld77"

    # list_share_files must honor share.root_id instead of hardcoding ""
    seen_dirs: list[str] = []

    class FakeXunleiResolver:
        def open_session(self, url: str, pwd: str = "") -> NetdiskSession:
            return NetdiskSession(platform="xunlei", share_id="x1", title="迅雷合集", pwd=pwd, root_id="fld77")

        def list(self, session: NetdiskSession, dir_id: str = "") -> list[NetdiskFile]:
            seen_dirs.append(dir_id)
            if dir_id == "fld77":
                return [NetdiskFile(fid="sub1", name="PartA.zip", size=2048, is_dir=False)]
            return [NetdiskFile(fid="wrong", name="RootOnly.txt", size=100, is_dir=False)]

    prev = npv.list_share_files(
        "https://pan.xunlei.com/s/x1?pwd=1234",
        resolver_factory=lambda plat, url, http: FakeXunleiResolver(),
    )
    assert seen_dirs == ["fld77"]
    assert len(prev.files) == 1 and prev.files[0].name == "PartA.zip"

    # NetdiskSearchWidget must emit pick_files_requested for xunlei instead of refusing it
    w = NetdiskSearchWidget()
    try:
        hit = NetdiskHit(platform="xunlei", title="迅雷包", url="https://pan.xunlei.com/s/x1")
        w._visible_hits = [hit]
        w.selected_hits = lambda: [hit]
        picked: list[NetdiskHit] = []
        w.pick_files_requested.connect(picked.append)
        w._pick_selected_files()
        assert picked == [hit]
    finally:
        w.deleteLater()


# ---------------------------------------------------------------------------
# P5: Domestic Netdisks (Cloud189 天翼云盘, Cloud139 移动云盘, PikPak)
# ---------------------------------------------------------------------------

def test_p5_cloud189_cloud139_pikpak_routing_preview_probe_and_engines(monkeypatch, og_tmp):
    import json
    from cozone.core import netdisk_preview as npv
    from cozone.core import router
    from cozone.core import share_probe as sp
    from cozone.core.events import Emitter, parse_line
    from cozone.core.models import TaskSpec
    from cozone.core.netdisk_search_models import VALIDITY_VALID, NetdiskHit
    from cozone.core import worker
    from tests.site_server import SiteServer, local_only, rewrite_transport

    # 1. Router classification
    r189 = router.classify("https://cloud.189.cn/t/Y7v2a9B3?pwd=abcd")
    assert (r189.platform.value, r189.kind.value, r189.ident) == ("cloud189", "single", "Y7v2a9B3")
    r139 = router.classify("https://caiyun.139.com/w/i/2B3c4D5e?pwd=1122")
    assert (r139.platform.value, r139.kind.value, r139.ident) == ("cloud139", "single", "2B3c4D5e")
    rpp = router.classify("https://mypikpak.com/s/VOaBcDeFg/fldSub9")
    assert (rpp.platform.value, rpp.kind.value, rpp.ident) == ("pikpak", "single", "VOaBcDeFg")

    # 2. HTTP JSON resolver + netdisk_preview + share_probe + Engine execution via SiteServer
    with SiteServer() as server:
        # Cloud189 endpoints
        server.add(
            "cloud.189.cn",
            "/api/open/share/getShareInfoByCodeV2.action",
            body=json.dumps({
                "res_code": 0,
                "shareId": "sh189",
                "fileId": "f189root",
                "fileName": "天翼测试合集",
                "isFolder": True,
                "needAccessCode": True,
                "shareMode": 1,
            }),
        )
        server.add(
            "cloud.189.cn",
            "/api/open/share/checkAccessCode.action",
            body=json.dumps({"res_code": 0, "shareId": "sh189"}),
        )
        server.add(
            "cloud.189.cn",
            "/api/open/share/listShareDir.action",
            body=json.dumps({
                "res_code": 0,
                "fileListAO": {
                    "folderList": [],
                    "fileList": [
                        {"id": "fid189", "name": "lesson1.pdf", "size": 4096, "lastOpTime": "2026-10-01 12:00:00"}
                    ],
                },
            }),
        )
        server.add(
            "cloud.189.cn",
            "/api/open/share/getFileDownloadUrl.action",
            body=json.dumps({"res_code": 0, "fileDownloadUrl": "https://cdn.example.invalid/lesson1.pdf"}),
        )

        # Cloud139 endpoints
        server.add(
            "share-api-outer.yun.139.com",
            "/hcy/share/outLink/getOutLinkInfoV6",
            body=json.dumps({
                "success": True,
                "data": {
                    "linkName": "移动云盘资源包",
                    "caLst": [],
                    "coLst": [{"coID": "co139", "coName": "audio.mp3", "coSize": 8192, "updateTime": "2026-11-01"}],
                },
            }),
            method="POST",
        )
        server.add(
            "share-api-outer.yun.139.com",
            "/hcy/share/outLink/dlLink",
            body=json.dumps({"success": True, "data": {"redrUrl": "https://cdn.example.invalid/audio.mp3"}}),
            method="POST",
        )

        # PikPak alive & dead endpoints
        server.add(
            "api-drive.mypikpak.com",
            "/drive/v1/share",
            body=json.dumps({
                "share_status": "OK",
                "title": "PikPak根目录",
                "pass_code_token": "tok1",
                "files": [],
                "next_page_token": "",
            }),
        )
        server.add(
            "api-drive.mypikpak.com",
            "/drive/v1/share/detail",
            body=json.dumps({
                "files": [
                    {
                        "id": "ppFile1",
                        "kind": "drive#file",
                        "name": "sub_video.mp4",
                        "size": 16384,
                        "web_content_link": "https://cdn.example.invalid/sub_video.mp4",
                    }
                ],
                "next_page_token": "",
            }),
        )
        server.add(
            "cdn.example.invalid",
            "/lesson1.pdf",
            body=b"PDF189" * 64,
            content_type="application/pdf",
        )
        server.add(
            "cdn.example.invalid",
            "/sub_video.mp4",
            body=b"MP4PIK" * 64,
            content_type="video/mp4",
        )

        rewrite_transport(monkeypatch, server, ["cloud.189.cn", "share-api-outer.yun.139.com", "api-drive.mypikpak.com", "cdn.example.invalid"])
        with local_only(server):
            prev189 = npv.list_share_files("https://cloud.189.cn/t/Y7v2a9B3?pwd=abcd")
            assert len(prev189.files) == 1 and prev189.files[0].name == "lesson1.pdf"

            prev139 = npv.list_share_files("https://caiyun.139.com/w/i/2B3c4D5e?pwd=1122")
            assert len(prev139.files) == 1 and prev139.files[0].name == "audio.mp3"

            prev_pp = npv.list_share_files("https://mypikpak.com/s/VOaBcDeFg/fldSub9")
            assert len(prev_pp.files) == 1 and prev_pp.files[0].name == "sub_video.mp4"

            pr189 = sp.probe_netdisk_hit(NetdiskHit(platform="cloud189", title="", url="https://cloud.189.cn/t/Y7v2a9B3?pwd=abcd"))
            assert pr189.validity == VALIDITY_VALID and pr189.size_bytes == 4096

            import io
            out_buf = io.StringIO()
            spec = TaskSpec("https://cloud.189.cn/t/Y7v2a9B3?pwd=abcd", "cloud189", "single", str(og_tmp))
            worker.run_worker(spec, Emitter(out_buf))
            events = [parse_line(ln) for ln in out_buf.getvalue().splitlines()]
            assert any(e and e.get("t") == "done" and e.get("ok") == 1 for e in events)


# ---------------------------------------------------------------------------
# P6: International Direct Drives (Gofile, Pixeldrain, MediaFire, Google Drive)
# ---------------------------------------------------------------------------

def test_p6_international_drives_routing_preview_probe_and_engines(monkeypatch, og_tmp):
    import base64
    import io
    import json
    from cozone.core import netdisk_preview as npv
    from cozone.core import router
    from cozone.core import share_probe as sp
    from cozone.core import worker
    from cozone.core.events import Emitter, parse_line
    from cozone.core.models import TaskSpec
    from cozone.core.netdisk_search_models import VALIDITY_EXPIRED, NetdiskHit
    from tests.site_server import SiteServer, local_only, rewrite_transport

    # 1. Router classification
    assert router.classify("https://gofile.io/d/AbCdEf").platform.value == "gofile"
    assert router.classify("https://pixeldrain.com/u/xY9z8W").platform.value == "pixeldrain"
    assert router.classify("https://pixeldrain.com/l/album1").kind.value == "collection"
    assert router.classify("https://www.mediafire.com/file/mfKey123/archive.zip/file").platform.value == "mediafire"
    assert router.classify("https://drive.google.com/file/d/1A2B3C4D5E/view?usp=sharing").platform.value == "gdrive"
    assert router.classify("https://drive.google.com/drive/folders/1FoldErKey?usp=sharing").kind.value == "collection"

    scrambled = base64.b64encode(b"https://cdn.example.invalid/mf_asset.7z").decode("ascii")
    with SiteServer() as server:
        # Gofile
        server.add("api.gofile.io", "/accounts", body=json.dumps({"status": "ok", "data": {"token": "gf_tok"}}), method="POST")
        server.add(
            "api.gofile.io",
            "/contents/AbCdEf",
            body=json.dumps({
                "status": "ok",
                "data": {
                    "id": "AbCdEf",
                    "name": "GofileFolder",
                    "children": {
                        "f1": {"id": "f1", "type": "file", "name": "weights.safetensors", "size": 5120, "link": "https://cdn.example.invalid/weights.bin"}
                    },
                },
            }),
        )
        server.add(
            "api.gofile.io",
            "/contents/DeadGf",
            body=json.dumps({"status": "error-notFound"}),
        )
        # Pixeldrain
        server.add(
            "pixeldrain.com",
            "/api/list/album1",
            body=json.dumps({
                "success": True,
                "title": "PD包",
                "files": [{"id": "u1", "name": "clip.mp4", "size": 2048}],
            }),
        )
        # MediaFire single file (scrambled URL)
        server.add(
            "www.mediafire.com",
            "/file/mfKey123/archive.zip/file",
            body=f'<html><div class="dl-btn-label" title="archive.zip"></div><a id="downloadButton" data-scrambled-url="{scrambled}">Download</a></html>',
        )
        # Google Drive large-file confirm form
        server.add(
            "drive.usercontent.google.com",
            "/download",
            body=(
                '<html><span class="uc-name-size"><a href="#">model.gguf</a></span>'
                '<form id="download-form" action="https://drive.usercontent.google.com/download">'
                '<input type="hidden" name="id" value="1A2B3C4D5E">'
                '<input type="hidden" name="confirm" value="t">'
                '<input type="hidden" name="uuid" value="uu99">'
                '</form></html>'
            ),
            content_type="text/html",
        )
        server.add("cdn.example.invalid", "/weights.bin", body=b"WEIGHTS" * 64, content_type="application/octet-stream")

        rewrite_transport(
            monkeypatch,
            server,
            ["api.gofile.io", "pixeldrain.com", "www.mediafire.com", "drive.usercontent.google.com", "cdn.example.invalid"],
        )
        with local_only(server):
            prev_gf = npv.list_share_files("https://gofile.io/d/AbCdEf")
            assert len(prev_gf.files) == 1 and prev_gf.files[0].name == "weights.safetensors"

            pr_dead = sp.probe_netdisk_hit(NetdiskHit(platform="gofile", title="", url="https://gofile.io/d/DeadGf"))
            assert pr_dead.validity == VALIDITY_EXPIRED

            prev_pd = npv.list_share_files("https://pixeldrain.com/l/album1")
            assert len(prev_pd.files) == 1 and prev_pd.files[0].name == "clip.mp4"

            prev_mf = npv.list_share_files("https://www.mediafire.com/file/mfKey123/archive.zip/file")
            assert len(prev_mf.files) == 1 and prev_mf.files[0].token == "https://cdn.example.invalid/mf_asset.7z"

            prev_gd = npv.list_share_files("https://drive.google.com/file/d/1A2B3C4D5E/view?usp=sharing")
            assert len(prev_gd.files) == 1 and "confirm=t" in prev_gd.files[0].token and prev_gd.files[0].name == "model.gguf"

            out_buf = io.StringIO()
            spec = TaskSpec("https://gofile.io/d/AbCdEf", "gofile", "single", str(og_tmp))
            worker.run_worker(spec, Emitter(out_buf))
            events = [parse_line(ln) for ln in out_buf.getvalue().splitlines()]
            assert any(e and e.get("t") == "done" and e.get("ok") == 1 for e in events)


# ---------------------------------------------------------------------------
# P7: New Content Platforms (Kuaishou, Zhihu, WeChat, Telegram, GitHub, Pixiv)
# ---------------------------------------------------------------------------

def test_p7_content_platforms_routing_and_engines(monkeypatch, og_tmp):
    import io
    import json
    from cozone.core import router, worker
    from cozone.core.events import Emitter, parse_line
    from cozone.core.models import TaskSpec
    from cozone.engines.github_engine import pick_release_assets
    from tests.site_server import SiteServer, local_only, rewrite_transport

    # 1. Routing rules
    assert router.classify("https://v.kuaishou.com/abc123").platform.value == "kuaishou"
    assert router.classify("https://www.kuaishou.com/short-video/3x9a8b7c").kind.value == "single"
    assert router.classify("https://zhuanlan.zhihu.com/p/123456").platform.value == "zhihu"
    assert router.classify("https://www.zhihu.com/question/10/answer/20").ident == "a-20"
    assert router.classify("https://mp.weixin.qq.com/s/AbCdEf123").platform.value == "wechat"
    tg = router.classify("https://t.me/channel_demo/42")
    assert tg.platform.value == "telegram" and tg.url == "https://t.me/s/channel_demo/42"
    gh = router.classify("https://github.com/owner/repo/releases/tag/v1.0.0")
    assert gh.platform.value == "github" and gh.ident == "owner/repo"
    px = router.classify("https://www.pixiv.net/artworks/99887766")
    assert px.platform.value == "pixiv" and px.ident == "99887766"

    # 2. GitHub Releases asset arch filter
    assets = [
        {"name": "app-linux-amd64.tar.gz", "browser_download_url": "https://cdn.example.invalid/linux.tar.gz"},
        {"name": "app-win-x64.exe", "browser_download_url": "https://cdn.example.invalid/win.exe"},
        {"name": "app-win-x64.exe.sha256", "browser_download_url": "https://cdn.example.invalid/win.exe.sha256"},
    ]
    assert [a["name"] for a in pick_release_assets(assets, "win")] == ["app-win-x64.exe"]

    # 3. Live HTML/API extraction + media download via SiteServer
    with SiteServer() as server:
        server.add(
            "www.kuaishou.com",
            "/short-video/3x9a8b7c",
            '<script>window.__APOLLO_STATE__={"a":{"userName":"作者A","caption":"测试快手","photoUrl":"https://cdn.example.invalid/ks.mp4"}};</script>',
        )
        server.add(
            "zhuanlan.zhihu.com",
            "/p/123456",
            '<script id="js-initialData" type="text/json">' + json.dumps({
                "initialState": {
                    "entities": {
                        "articles": {
                            "123456": {
                                "title": "知乎长文",
                                "author": {"name": "作者Z"},
                                "content": '<p>正文内容<img data-original="https://pic1.zhimg.com/v2-abc_r.jpg"></p>',
                            }
                        }
                    }
                }
            }) + "</script>",
        )
        server.add(
            "mp.weixin.qq.com",
            "/s/AbCdEf123",
            '<html><script>var msg_title="微信标题";var nickname="公众号名";</script><div id="js_content"><img data-src="https://mmbiz.qpic.cn/mmbiz_png/demo/0"></div></html>',
        )
        server.add(
            "t.me",
            "/s/channel_demo/42",
            '<div class="tgme_channel_info_header_title">TG Channel</div><div class="tgme_widget_message_photo_wrap" style="background-image:url(\'https://cdn.example.invalid/tg.jpg\')"></div><div class="tgme_widget_message_text">Hello TG</div>',
        )
        server.add(
            "api.github.com",
            "/repos/owner/repo/releases/tags/v1.0.0",
            body=json.dumps({"name": "Release 1.0", "assets": assets}),
            content_type="application/json",
        )
        server.add("cdn.example.invalid", "/ks.mp4", body=b"KSMP4" * 64, content_type="video/mp4")
        server.add("pic1.zhimg.com", "/v2-abc_r.jpg", body=b"JPGZH" * 64, content_type="image/jpeg")
        server.add("mmbiz.qpic.cn", "/mmbiz_png/demo/0", body=b"PNGWX" * 64, content_type="image/png")
        server.add("cdn.example.invalid", "/tg.jpg", body=b"JPGTG" * 64, content_type="image/jpeg")
        server.add("cdn.example.invalid", "/win.exe", body=b"MZWIN" * 64, content_type="application/octet-stream")

        rewrite_transport(
            monkeypatch,
            server,
            ["www.kuaishou.com", "zhuanlan.zhihu.com", "mp.weixin.qq.com", "t.me", "api.github.com", "cdn.example.invalid", "pic1.zhimg.com", "mmbiz.qpic.cn"],
        )
        with local_only(server):
            for u, plat, kind in (
                ("https://www.kuaishou.com/short-video/3x9a8b7c", "kuaishou", "single"),
                ("https://zhuanlan.zhihu.com/p/123456", "zhihu", "single"),
                ("https://mp.weixin.qq.com/s/AbCdEf123", "wechat", "single"),
                ("https://t.me/s/channel_demo/42", "telegram", "single"),
                ("https://github.com/owner/repo/releases/tag/v1.0.0", "github", "collection"),
            ):
                buf = io.StringIO()
                spec = TaskSpec(u, plat, kind, str(og_tmp))
                if plat == "github":
                    spec.options.media = {"github_arch": "win"}
                worker.run_worker(spec, Emitter(buf))
                evs = [parse_line(ln) for ln in buf.getvalue().splitlines()]
                assert any(e and e.get("t") == "done" and e.get("ok") >= 1 for e in evs), (plat, evs)


# ---------------------------------------------------------------------------
# P8: Fine-Grained URL Semantics (Bilibili ?p=N, YouTube ?t=, Mirrors & Trackers)
# ---------------------------------------------------------------------------

def test_p8_url_semantics_bilibili_part_youtube_ts_and_mirror_scrubbing(request, tmp_path):
    from tests.qt_helpers import qapp
    from cozone.core import url_semantics as us
    from cozone.core.settings import Settings
    from cozone.gui.studio.engine_host import StudioHost

    qapp(request)

    # Bilibili strips tracking noise while preserving ?p=4
    sem_b = us.parse_url_semantics("https://www.bilibili.com/video/BV1xx411c7mD?p=4&spm_id_from=333.999&vd_source=abc")
    assert sem_b.platform == "bilibili"
    assert sem_b.bili_part == 4
    assert sem_b.clean_url == "https://www.bilibili.com/video/BV1xx411c7mD?p=4"
    assert "4P" in sem_b.summary

    # YouTube parses ?t=1m35s / ?si= tracker scrubbed without mutating timestamp semantics
    sem_y = us.parse_url_semantics("https://youtu.be/dQw4w9WgXcQ?t=1m35s&si=trackToken")
    assert sem_y.platform == "youtube"
    assert sem_y.yt_start_seconds == 95
    assert sem_y.yt_subtitles_hint is True
    assert "si=" not in sem_y.clean_url and "01:35" in sem_y.summary

    # Mirror hosts normalize cleanly to canonical platforms & strip X tracking query ?s=20&t=...
    sem_x = us.parse_url_semantics("https://xcancel.com/nasa/status/987654?s=20&t=xyz&utm_source=share")
    assert sem_x.platform == "x" and sem_x.normalized_mirror is True
    assert sem_x.clean_url == "https://x.com/nasa/status/987654"
    sem_tt = us.parse_url_semantics("https://vxtiktok.com/@alice/video/12345?utm_medium=android")
    assert sem_tt.platform == "tiktok" and sem_tt.clean_url == "https://www.tiktok.com/@alice/video/12345"

    # StudioHost preserves semantic metadata in task options and scrubbed target URL
    s = Settings(str(tmp_path / "settings.json"))
    s.check_updates = False
    s.out_dir = str(tmp_path / "out")
    host = StudioHost(s)
    try:
        added, _d, errs = host.admit_text(
            "https://www.bilibili.com/video/BV1xx411c7mD?p=3&spm_id_from=333\n"
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=95s&si=abc"
        )
        assert added == 2 and not errs
        tasks = list(host.sched.tasks.values())
        bili = next(t for t in tasks if t.spec.platform == "bilibili")
        yt = next(t for t in tasks if t.spec.platform == "youtube")
        assert "?p=3" in bili.spec.url and "spm_id_from" not in bili.spec.url
        assert bili.spec.options.media.get("bili_part") == 3
        assert yt.spec.options.media.get("yt_start_s") == 95
    finally:
        host.shutdown()


# ---------------------------------------------------------------------------
# P9: Split Archive Detection & Auto Unpack Password Extraction
# ---------------------------------------------------------------------------

def _write_zipcrypto_zip(out_path, member_name: str, payload: bytes, password: str) -> None:
    """Build a minimal standard PKWARE ZipCrypto-encrypted STORE .zip purely in stdlib Python."""
    import struct
    import zlib

    def _crc32_step(crc: int, byte_val: int) -> int:
        return zlib.crc32(bytes([byte_val]), crc ^ 0xFFFFFFFF) ^ 0xFFFFFFFF

    keys = [0x12345678, 0x23456789, 0x34567890]

    def _update(b: int) -> None:
        keys[0] = (zlib.crc32(bytes([b]), keys[0] ^ 0xFFFFFFFF) ^ 0xFFFFFFFF) & 0xFFFFFFFF
        keys[1] = (((keys[1] + (keys[0] & 0xFF)) & 0xFFFFFFFF) * 134775813 + 1) & 0xFFFFFFFF
        keys[2] = (zlib.crc32(bytes([(keys[1] >> 24) & 0xFF]), keys[2] ^ 0xFFFFFFFF) ^ 0xFFFFFFFF) & 0xFFFFFFFF

    def _stream_byte() -> int:
        t = (keys[2] & 0xFFFF) | 2
        return ((t * (t ^ 1)) >> 8) & 0xFF

    for ch in password.encode("utf-8"):
        _update(ch)

    crc = zlib.crc32(payload) & 0xFFFFFFFF
    # Standard PKWARE 12-byte encryption check header ending with high byte of CRC-32
    header_plain = bytearray([0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77, 0x88, 0x99, 0xAA, 0xBB, (crc >> 24) & 0xFF])
    enc = bytearray()
    for b in bytes(header_plain) + payload:
        k = _stream_byte()
        enc.append(b ^ k)
        _update(b)

    name_b = member_name.encode("utf-8")
    comp_size = len(enc)
    uncomp_size = len(payload)
    # Local File Header (flags=0x0801: UTF-8 + encrypted)
    lfh = struct.pack(
        "<IHHHHHIIIHH",
        0x04034B50, 20, 0x0801, 0, 0, 0x5021, crc, comp_size, uncomp_size, len(name_b), 0,
    ) + name_b + bytes(enc)
    cd_offset = len(lfh)
    cdh = struct.pack(
        "<IHHHHHHIIIHHHHHII",
        0x02014B50, 20, 20, 0x0801, 0, 0, 0x5021, crc, comp_size, uncomp_size,
        len(name_b), 0, 0, 0, 0, 0, 0,
    ) + name_b
    eocd = struct.pack(
        "<IHHHHIIH",
        0x06054B50, 0, 0, 1, 1, len(cdh), cd_offset, 0,
    )
    out_path.write_bytes(lfh + cdh + eocd)


def test_p9_split_archive_and_auto_unpack_password(request, tmp_path, monkeypatch):
    import zipfile
    from PySide6.QtGui import QDesktopServices
    from tests.qt_helpers import qapp
    from cozone.core import archive_extract as ae
    from cozone.core.settings import Settings
    from cozone.gui.studio.engine_host import StudioHost
    from cozone.gui.studio.page_transfers import TransfersPage

    qapp(request)

    # 1. Split archive detection & missing-volume checks
    d_miss = tmp_path / "miss_part"
    d_miss.mkdir()
    (d_miss / "pkg.part1.rar").write_bytes(b"Rar!1")
    (d_miss / "pkg.part3.rar").write_bytes(b"Rar!3")
    grp_miss = ae.detect_split_archive_group(d_miss)
    assert grp_miss is not None
    assert grp_miss.missing_volumes == ("pkg.part2.rar",)
    with pytest.raises(ae.SplitArchiveIncompleteError) as exc_info:
        ae.extract_archive_with_passwords(d_miss / "pkg.part1.rar")
    assert "pkg.part2.rar" in str(exc_info.value)

    d_num = tmp_path / "miss_first"
    d_num.mkdir()
    (d_num / "bundle.7z.002").write_bytes(b"002")
    (d_num / "bundle.7z.003").write_bytes(b"003")
    grp_num = ae.detect_split_archive_group(d_num)
    assert grp_num is not None and grp_num.missing_volumes == ("bundle.7z.001",)

    d_zsplit = tmp_path / "miss_zip_cd"
    d_zsplit.mkdir()
    (d_zsplit / "pack.z01").write_bytes(b"z01")
    (d_zsplit / "pack.z02").write_bytes(b"z02")
    grp_z = ae.detect_split_archive_group(d_zsplit)
    assert grp_z is not None and grp_z.missing_volumes == ("pack.zip",)

    d_ok = tmp_path / "complete_split"
    d_ok.mkdir()
    (d_ok / "data.part1.rar").write_bytes(b"1")
    (d_ok / "data.part2.rar").write_bytes(b"2")
    picked = ae.find_extractable_archive(d_ok, cur_name="data.part2.rar")
    assert picked is not None and picked.name == "data.part1.rar"
    assert ae.detect_split_archive_group(d_ok).missing_volumes == ()

    # 2. Encrypted ZIP password auto-try & sidecar collection + Zip-Slip guard
    arc_dir = tmp_path / "zip_case"
    arc_dir.mkdir()
    (arc_dir / "说明.txt").write_text("附带资料 解压密码：sidecar77", encoding="utf-8")
    enc_zip = arc_dir / "secret_pkg.zip"
    _write_zipcrypto_zip(enc_zip, "docs/readme.txt", b"OmniGrab P9 decrypted!", "zip99")

    with pytest.raises(ValueError, match="密码"):
        ae.extract_archive_with_passwords(enc_zip, passwords=["wrongpass"])

    cands = ae.collect_candidate_passwords(arc_dir, extra_passwords=["zip99"])
    assert cands[:2] == ["zip99", "sidecar77"]
    dest_dir, count, used_pwd = ae.extract_archive_with_passwords(enc_zip, passwords=cands)
    assert count == 1 and used_pwd == "zip99"
    assert (dest_dir / "docs" / "readme.txt").read_bytes() == b"OmniGrab P9 decrypted!"

    slip_zip = arc_dir / "slip.zip"
    with zipfile.ZipFile(slip_zip, "w") as zf:
        zf.writestr("../escape.txt", b"bad")
    with pytest.raises(ValueError, match="Zip-Slip"):
        ae.extract_archive_safely(slip_zip, tmp_path / "slip_out")

    # 3. StudioHost + PageTransfers end-to-end auto-unpack without prompting dialog
    s = Settings(str(tmp_path / "settings_p9.json"))
    s.check_updates = False
    s.out_dir = str(tmp_path / "out_p9")
    host = StudioHost(s)
    toasts: list[str] = []
    host.toast_requested.connect(toasts.append)
    monkeypatch.setattr(QDesktopServices, "openUrl", staticmethod(lambda _u: True))
    try:
        added, _d, errs = host.admit_text("https://pan.quark.cn/s/SplitZipPkgP9 解压密码：zip99")
        assert added == 1 and not errs
        task = next(t for t in host.sched.tasks.values() if "SplitZipPkgP9" in t.spec.url)
        assert task.spec.options.media.get("unpack_password") == "zip99"

        out_folder = tmp_path / "task_done"
        out_folder.mkdir()
        task_zip = out_folder / "release_bundle.zip"
        _write_zipcrypto_zip(task_zip, "bin/app.cfg", b"ok=true", "zip99")

        page = TransfersPage(host)
        page._extract_zip_task(task_zip, task=task)
        assert (out_folder / "release_bundle" / "bin" / "app.cfg").read_bytes() == b"ok=true"
        assert any("已自动匹配解压密码" in msg for msg in toasts)
        page.close()
        page.deleteLater()
    finally:
        host.shutdown()






# ---------------------------------------------------------------------------
# 7z archive pre-check / failed-extraction cleanup hardening (v0.66)
# ---------------------------------------------------------------------------
def _fake_7z_listing(src, members):
    lines = [
        "7-Zip 24.09 (x64) : Copyright (c) 1999-2024 Igor Pavlov : 2024-11-29",
        "",
        f"Listing archive: {src}",
        "",
        "--",
        f"Path = {src}",
        "Type = 7z",
        "Physical Size = 3",
        "",
        "----------",
    ]
    for row in members:
        lines.extend(row)
        lines.append("")
    return "\r\n".join(lines)


def test_7z_precheck_rejects_symlink_member_before_extracting(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from cozone.core import archive_extract as ae

    stub = tmp_path / "7z.exe"
    stub.write_bytes(b"stub")
    src = tmp_path / "pkg.7z"
    src.write_bytes(b"7z")
    listing = _fake_7z_listing(
        src,
        [
            ["Path = safe/file.txt", "Size = 5", "Attributes = A"],
            ["Path = escape_link", "Size = 0", "Attributes = lrwxrwxrwx", "Symbolic Link = C:/Windows"],
        ],
    )
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout=listing, stderr="")

    monkeypatch.setattr(ae.subprocess, "run", fake_run)
    with pytest.raises(ValueError, match="符号链接"):
        ae.extract_archive_safely(src, tmp_path / "symlink_out", seven_zip=str(stub))
    assert len(calls) == 1, "the extract command must never run after a rejected member"
    assert not (tmp_path / "symlink_out").exists()


def test_7z_failed_extraction_cleans_only_files_this_run_created(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from cozone.core import archive_extract as ae

    stub = tmp_path / "7z.exe"
    stub.write_bytes(b"stub")
    src = tmp_path / "pkg.7z"
    src.write_bytes(b"7z")
    listing = _fake_7z_listing(src, [["Path = safe/file.txt", "Size = 5", "Attributes = A"]])

    def fake_run(cmd, **_kwargs):
        if cmd[1] == "l":
            return SimpleNamespace(returncode=0, stdout=listing, stderr="")
        out_arg = next(c for c in cmd if c.startswith("-o"))
        root = ae.Path(out_arg[2:])
        (root / "safe").mkdir(parents=True, exist_ok=True)
        (root / "safe" / "file.txt").write_bytes(b"half")
        return SimpleNamespace(returncode=2, stdout="ERROR: Data Error", stderr="")

    monkeypatch.setattr(ae.subprocess, "run", fake_run)
    fresh = tmp_path / "fresh_out"
    with pytest.raises(ValueError, match="解压失败"):
        ae.extract_archive_safely(src, fresh, seven_zip=str(stub))
    assert not fresh.exists(), "a destination created by this run is removed again"

    existing = tmp_path / "existing_out"
    existing.mkdir()
    (existing / "keep.txt").write_text("keep", encoding="utf-8")
    with pytest.raises(ValueError, match="解压失败"):
        ae.extract_archive_safely(src, existing, seven_zip=str(stub))
    assert (existing / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert not (existing / "safe").exists(), "partial output of the failed run is removed"


def test_extract_archive_with_passwords_caps_candidates(tmp_path, monkeypatch):
    from cozone.core import archive_extract as ae

    src = tmp_path / "pkg.7z"
    src.write_bytes(b"7z")
    tried: list[str] = []

    def fake_extract(_path, _dest=None, *, password="", **_kwargs):
        tried.append(password)
        raise ValueError("无法读取压缩包目录（可能解压密码错误或缺失密码）")

    monkeypatch.setattr(ae, "extract_archive_safely", fake_extract)
    candidates = [f"pwd{i}" for i in range(ae.MAX_UNPACK_PASSWORD_CANDIDATES + 8)]
    with pytest.raises(ValueError, match="密码"):
        ae.extract_archive_with_passwords(src, passwords=candidates)
    assert tried[0] == ""
    assert tried[1:] == candidates[: ae.MAX_UNPACK_PASSWORD_CANDIDATES]
