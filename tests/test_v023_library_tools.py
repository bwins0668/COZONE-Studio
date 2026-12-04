"""Real Qt/SQLite workflows for fixed organization, cancellation and file repair."""
from __future__ import annotations

import os
import threading
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, QTimer
from PySide6.QtGui import QImage

from cozone.core.library import Library
from cozone.gui import library_dialog as LD
from cozone.gui import qthreads
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def until(predicate, timeout=10000):
    if predicate():
        return True
    loop = QEventLoop()
    tick, deadline = QTimer(), QTimer()
    tick.setInterval(2)
    deadline.setSingleShot(True)
    tick.timeout.connect(lambda: loop.quit() if predicate() else None)
    deadline.timeout.connect(loop.quit)
    tick.start()
    deadline.start(timeout)
    try:
        loop.exec()
    finally:
        tick.stop()
        deadline.stop()
    return bool(predicate())


def _png(path, color=0xFF2455A0):
    path.parent.mkdir(parents=True, exist_ok=True)
    image = QImage(16, 12, QImage.Format_RGB32)
    image.fill(color)
    assert image.save(str(path), "PNG")


def metadata(lib):
    c = lib._conn()
    return {table: [tuple(row) for row in c.execute(f'SELECT * FROM {table} ORDER BY 1,2')]
            for table in ("items", "tags", "files")}


