"""Resource-to-existing-queue admission: no editor mutation or fake speed promises."""
import copy
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QMessageBox, QWidget

from cozone.core import bt_policy
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.resource_models import ResourceHit
from cozone.core.settings import Settings, refresh_bt_spec
from cozone.gui import bt_notice
from cozone.gui.bulk_input import link_key
from cozone.gui.mw_resource_search import ResourceSearchMixin
from cozone.gui.resource_admission import admit_prepared
from cozone.gui.resource_download_controller import MAX_DOWNLOAD_HITS, admit_hits
from tests.native_deps import simulate_libtorrent_available

pytestmark = pytest.mark.bt_open


MAGNET = "magnet:?xt=urn:btih:" + "a" * 40


def test_resource_cap_survives_refresh_and_preserves_stricter_bt_cap(tmp_path):
    settings = Settings(out_dir=str(tmp_path), bt_down_kb=0)
    spec = TaskSpec(MAGNET, "bt", "single", str(tmp_path), options=TaskOptions(bt={"resource_down_kb": 256}))
    refresh_bt_spec(spec, settings, probe_root=False)
    assert spec.options.bt["down_kb"] == 256
    assert spec.options.bt["resource_down_kb"] == 256
    assert spec.proxy is None and spec.cookies is None
    settings.bt_down_kb = 32
    refresh_bt_spec(spec, settings, probe_root=False)
    assert spec.options.bt["down_kb"] == 32
    settings.bt_down_kb = 0
    refresh_bt_spec(spec, settings, probe_root=False)
    assert spec.options.bt["down_kb"] == 256
    restored = TaskSpec.from_json(spec.to_json())
    refresh_bt_spec(restored, settings, probe_root=False)
    assert restored.options.bt["resource_down_kb"] == restored.options.bt["down_kb"] == 256


@pytest.mark.parametrize("bad", [True, False, 0, -1, "256", None, 0.5, 1024 * 1024 + 1])
def test_invalid_known_resource_cap_fails_closed_not_unlimited(tmp_path, bad):
    spec = TaskSpec(MAGNET, "bt", "single", str(tmp_path), options=TaskOptions(bt={"resource_down_kb": bad}))
    with pytest.raises(ValueError, match="限速"):
        refresh_bt_spec(spec, Settings(out_dir=str(tmp_path)), probe_root=False)


def test_no_resource_intent_keeps_original_bt_format(tmp_path):
    spec = TaskSpec(MAGNET, "bt", "single", str(tmp_path), options=TaskOptions(bt={}))
    settings = Settings(out_dir=str(tmp_path), bt_down_kb=72)
    refresh_bt_spec(spec, settings, probe_root=False)
    assert "resource_down_kb" not in spec.options.bt
    assert spec.options.bt["down_kb"] == 72
    assert "resource_down_kb" not in spec.to_json()


@pytest.mark.parametrize("bad", [True, 0, -1, "256", None])
def test_worker_rejects_bad_cap_even_without_settings_refresh(tmp_path, monkeypatch, bad):
    from cozone.engines import bt_engine
    from cozone.core.errors import PermanentError

    def no_session_options(_):
        pytest.fail("bad explicit cap reached native session preparation")

    monkeypatch.setattr(bt_engine.bt_session, "options", no_session_options)
    spec = TaskSpec(MAGNET, "bt", "single", str(tmp_path),
                    options=TaskOptions(bt={"resource_down_kb": bad, "down_kb": 0}))
    with pytest.raises(PermanentError, match="限速"):
        bt_engine._Run(spec, SimpleNamespace())
    assert not list(tmp_path.iterdir())


def test_worker_honors_cap_without_gui_refresh_and_does_not_mutate_intent(tmp_path):
    from cozone.engines import bt_engine

    bt = {"resource_down_kb": 256, "down_kb": 0}
    spec = TaskSpec(MAGNET, "bt", "single", str(tmp_path), options=TaskOptions(bt=bt))
    worker = bt_engine._Run(spec, SimpleNamespace())
    assert worker.bt["down_kb"] == 256
    assert spec.options.bt is bt and bt["down_kb"] == 0
    spec.options.bt = {"resource_down_kb": 256, "down_kb": 32}
    assert bt_engine._Run(spec, SimpleNamespace()).bt["down_kb"] == 32


