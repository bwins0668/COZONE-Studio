"""Approval owner identities, without a database, network request or running scheduler."""
from types import SimpleNamespace

import pytest

from cozone.gui import mw_bulk


_ABSENT = object()


def approval_owner(monkeypatch, scheduler=_ABSENT):
    class Owner(mw_bulk.BulkMixin):
        def _bulk_approve(self, batch):
            self.during_approval()
            return True

        def _bulk_dispatch_action(self, *args):
            self.dispatched.append(args)

    owner = Owner()
    if scheduler is not _ABSENT:
        owner.sched = scheduler
    owner._bulk_store = SimpleNamespace(_generation=4)
    owner._bulk_dispatcher = object()
    owner._bulk_approval_serial = 3
    owner.dispatched = []
    owner.during_approval = lambda: None
    worker = SimpleNamespace(done=object(), cancelled=False, approval_serial=3, intent_id=None)
    owner._bulk_approval_worker = worker
    monkeypatch.setattr(mw_bulk, 'disconnect_all', lambda *_: None)
    monkeypatch.setattr(mw_bulk, 'release', lambda *_: None)
    return owner, worker


def finish(owner, worker):
    owner._bulk_approval_ready(worker, 'held-batch', 'resume', None, 4, {'id': 'held-batch'}, None)
    assert owner._bulk_approval_worker is None


@pytest.mark.parametrize('empty', [True, False], ids=['none-owner', 'live-owner'])
@pytest.mark.parametrize('transition', ['introduced', 'removed'])
def test_scheduler_absence_cannot_hide_an_owner_change_during_approval(monkeypatch, transition, empty):
    scheduler = None if empty else SimpleNamespace(_stop=False)
    owner, worker = approval_owner(monkeypatch, scheduler if transition == 'removed' else _ABSENT)
    if transition == 'introduced':
        owner.during_approval = lambda: setattr(owner, 'sched', scheduler)
    else:
        owner.during_approval = lambda: delattr(owner, 'sched')
    finish(owner, worker)
    assert owner.dispatched == []