@pytest.fixture
def world(app, fresh_appdata, og_tmp, monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("library organization must not launch a process or desktop handler")
    monkeypatch.setattr("subprocess.Popen", forbidden)
    monkeypatch.setattr("PySide6.QtGui.QDesktopServices.openUrl", forbidden)
    monkeypatch.setattr(os, "startfile", forbidden, raising=False)
    monkeypatch.setattr(os, "system", forbidden)
    root, db = og_tmp / "downloads", og_tmp / "library.db"
    lib = Library(db)
    owners, gates = [], []

    def add(work, *, caption="rocket owned content"):
        path = root / "instagram" / "owned" / f"20261113_{work}_1.png"
        _png(path)
        result = lib.add_file(path, root=root, meta=dict(platform="instagram", author="owned",
            work_id=work, date="20261113", caption=caption, url=f"https://www.instagram.com/p/{work}/"))
        assert result and result['new_item']
        return path

    def create(count=4, matches=None):
        for i in range(count):
            add(f"W{i:04}", caption="rocket owned content" if matches is None or i < matches else "spare content")
        ids = [row['id'] for row in lib.search(limit=count + 1)]
        lib.add_tags(ids, "共有,保留")
        lib.mark_new(ids, src="owned-subscription")
        owner = LD.LibraryDialog(lib, str(root))
        owners.append(owner)
        owner.set_view(LD.VIEW_LIST, persist=False)
        owner.resize(660, 420)
        owner.show()
        owner._poll.stop()
        assert owner.wait_idle(10)
        return owner

    try:
        yield SimpleNamespace(lib=lib, root=root, db=db, add=add, create=create, gates=gates)
    finally:
        for gate in gates:
            gate.set()
        for owner in owners:
            owner.shutdown()
            owner.close()
        assert qthreads.wait_orphans(5000)
        for owner in owners:
            owner.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        lib.close()


def ready(dialog):
    return until(lambda: dialog.scope is not None and not dialog.busy)


def search(owner, text):
    owner.search.blockSignals(True)
    owner.search.setText(text)
    owner.search.blockSignals(False)
    owner.refresh()
    assert owner.wait_idle(10)


def test_all_filtered_matches_are_fixed_beyond_the_loaded_page_and_survive_reopen(world):
    owner = world.create(235, matches=230)
    search(owner, "rocket")
    assert owner.total == 230 and len(owner.rows) == LD.PAGE
    dialog = owner.open_organize("matches")
    search(owner, "spare")  # Change controls before the scope worker necessarily starts.
    assert ready(dialog)
    fixed_ids = {member.id for member in dialog.scope.members}
    assert len(fixed_ids) == 230 and "230" in dialog.scope_label.text()
    later_path = world.add("LATER")
    later_id = next(r['id'] for r in world.lib.search() if r['work_id'] == 'LATER')
    world.lib.mark_new([later_id], src="owned-subscription")
    dialog.add_edit.setText("本次,整批")
    dialog.remove_edit.setText("共有")
    dialog.favorite.setCurrentIndex(1)
    dialog.seen.setChecked(True)
    receipts = []
    dialog.applied.connect(receipts.append)
    assert dialog.apply_changes()
    assert until(lambda: not dialog.busy and bool(receipts))
    assert owner.wait_idle(10)
    assert receipts[0].committed and receipts[0].count == receipts[0].changed == 230
    assert {r['id'] for r in world.lib.search(tag="本次", limit=1000)} == fixed_ids
    assert {r['id'] for r in world.lib.search(favorite=True, limit=1000)} == fixed_ids
    assert world.lib.count_new() == 6  # Five excluded posts plus the later matching post.
    assert world.lib.tags_of(later_id) == [] and later_path.exists()
    assert owner.search.text() == "spare" and {r['work_id'] for r in owner.rows} == {f"W{i:04}" for i in range(230, 235)}
    owner.close()
    assert qthreads.wait_orphans(5000)
    world.lib.close()
    reopened = Library(world.db)
    try:
        assert {r['id'] for r in reopened.search(tag="整批", limit=1000)} == fixed_ids
        assert reopened.count_new() == 6
        assert all("共有" not in reopened.tags_of(item_id) for item_id in fixed_ids)
    finally:
        reopened.close()


@pytest.mark.parametrize("mode", ["selected", "loaded"])
def test_selected_and_loaded_modes_do_not_silently_organize_all_matches(world, mode):
    owner = world.create(230)
    assert owner.total == 230 and len(owner.rows) == LD.PAGE
    selected = list(owner.rows[:2])
    expected = {r['id'] for r in (selected if mode == "selected" else owner.rows)}
    dialog = owner.open_organize(mode, rows=selected)
    assert ready(dialog)
    assert {m.id for m in dialog.scope.members} == expected
    dialog.favorite.setCurrentIndex(1)
    assert dialog.apply_changes()
    assert until(lambda: not dialog.busy)
    assert {r['id'] for r in world.lib.search(favorite=True, limit=1000)} == expected


@pytest.mark.parametrize("menu_index", [0, 1, 2], ids=["selected", "loaded", "matches"])
def test_real_scope_menu_actions_capture_their_own_members(world, menu_index):
    owner = world.create(230)
    owner.table.selectRow(1)
    selected = {row['id'] for row in owner.selected()}
    loaded = {row['id'] for row in owner.rows}
    assert len(selected) == 1 and len(loaded) == LD.PAGE
    menu = owner.tools_menu.actions()[0].menu()
    assert [action.text() for action in menu.actions()] == [
        "选中的作品…", "当前已加载的作品…", "当前筛选的全部匹配作品…"]
    menu.actions()[menu_index].trigger()
    dialog = owner._organize_dlg
    assert dialog is not None and ready(dialog)
    expected = (selected, loaded, {row['id'] for row in world.lib.search(limit=1000)})[menu_index]
    assert {member.id for member in dialog.scope.members} == expected
    assert dialog.scope.count == (1, LD.PAGE, 230)[menu_index]


def test_sql_failure_has_no_partial_edit_and_retry_uses_the_same_original_scope(world):
    owner = world.create()
    dialog = owner.open_organize("selected", rows=list(owner.rows[:2]))
    assert ready(dialog)
    scope = dialog.scope
    before, revision = metadata(world.lib), world.lib.revision
    c = world.lib._conn()
    c.execute("""CREATE TRIGGER reject_tools_delete BEFORE DELETE ON tags WHEN OLD.tag='共有'
                 BEGIN SELECT RAISE(ABORT,'fixture rejects deletion'); END""")
    c.commit()
    dialog.add_edit.setText("新增")
    dialog.remove_edit.setText("共有")
    dialog.favorite.setCurrentIndex(1)
    dialog.seen.setChecked(True)
    receipts = []
    dialog.applied.connect(receipts.append)
    assert dialog.apply_changes()
    assert until(lambda: not dialog.busy)
    assert "fixture rejects deletion" in dialog.status.text()
    assert receipts == [] and metadata(world.lib) == before and world.lib.revision == revision
    assert dialog.apply_button.isEnabled()
    c.execute("DROP TRIGGER reject_tools_delete")
    c.commit()
    assert dialog.apply_changes()
    assert until(lambda: not dialog.busy and bool(receipts))
    assert dialog.scope is scope and receipts[0].count == receipts[0].changed == 2
    assert "整理已保存" in dialog.status.text()


def test_inspection_and_explicit_preview_repair_preserve_indexed_metadata(world):
    owner = world.create(3)
    dialog = owner.open_organize("matches")
    assert ready(dialog)
    rows = list(owner.rows)
    missing, broken = rows[0]['first_image'], rows[1]['first_image']
    before, revision = metadata(world.lib), world.lib.revision
    os.unlink(missing)
    with open(broken, "wb") as stream:
        stream.write(b"not an image")
    assert dialog.inspect_files()
    assert until(lambda: not dialog.busy and dialog.inspection is not None)
    first = dialog.inspection
    assert (first.total, first.checked, first.issues_total) == (3, 3, 2)
    assert {issue.state for issue in first.issues} == {"missing", "decode_failed"}
    assert metadata(world.lib) == before and world.lib.revision == revision
    from pathlib import Path
    _png(Path(missing), 0xFF1010EE)
    _png(Path(broken), 0xFF1010EE)
    assert dialog.retry_failed_previews()
    assert "重试 2 个已加载预览" in dialog.status.text()
    assert owner.loader.wait_idle(5)
    assert all(owner.grid_model.state_of(row) == "ok" for row in rows[:2])
    assert dialog.inspect_files()
    assert until(lambda: not dialog.busy and dialog.inspection is not first)
    assert dialog.inspection.issues_total == 0 and dialog.inspection.decoded_images == 3
    assert metadata(world.lib) == before and world.lib.revision == revision
    owner.close()
    assert qthreads.wait_orphans(5000)
    world.lib.close()
    reopened = Library(world.db)
    try:
        assert metadata(reopened) == before
    finally:
        reopened.close()


@pytest.mark.parametrize("commit_first", [False, True], ids=["before-commit", "after-commit"])
def test_cancel_reports_the_actual_commit_boundary(world, monkeypatch, commit_first):
    owner = world.create()
    dialog = owner.open_organize("matches")
    assert ready(dialog)
    entered, release = threading.Event(), threading.Event()
    world.gates.append(release)
    original = world.lib.organize_scope

    def pause():
        entered.set()
        if not release.wait(10):
            raise RuntimeError("test did not release the actual SQL/commit barrier")
        return 0

    def organize(scope, **kwargs):
        if commit_first:
            receipt = original(scope, **kwargs)
            pause()
            return receipt
        c = world.lib._conn()
        c.create_function("hold_tools_write", 0, pause)
        c.execute("""CREATE TRIGGER hold_tools_insert AFTER INSERT ON tags WHEN NEW.tag='可取消'
                     BEGIN SELECT hold_tools_write(); END""")
        c.commit()
        return original(scope, **kwargs)

    monkeypatch.setattr(world.lib, "organize_scope", organize)
    before, revision = metadata(world.lib), world.lib.revision
    dialog.add_edit.setText("可取消")
    receipts = []
    dialog.applied.connect(receipts.append)
    assert dialog.apply_changes()
    assert entered.wait(5)
    dialog.cancel_work()
    release.set()
    assert until(lambda: not dialog.busy)
    if commit_first:
        assert len(receipts) == 1 and receipts[0].committed and receipts[0].changed == 4
        assert world.lib.count(tag="可取消") == 4 and "整理已保存" in dialog.status.text()
    else:
        assert receipts == [] and metadata(world.lib) == before and world.lib.revision == revision
        assert "已取消" in dialog.status.text() and world.lib.count(tag="可取消") == 0


def test_old_capture_completion_cannot_replace_a_new_scope_window(world, monkeypatch):
    owner = world.create()
    entered, release = threading.Event(), threading.Event()
    world.gates.append(release)
    original = world.lib.capture_scope
    held = []

    def capture(*args, **kwargs):
        result = original(*args, **kwargs)
        if not held:
            held.append(result)
            entered.set()
            if not release.wait(10):
                raise RuntimeError("test did not release the old real capture")
        return result

    monkeypatch.setattr(world.lib, "capture_scope", capture)
    old = owner.open_organize("matches")
    assert until(entered.is_set)
    old.close()
    current = owner.open_organize("selected", rows=list(owner.rows[:1]))
    assert current is not old and ready(current)
    release.set()
    assert qthreads.wait_orphans(5000)
    assert owner._organize_dlg is current and current.scope.count == 1
    assert current.scope is not held[0] and "选中的作品" in current.scope_label.text()