@pytest.fixture(scope="module")
def app(request):
    from tests import qt_helpers

    return qt_helpers.qapp(request)


class FakeScheduler:
    def __init__(self):
        self.created = []
        self.active = {}
        self.intents = []

    def find_active(self, url):
        return self.active.get(link_key(url))

    def admit(self, spec, intent_id=""):
        self.intents.append(intent_id)
        key = link_key(spec.url)
        current = self.active.get(key)
        if current:
            return SimpleNamespace(created=False, task_id=current.id, url=current.spec.url)
        state = SimpleNamespace(id="task-" + str(len(self.created)), spec=copy.deepcopy(spec))
        self.active[key] = state
        self.created.append(state)
        return SimpleNamespace(created=True, task_id=state.id, url=spec.url)

    def readmit_done(self, past, **kwargs):
        return SimpleNamespace(outcome="requeued", task_id=past.id, url=past.spec.url)


class Harness(QWidget, ResourceSearchMixin):
    def __init__(self, tmp_path):
        super().__init__()
        self.s = Settings(out_dir=str(tmp_path), bt_down_kb=0, bt_notice_ack=1)
        self.sched = FakeScheduler()
        self.input = SimpleNamespace(toPlainText=lambda: "do-not-consume-capture-input")
        self.messages = []
        self.workspaces = []

    def notify(self, text, **kwargs):
        self.messages.append(text)

    def set_workspace(self, page):
        self.workspaces.append(page)


@pytest.fixture
def make_owner(app, tmp_path, monkeypatch):
    simulate_libtorrent_available(monkeypatch)
    created = []

    def build():
        owner = Harness(tmp_path)
        created.append(owner)
        return owner

    yield build
    for owner in created:
        owner.deleteLater()
    app.processEvents()


def test_right_click_slow_receipt_uses_atomic_existing_queue_without_input_mutation(make_owner):
    owner = make_owner()
    hit = ResourceHit("fixture", "合法本机夹具", MAGNET)
    assert owner._resource_search_download((hit,), 256) is None
    result = owner._last_resource_admissions
    assert len(result) == 1 and result[0].status == "added" and result[0].task_id == "task-0"
    assert len(owner.sched.created) == 1
    assert owner.sched.intents[0].startswith("resource:")
    spec = owner.sched.created[0].spec
    assert spec.platform == "bt" and spec.kind == "single" and spec.out_dir == owner.s.bt_root()
    assert spec.options.bt["down_kb"] == spec.options.bt["resource_down_kb"] == 256
    assert spec.cookies is None and spec.proxy is None
    assert owner.input.toPlainText() == "do-not-consume-capture-input"
    assert not owner.workspaces and "已加入 1 条资源下载" in owner.messages[-1]

    assert owner._resource_search_download((hit,), 32) is None
    again = owner._last_resource_admissions
    assert len(again) == 1 and again[0].status == "already_queued" and again[0].task_id == "task-0"
    assert "已由其他操作加入队列" in again[0].reason
    assert "沿用原任务" in owner.messages[-1]
    assert owner.sched.created[0].spec.options.bt["down_kb"] == 256
    assert owner.sched.created[0].spec.options.bt["resource_down_kb"] == 256
    assert len(owner.sched.created) == 1
    assert owner.input.toPlainText() == "do-not-consume-capture-input"


