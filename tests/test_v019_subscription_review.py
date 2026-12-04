"""Observe actual row selection and admission after canceling a marked subscription update."""
import json
import os
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from cozone.core import scheduler as S
from tests.test_sub_run_options import IG, TT, app, win  # noqa: F401


def test_selected_update_after_cancel_reports_real_selection_callback_and_owners(win, monkeypatch, og_tmp):  # noqa: F811
    w = win
    w.subs.add(IG)
    w.subs.add(TT)
    dlg = w._open_subscriptions()
    record = {'snapshots': [], 'callbacks': [], 'clicked': 0, 'selection_events': []}

    def observe(phase):
        selected = dlg._selected()
        owners = {url: w.sched.find_active(url) for url in (IG, TT)}
        snapshot = dict(
            phase=phase, selected_keys=[s.key for s in selected],
            selected_indexes=[(i.row(), i.column()) for i in dlg.table.selectedIndexes()],
            selected_rows=[i.row() for i in dlg.table.selectionModel().selectedRows()],
            current_index=(dlg.table.currentIndex().row(), dlg.table.currentIndex().column()),
            update_selected_enabled=dlg.btn_update_sel.isEnabled(), dialog_enabled=dlg.isEnabled(),
            selection_mode=dlg.table.selectionMode().name, selection_behavior=dlg.table.selectionBehavior().name,
            sorting_enabled=dlg.table.isSortingEnabled(), row_zero_selected=dlg.table.selectionModel().isRowSelected(0),
            table_signals_blocked=dlg.table.signalsBlocked(),
            selection_signals_blocked=dlg.table.selectionModel().signalsBlocked(),
            rows=[dict(row=r, hidden=dlg.table.isRowHidden(r), key=dlg._sub_at(r).key,
                       user_role=dlg.table.item(r, 0).data(Qt.UserRole),
                       mapped=dlg._sub_at(r).key in dlg._by_key)
                  for r in range(dlg.table.rowCount())],
            read_only=w.subs.read_only, scheduler_paused=w.sched.paused,
            keyboard_modifiers=QApplication.keyboardModifiers().value,
            query_keyboard_modifiers=QApplication.queryKeyboardModifiers().value,
            active_modal=type(QApplication.activeModalWidget()).__name__,
            active_owners={u: st.id if st is not None else None for u, st in owners.items()},
            bulk_owners={u: w._bulk_has_active(u) for u in (IG, TT)},
            tasks=[dict(id=t.id, url=t.spec.url, status=t.status, canceled=t.canceled)
                   for t in w.sched.tasks.values()], status=dlg.status.text())
        record['snapshots'].append(snapshot)
        return snapshot

    original_update = dlg.on_update

    def update(subs):
        entry = dict(keys=[s.key for s in subs], before=observe('callback_before'))
        record['callbacks'].append(entry)
        result = original_update(subs)
        entry.update(result=result, after=observe('callback_after'))
        return result

    monkeypatch.setattr(dlg, 'on_update', update)

    def clicked():
        record['clicked'] += 1

    dlg.btn_update_sel.clicked.connect(clicked)
    dlg.table.itemSelectionChanged.connect(
        lambda: record['selection_events'].append(dict(keys=[s.key for s in dlg._selected()],
                                                      button_enabled=dlg.btn_update_sel.isEnabled())))
    try:
        observe('initial')
        dlg.btn_update_all.click()
        tasks = list(w.sched.tasks.values())
        assert len(tasks) == 2
        assert all(t.priority == S.PRIORITY_NORMAL and t.id in w._auto_ids and w._marks_new(t) for t in tasks)
        for t in tasks:
            w.sched.cancel(t.id)
        canceled = observe('after_cancel')
        assert all(t.status == S.CANCELED for t in tasks), canceled
        assert not any(canceled['active_owners'].values()), canceled
        assert not any(canceled['bulk_owners'].values()), canceled
        dlg.table.selectRow(0)
        chosen = observe('after_select')
        assert len(chosen['selected_keys']) == 1 and chosen['update_selected_enabled'], chosen
        dlg.btn_update_sel.click()
        observe('after_click')
        assert record['clicked'] == 1 and len(record['callbacks']) == 1, record
        assert record['callbacks'][0]['keys'] == chosen['selected_keys'], record
        assert record['callbacks'][0]['result'] == (1, 0), record
        fresh = [t for t in w.sched.tasks.values() if t.id not in {x.id for x in tasks}]
        assert len(fresh) == 1 and not w._marks_new(fresh[0]) and fresh[0].priority == S.PRIORITY_NORMAL, record
        assert '标「新」' not in dlg.status.text(), record
    finally:
        try:
            dest = Path(os.environ.get('OG_V019_SUB_REVIEW_EVIDENCE', str(og_tmp / 'subscription-update-observation.json')))
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(json.dumps(record, ensure_ascii=False, indent=2), 'utf-8')
        finally:
            dlg.close()
            QApplication.processEvents()
