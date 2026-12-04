"""Immutable, process-local observations of fixed-scope bulk controls (no persisted schema)."""
from __future__ import annotations

from dataclasses import dataclass


class ControlStaleError(ValueError):
    """The runtime request no longer owns the durable operation; retrying cannot restore ownership."""


@dataclass(frozen=True)
class BatchControlIntent:
    operation_id: str
    session_epoch: str
    store_generation: int
    batch_id: str
    action: str
    platform: str | None = None
    media_selection: tuple[bool, bool] | tuple[bool, bool, bool, bool] | None = None

    def __post_init__(self):
        if not all(isinstance(v, str) and v for v in
                   (self.operation_id, self.session_epoch, self.batch_id)):
            raise ValueError('操作身份和批次不能为空')
        if any(len(v) > 128 for v in (self.operation_id, self.session_epoch, self.batch_id)):
            raise ValueError('操作身份过长')
        if type(self.store_generation) is not int or self.store_generation < 0:
            raise ValueError('队列代次无效')
        if self.action not in ('hold_user', 'continue_user', 'retry'):
            raise ValueError('未知批次控制')
        if self.platform is not None and (not isinstance(self.platform, str) or not self.platform):
            raise ValueError('平台范围无效')
        if self.platform is not None and len(self.platform) > 253:
            raise ValueError('平台范围过长')
        if self.action != 'retry' and self.platform is None:
            raise ValueError('请选择本批的平台')
        if self.media_selection is not None and (type(self.media_selection) is not tuple
                or len(self.media_selection) not in (2, 4) or any(type(v) is not bool for v in self.media_selection)):
            raise ValueError('媒体选择无效')


@dataclass(frozen=True)
class BatchOperation:
    intent: BatchControlIntent
    outcome: str
    phase: str
    done: int = 0
    total: int = 0
    reason: str = ''
    batch_name: str = ''

    @property
    def finished(self) -> bool:
        return self.phase in ('completed', 'stopped')