def test_bad_or_cancelled_resources_do_not_create_tasks(make_owner, monkeypatch):
    owner = make_owner()
    assert admit_hits(owner.sched, owner.s, ())["status"] == "empty"
    invalid = ResourceHit("fixture", "invalid", "magnet:?xt=not-a-valid-hash")
    owner._resource_search_download((invalid,), 256)
    assert len(owner._last_resource_admissions) == 1
    assert owner._last_resource_admissions[0].status == "refused"
    assert "无有效磁链哈希" in owner._last_resource_admissions[0].reason
    assert not owner.sched.created

    too_many = tuple(
        ResourceHit("fixture", str(i), "magnet:?xt=urn:btih:" + format(i + 1, "040x"))
        for i in range(MAX_DOWNLOAD_HITS + 1)
    )
    over_limit = admit_hits(owner.sched, owner.s, too_many, cap_kib=256)
    assert over_limit["status"] == "refused" and str(MAX_DOWNLOAD_HITS) in over_limit["reason"]
    assert len(over_limit["items"]) == MAX_DOWNLOAD_HITS + 1
    assert all(item["status"] == "refused" for item in over_limit["items"])
    assert not owner.sched.created

    bt_policy.override_bt_enabled(False)
    try:
        closed = admit_hits(owner.sched, owner.s, (ResourceHit("fixture", "closed", MAGNET),), cap_kib=256)
        assert closed["status"] == "refused" and closed["reason"] == bt_policy.BT_REMOVED_MESSAGE
        assert not owner.sched.created
    finally:
        bt_policy.override_bt_enabled(True)

    owner._last_resource_admissions = ()
    owner.s.bt_notice_ack = 0
    monkeypatch.setattr(bt_notice, "ask_notice", lambda _parent, _settings: bt_notice.CANCEL)
    hit = ResourceHit("fixture", "cancel", MAGNET)
    owner._resource_search_download((hit,), 256)
    assert owner._last_resource_admissions == () and not owner.sched.created and not owner.workspaces

    owner.s.bt_notice_ack = 1
    monkeypatch.setattr(QMessageBox, "exec", lambda _box: QMessageBox.No)
    hit_two = ResourceHit("fixture", "cancel-2", "magnet:?xt=urn:btih:" + "b" * 40)
    owner._resource_search_download((hit, hit_two), 256)
    assert owner._last_resource_admissions == () and not owner.sched.created and not owner.workspaces
    assert owner.input.toPlainText() == "do-not-consume-capture-input"

    stale_sched = FakeScheduler()
    stale_sched.readmit_done = lambda past, **kwargs: SimpleNamespace(
        outcome="stale", task_id=past.id, url=past.spec.url
    )
    stale_spec = TaskSpec(MAGNET, "bt", "single", owner.s.out_dir, options=TaskOptions(bt={}))
    status, reason, _ = admit_prepared(stale_sched, stale_spec, past=SimpleNamespace(id="past-0", spec=stale_spec))
    assert status == "cancelled" and "未加入" in reason and not stale_sched.created


def test_resource_duplicate_selection_is_admitted_once(make_owner, monkeypatch):
    owner = make_owner()
    prompts = []

    def confirm_yes(box):
        prompts.append((box.windowTitle(), box.text(), box.informativeText(), box.defaultButton().text()))
        return QMessageBox.Yes

    monkeypatch.setattr(QMessageBox, "exec", confirm_yes)
    one = ResourceHit("one", "a", MAGNET)
    two = ResourceHit("two", "b", MAGNET)
    owner._resource_search_download((one, two), 0)
    result = owner._last_resource_admissions
    assert len(prompts) == 1 and "将 2 条磁链" in prompts[0][1] and "不限速" in prompts[0][2]
    assert len(result) == len(owner.sched.created) == 1
    assert result[0].status == "added" and result[0].key == one.key
    assert "resource_down_kb" not in owner.sched.created[0].spec.options.bt
    assert owner.sched.created[0].spec.options.bt["down_kb"] == 0
    assert owner.input.toPlainText() == "do-not-consume-capture-input"

    merged_sched = FakeScheduler()
    summary = admit_hits(merged_sched, owner.s, (one, two), cap_kib=0, report_merged=True)
    assert summary["status"] == "ok" and summary["added"] == 1 and len(merged_sched.created) == 1
    assert [row["status"] for row in summary["items"]] == ["added", "merged"]
    assert summary["items"][1]["task_id"] == summary["items"][0]["task_id"] == "task-0"


