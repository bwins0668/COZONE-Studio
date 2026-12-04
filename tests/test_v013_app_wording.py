"""v0.13 integration (app): a B站 主页's 「图片」 also brings the UP主's 图文 (``bili_opus.enabled``: images on), and
only 「视频」 leaves them out - said where a subscription's 图片 / 视频 choice is made (此订阅的下载内容…: a tooltip on
图片 and a short hint line, only when a B站 主页 subscription is selected) and where it is shown (the 订阅 window's
下载内容 tooltip: the cell keeps its text and its width).  A B站 合集 / 收藏夹 downloads no 图文: no hint for it
(review).  Offscreen; the store lives in a temporary APPDATA (``fresh_appdata``).
"""
from __future__ import annotations

import pytest

from cozone.core.subscriptions import SubscriptionStore
from cozone.gui import subscriptions_dialog as SD
from tests import qt_helpers

BILI = "https://space.bilibili.com/528182630"
# (review) a B站 合集 / 收藏夹 downloads no 图文 (only the works page does): no hint for it
BILI_LIST = "https://space.bilibili.com/528182630/lists/123456?type=season"
BILI_FAV = "https://space.bilibili.com/528182630/favlist?fid=654321"
X = "https://x.com/nasa"
EFFECTIVE = "图片和视频 · 原画 · 全部"


@pytest.fixture
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture
def store(fresh_appdata):
    s = SubscriptionStore.load()
    assert s.add(BILI)[1] and s.add(X)[1] and s.add(BILI_LIST)[1] and s.add(BILI_FAV)[1]
    return s


def test_the_override_dialog_says_that_bilibili_images_include_the_opus(app, store):
    bili, x = store.find(BILI), store.find(X)
    d = SD.SubscriptionOverrideDialog([bili])
    try:
        assert d.bili_hint is not None and d.bili_hint.text() == SD.BILI_OPUS_HINT
        assert d.bili_hint.isVisibleTo(d) and d.bili_hint.wordWrap()
        assert d.cb_images.toolTip() == SD.BILI_OPUS_TIP and d.cb_videos.toolTip() == ""
        assert SD.BILI_OPUS_HINT == "B站 主页：「图片」包括 UP主 的图文。只勾「视频」（单独指定下载内容）就不下图文。"
        assert SD.BILI_OPUS_TIP == "B站 主页：「图片」包括 UP主 的图文（插画、摄影、实况图等）；只勾「视频」就不下图文"
        d.adjustSize()
        assert d.width() < 700, "the hint wraps: the dialog does not grow wide"
        # 只勾「视频」 is the per-subscription way to leave the 图文 out
        d.box_media.setChecked(True)
        d.cb_images.setChecked(False)
        assert d.values()[:2] == (False, True)
    finally:
        d.deleteLater()
    lists = [store.find(BILI_LIST), store.find(BILI_FAV)]
    assert [s.kind for s in lists] == ["collection", "collection"]
    for subs in ([x], [], lists, [x, *lists]):               # (a B站 合集 / 收藏夹 brings no 图文)
        d = SD.SubscriptionOverrideDialog(subs)
        try:
            assert d.bili_hint is None and d.cb_images.toolTip() == ""
        finally:
            d.deleteLater()
    d = SD.SubscriptionOverrideDialog([x, bili])             # several selected, one of them B站
    try:
        assert d.bili_hint is not None and d.cb_images.toolTip() == SD.BILI_OPUS_TIP
    finally:
        d.deleteLater()


def test_the_subscription_windows_media_tooltip_says_it_for_bilibili_rows(app, store):
    dlg = SD.SubscriptionsDialog(store, lambda subs: (0, 0), effective=lambda s: EFFECTIVE)
    try:
        bili_row, x_row = dlg.row_of(store.find(BILI)), dlg.row_of(store.find(X))
        cell = dlg.table.item(bili_row, SD.COL_MEDIA)
        assert cell.toolTip() == f"实际下载：{EFFECTIVE}\n{SD.MEDIA_FOLLOW_TIP}\n{SD.BILI_OPUS_TIP}"
        assert cell.text() == "" and cell.data(SD.EFFECTIVE_ROLE) == EFFECTIVE, "the cell shows what it showed"
        assert SD.BILI_OPUS_TIP not in dlg.table.item(x_row, SD.COL_MEDIA).toolTip()
        for url in (BILI_LIST, BILI_FAV):                    # (a B站 合集 / 收藏夹 row: no 图文, no hint)
            tip = dlg.table.item(dlg.row_of(store.find(url)), SD.COL_MEDIA).toolTip()
            assert tip == f"实际下载：{EFFECTIVE}\n{SD.MEDIA_FOLLOW_TIP}", url
        store.set_override([store.find(BILI).key], False, True, None, None, None)      # 只下视频
        dlg.refresh()
        cell = dlg.table.item(dlg.row_of(store.find(BILI)), SD.COL_MEDIA)
        assert cell.text() == "仅视频"
        assert cell.toolTip() == f"此订阅单独设置：仅视频\n实际下载：{EFFECTIVE}\n{SD.BILI_OPUS_TIP}"
        assert dlg.table.horizontalHeader().sectionSize(SD.COL_MEDIA) == SD.COLUMN_WIDTHS[SD.COL_MEDIA]
    finally:
        dlg.close()
        dlg.deleteLater()


def test_the_main_windows_images_box_says_it_too(app, fresh_appdata, og_tmp):
    """(final integration) The main window's 图片 box decides it for a pasted B站 主页 and for subscription updates
    alike (the per-subscription choice overrides it): its tooltip says so."""
    from cozone.core.settings import Settings
    from cozone.gui import main_window as mw
    from cozone.gui import mw_layout

    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates, s.sub_auto_hours = str(og_tmp / "dl"), False, False, 0
    w = mw.MainWindow(s)
    try:
        assert w.cb_img.toolTip() == mw_layout.IMAGES_TIP
        assert mw_layout.IMAGES_TIP == "下载图片；B站 主页（链接或订阅）还会下载 UP主 的图文（只勾「视频」时不下）"
        assert w.cb_vid.toolTip() == ""
    finally:
        w.hide()
        w._health_timer.stop()
        w.sched.shutdown()
        if w._indexer is not None:
            w._indexer.stop()
