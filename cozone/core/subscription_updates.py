"""Runtime-only subscription intentions and receipts. No settings, credentials, filesystem or Qt."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import uuid


def _choices(member):
    return (member.images, member.videos, member.max_height, member.max_items, member.captions,
            bool(member.name_auto), member.name if member.name_auto else '')


@dataclass(frozen=True)
class SubscriptionRef:
    store: object = field(compare=False, repr=False)
    member: object = field(compare=False, repr=False)
    key: str
    url: str
    choices: tuple

    @classmethod
    def capture(cls, store, member):
        return cls(store, member, member.key, member.url, _choices(member))

    def is_member(self, store, members=None):
        if store is not self.store or self.member.url != self.url or self.member.key != self.key:
            return False
        if members is not None:
            return members.get(id(self.member)) is self.member
        return any(member is self.member for member in store.items)

    def matches(self, store, members=None):
        return self.is_member(store, members) and _choices(self.member) == self.choices


@dataclass(frozen=True)
class DownloadIntent:
    images: bool
    videos: bool
    max_items: int | None
    captions: bool

    @classmethod
    def from_options(cls, options):
        return cls(bool(options.images), bool(options.videos), options.max_items, bool(options.captions))

    def apply(self, options):
        return replace(options, images=self.images, videos=self.videos, max_items=self.max_items,
                       captions=self.captions)

    def describe(self):
        media = '图片和视频' if self.images and self.videos else '仅图片' if self.images else '仅视频'
        count = f'最多 {self.max_items} 条' if self.max_items is not None else '全部作品'
        return f'{media} · {count} · ' + ('保存文案' if self.captions else '不保存文案')


@dataclass(frozen=True)
class UpdateTarget:
    token: str
    ref: SubscriptionRef
    name: str
    content: DownloadIntent

    @classmethod
    def capture(cls, store, member, options):
        return cls(uuid.uuid4().hex, SubscriptionRef.capture(store, member), member.name or member.ident or member.url,
                   DownloadIntent.from_options(options))


@dataclass(frozen=True)
class UpdateIntent:
    operation_id: str
    source_label: str
    auto: bool
    mark_new: bool
    tray: bool
    skip_paused: bool
    targets: tuple[UpdateTarget, ...]


@dataclass(frozen=True)
class UpdateOutcome:
    state: str = 'planned'
    reason: str = '提交时会复核成员、重复任务及原入口适用的等待条件。'
    task_id: str = ''


LABELS = {
    'planned': '待提交', 'needs_route': '提交后准备站点', 'preparing': '正在准备站点',
    'queued': '已加入任务', 'duplicate': '已在队列', 'preparing_other': '未加入：已有检查',
    'paused': '已暂停', 'backoff': '暂缓重试', 'held': '等待登录/验证', 'gated': '等待通知选择',
    'unsupported': '暂不支持', 'changed': '原订阅已变化', 'readonly': '订阅只读',
    'cancelled': '已停止等待', 'error': '检查未完成',
}


class UpdateOperation:
    """GUI-thread-owned state around an immutable intent; never serialize owner references."""
    def __init__(self, intent, *, preview=False):
        self.intent = intent
        self.phase = 'preview' if preview else 'complete'
        self.outcomes = {target.token: UpdateOutcome() for target in intent.targets}

    @property
    def operation_id(self):
        return self.intent.operation_id

    def target(self, token):
        return next((target for target in self.intent.targets if target.token == token), None)

    def set(self, token, state, reason='', task_id=''):
        if token not in self.outcomes:
            raise KeyError('row does not belong to this operation')
        self.outcomes[token] = UpdateOutcome(state, reason, task_id)

    def finish(self):
        if self.phase not in ('preview', 'cancelled'):
            self.phase = 'preparing' if any(o.state == 'preparing' for o in self.outcomes.values()) else 'complete'

    def view(self, store, *, persistence_message='', can_retry_save=False, task_exists=lambda _id: False):
        members = {id(member): member for member in store.items}
        rows, submittable = [], False
        readonly = bool(getattr(store, 'read_only', False))
        for target in self.intent.targets:
            outcome = self.outcomes[target.token]
            if self.phase == 'preview':
                if readonly:
                    outcome = UpdateOutcome('readonly', '订阅文件只读，未创建更新任务；解除占用并重新打开后再试。')
                elif not target.ref.matches(store, members):
                    outcome = UpdateOutcome('changed', '原成员或下载选择已经变化，请重新检查。')
                submittable |= outcome.state in ('planned', 'needs_route')
            rows.append(dict(token=target.token, name=target.name, url=target.ref.url,
                             content=target.content.describe(), state_label=LABELS[outcome.state],
                             reason=outcome.reason, task_id=outcome.task_id,
                             can_open_task=bool(outcome.task_id and task_exists(outcome.task_id))))
        return dict(operation_id=self.operation_id, source_label=self.intent.source_label, phase=self.phase,
                    rows=tuple(rows), can_submit=self.phase == 'preview' and submittable,
                    persistence_message=persistence_message, can_retry_save=can_retry_save)