def test_resource_duplicate_selection_preserves_later_connection_endpoints(make_owner, monkeypatch):
    from cozone.core.torrent_meta import parse_magnet

    owner = make_owner()
    monkeypatch.setattr(QMessageBox, "exec", lambda _box: QMessageBox.Yes)
    bare = ResourceHit("bare", "first", MAGNET + "&dn=first&so=1")
    rich = ResourceHit(
        "rich",
        "second",
        MAGNET
        + "&dn=other&so=2"
        + "&tr=http%3A%2F%2F127.0.0.1%3A48111%2Fannounce"
        + "&ws=http%3A%2F%2F127.0.0.1%3A48112%2Fcontent"
        + "&x.pe=127.0.0.1%3A48113",
    )
    owner._resource_search_download((bare, rich), 256)
    receipts = owner._last_resource_admissions
    assert len(receipts) == len(owner.sched.created) == 1 and receipts[0].status == "added"
    parsed = parse_magnet(owner.sched.created[0].spec.url)
    assert parsed.trackers == ["http://127.0.0.1:48111/announce"]
    assert parsed.web_seeds == ["http://127.0.0.1:48112/content"]
    assert parsed.peers == ["127.0.0.1:48113"]
    assert parsed.name == "first" and parsed.select_only == [1]
    assert owner.input.toPlainText() == "do-not-consume-capture-input"

    direct_sched = FakeScheduler()
    summary = admit_hits(direct_sched, owner.s, (bare, rich), cap_kib=256)
    assert summary["merged"] == 1 and len(direct_sched.created) == 1


def test_shared_admission_preserves_explicit_capture_editor_identity(tmp_path):
    scheduler = FakeScheduler()
    spec = TaskSpec(MAGNET, "bt", "single", str(tmp_path), options=TaskOptions(bt={}))
    scheduler.admit(spec)
    status, _, _ = admit_prepared(scheduler, spec, editor_key="a-different-page")
    assert status == "busy_other_page"
    past = SimpleNamespace(id="past", spec=spec)
    assert admit_prepared(scheduler, spec, past=past)[0] == "requeued"


def test_bulk_resource_template_is_frozen_and_does_not_borrow_editor(make_owner, monkeypatch):
    owner = make_owner()
    owner.s.proxy = "http://127.0.0.1:7890"
    owner.s.cookies_from_browser = "edge"
    owner.s.speed_limit_kb = 512
    settings_before = copy.deepcopy(owner.s.__dict__)
    owner._open_bulk = lambda: pytest.fail("v0.44+ resource controller admits directly without bulk dialog")
    owner._bulk_defaults = lambda: pytest.fail("v0.44+ resource controller never borrows editor bulk defaults")

    prompts = []

    def confirm_batch(box):
        prompts.append((box.text(), box.informativeText(), box.defaultButton() == box.button(QMessageBox.No)))
        return QMessageBox.Yes

    monkeypatch.setattr(QMessageBox, "exec", confirm_batch)
    hits = tuple(ResourceHit("fixture", str(i), "magnet:?xt=urn:btih:" + format(i + 1, "040x")) for i in range(33))
    owner._resource_search_download(hits, 128)
    receipts = owner._last_resource_admissions
    assert len(prompts) == 1 and "33 条磁链" in prompts[0][0] and "128 KiB/s" in prompts[0][1] and prompts[0][2]
    assert len(receipts) == len(owner.sched.created) == 33
    assert all(row.status == "added" for row in receipts)
    assert len(set(owner.sched.intents)) == 1 and owner.sched.intents[0].startswith("resource:")
    assert owner.s.__dict__ == settings_before
    for entry in owner.sched.created:
        spec = entry.spec
        assert spec.platform == "bt" and spec.kind == "single"
        assert spec.proxy is None and spec.cookies is None
        assert spec.options.speed_limit_kb == 0
        assert spec.options.bt["resource_down_kb"] == spec.options.bt["down_kb"] == 128

    owner.sched.created[0].spec.options.bt["resource_down_kb"] = 999
    assert owner.sched.created[1].spec.options.bt["resource_down_kb"] == 128
    assert owner.s.bt_down_kb == 0
    assert owner.input.toPlainText() == "do-not-consume-capture-input"
    assert not owner.workspaces
