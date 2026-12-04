"""Scene ``bulk`` (G3): the bulk manager (批量管理) in five states at 1280×800 - empty, an import under way, a
100 000-link batch over eight platforms (Instagram held by the breaker, 抖音 cooling down), its failed rows, and the
Instagram rows only (the platform filter).  The rows come from a scene store that makes one bounded page at a time (the
real queue would need a 100 000-row import per theme).  The visible link rows of each shot go to checks.json as
``_g3_rows``."""
from __future__ import annotations

import threading

WINDOWS = ("bulk",)
TITLES = {
    "bulk_empty": "批量管理：还没有批次",
    "bulk_importing": "批量管理：正在后台整理（关闭窗口不影响整理）",
    "bulk_mixed": ("批量管理：10 万条、8 个平台的批次（平台列与带数量的平台筛选；Instagram 需登录已暂停、抖音限流；"
                   "启动时暂停的批次）"),
    "bulk_failed": "批量管理：失败的链接（原因列）",
    "bulk_platform": "批量管理：只看 Instagram",
    "bulk_canceling": "批量管理：分块取消一个大批次时的进度（v0.17）",
}
ROW_TARGET = 10                     # visible link rows at 1280×800 (preview A measured 10)
PLATFORMS = {"instagram": 30_000, "x": 18_000, "douyin": 14_000, "bilibili": 12_000, "youtube": 10_000,
             "xiaohongshu": 7_000, "weibo": 5_000, "tiktok": 4_000}
LINKS = {"instagram": "https://www.instagram.com/p/C{n:07d}xQ/", "x": "https://x.com/space_daily/status/18{n:010d}",
         "douyin": "https://www.douyin.com/video/74{n:017d}", "bilibili": "https://www.bilibili.com/video/BV1{n:09d}",
         "youtube": "https://www.youtube.com/watch?v=yt{n:09d}",
         "xiaohongshu": "https://www.xiaohongshu.com/explore/6{n:023d}",
         "weibo": "https://weibo.com/1234567890/Ow{n:07d}", "tiktok": "https://www.tiktok.com/@cat.daily/video/73{n:017d}"}
ERRORS = ["需要登录：请更新 Instagram 登录", "作品不存在或已删除", "平台限流（429），稍后重试", "连接超时（30 秒）"]


def _split(total: int, done_share: float) -> dict:
    done = int(total * done_share)
    failed = total // 40
    claimed = 4
    return {"done": done, "failed": failed, "claimed": claimed, "pending": total - done - failed - claimed}


class SceneStore:
    """What BulkDialog reads, for a few fixed batches; rows are made per page."""

    def __init__(self, batches: str = "full"):
        self.gate = threading.Event()
        self.per = {p: _split(n, 0.42 if p != "instagram" else 0.18) for p, n in PLATFORMS.items()}
        self.per["instagram"]["held"] = self.per["instagram"]["pending"]
        totals = {s: sum(c[s] for c in self.per.values()) for s in ("pending", "claimed", "done", "failed")}
        big = {"id": "big", "name": "清单-11月.csv", "status": "ready", "accepted": 100_000,
               "counts": dict(totals, canceled=0)}
        old = {"id": "old", "name": "粘贴 11-10 21:40 · 260 条", "status": "complete", "accepted": 260,
               "counts": {"pending": 0, "claimed": 0, "done": 237, "failed": 23, "canceled": 0}}
        held = {"id": "held", "name": "收藏夹导出.txt", "status": "paused", "hold": "startup", "accepted": 2_984,
                "counts": {"pending": 2_984, "claimed": 0, "done": 0, "failed": 0, "canceled": 0}}
        self.batches = {"full": [big, held, old], "importing": [old], "empty": []}[batches]

    def list_batches(self, limit=100, offset=0):
        return [dict(b) for b in self.batches[offset:offset + limit]]

    def get_batch(self, batch_id):
        return next((dict(b) for b in self.batches if b["id"] == batch_id), None)

    def counts(self, batch_id=None):
        return dict(self.get_batch(batch_id)["counts"])

    def platform_counts(self, batch_id):
        if batch_id != "big":
            b = self.get_batch(batch_id)
            return {"x": {k: v for k, v in b["counts"].items() if v}} if b else {}
        return {p: dict(c) for p, c in self.per.items()}

    def platform_holds(self, batch_id=None):
        return {"big": {"instagram": ["need_login"]}} if batch_id in (None, "big") else {}

    def page_items(self, batch_id, *, status=None, limit=100, offset=0, platform=None):
        plats = [platform] if platform else list(PLATFORMS) if batch_id == "big" else ["x"]
        counts = self.platform_counts(batch_id).get(platform, {}) if platform else self.counts(batch_id)
        total = counts.get(status, 0) if status else sum(n for s, n in counts.items() if s != "held")
        out = []
        for n in range(offset, min(total, offset + limit)):
            p = plats[n % len(plats)]
            st = status or (("done" if n % 3 == 0 else "claimed" if n % 17 == 5 else "pending") if batch_id == "big"
                            else "failed" if n % 11 == 10 else "done")
            err = ERRORS[0] if st == "failed" and p == "instagram" else ERRORS[1 + n % 3] if st == "failed" else ""
            out.append({"id": n + 1, "url": LINKS[p].format(n=n + 1), "platform": p, "status": st, "error": err,
                        "hold": "" if not (p == "instagram" and st == "pending") else ""})
        return out

    def import_text(self, text, template=None, *, name="", cancel=None, progress=None, halt=None):
        progress({"status": "importing", "scanned": 212_000, "accepted": 208_311, "duplicates": 3_102,
                  "invalid": 587, "total": 208_311})
        self.gate.wait(30)
        return {"id": "new", "name": name, "status": "canceled", "accepted": 0, "duplicates": 0, "invalid": 0,
                "counts": {"pending": 0, "claimed": 0, "done": 0, "failed": 0, "canceled": 0}}


def _rows(dlg) -> int:
    t = dlg.item_table
    return t.viewport().height() // max(1, t.verticalHeader().defaultSectionSize())


def shoot(ctx) -> None:
    if "bulk" not in ctx.only:
        return
    sh, w, shots = ctx.sh, ctx.w, ctx.shots
    from cozone.gui.bulk_dialog import BulkDialog

    def open_with(store, states=None):
        dlg = BulkDialog(store, w, task_defaults={"platforms": {}}, platform_states=lambda: dict(states or {}))
        sh.show_hidden(dlg)
        dlg.resize(*sh.FULL)
        dlg.wait_idle(10)
        sh.pump(0.1)
        return dlg

    def done(dlg):
        dlg.shutdown()
        dlg.close()
        dlg.deleteLater()
        sh.pump(0.05)

    rows: dict = {}
    sh.step("bulk manager: empty")
    dlg = open_with(SceneStore("empty"))
    shots.grab(dlg, "bulk_empty", sh.FULL)
    done(dlg)

    sh.step("bulk manager: importing")
    store = SceneStore("importing")
    dlg = open_with(store)
    dlg.import_text("https://x.com/a/status/1", label="清单-11月.csv")
    sh.wait_until(lambda: "已读取" in dlg.progress_label.text(), 5)
    shots.grab(dlg, "bulk_importing", sh.FULL)
    store.gate.set()
    dlg.wait_idle(10)
    done(dlg)

    sh.step("bulk manager: 100 000 mixed links")
    dlg = open_with(SceneStore("full"), {"douyin": ("cooldown", None)})
    shots.grab(dlg, "bulk_mixed", sh.FULL)
    rows["bulk_mixed"] = _rows(dlg)
    dlg.status_filter.setCurrentIndex(dlg.status_filter.findData("failed"))
    dlg.wait_idle(10)
    shots.grab(dlg, "bulk_failed", sh.FULL)
    rows["bulk_failed"] = _rows(dlg)
    dlg.status_filter.setCurrentIndex(0)
    dlg.platform_model.set_selection({"instagram"})
    dlg.wait_idle(10)
    shots.grab(dlg, "bulk_platform", sh.FULL)
    rows["bulk_platform"] = _rows(dlg)
    dlg.platform_model.set_selection(set())
    dlg.wait_idle(10)
    dlg.show_operation({"batch_id": "b1", "op": "cancel", "done": 120_000, "total": 1_000_000, "finished": False})
    sh.pump(0.05)
    shots.grab(dlg, "bulk_canceling", sh.FULL)
    done(dlg)
    shots.results["_g3_rows"] = {name + sh.SCALE_TAG: n for name, n in rows.items()}
    short = {k: n for k, n in rows.items() if n < ROW_TARGET}
    if short:
        sh.step(f"bulk manager: fewer than {ROW_TARGET} visible link rows: {short}")
