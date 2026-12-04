"""DB 模块门面包（db_* 别名 → 真实模块的懒 re-export）。

代码层的「DB 模块」统一入口（v0.89 方案 A 第一批，规划见
``research-v089/A10-rename-impact.md``）。本包**不做物理 git mv**：真实实现仍住在
``javdb_*.py`` 等既有文件里，v0.90 起分批物理更名（A10 批 3/4/5）后再收敛本门面。

定位指南：:data:`MODULE_MAP`（别名 → 真实模块）是唯一事实源；人类可读的职责
一行表见同目录 ``README.md``。新 AI 工具找 DB 模块实现时，先查映射表拿真实模块
路径，再直接打开真实模块——门面只是别名，不含实现。

硬边界：
- 懒加载（PEP 562）：本包顶层只 import stdlib ``importlib``。``javdb_api.py:27``
  顶层 ``import requests``，绝不能被 ``import cozone.db_module`` 提前拉起
  （openalex「冷启动纯度」教训同类）；首次访问别名才 import 真实模块并缓存。
- 软失败：并行在建目标（B1/B2/B4/B5，见 :data:`_IN_FLIGHT`）落地前，访问别名
  抛 :class:`AttributeError` 并带目标路径与批次提示；落地后自动生效，调用方零改动。
- 「DB 模块」只是代码层标识：用户可见名称仍是 JavDB，任何 UI 字符串零外显
  「DB模块」；``source_id``/域名白名单/cookie 名等数据契约不动（A10 §2.2）。
"""

from __future__ import annotations

import importlib

#: 别名 → 真实模块全量映射（DB 模块入口的唯一事实源；与 ``__all__`` 同步）。
MODULE_MAP: dict[str, str] = {
    "db_gateway": "cozone.core.javdb_api",
    "db_models": "cozone.core.javdb_models",
    "db_credentials": "cozone.core.db_credentials",
    "db_transport": "cozone.core.javdb_transport",
    "db_session": "cozone.core.javdb_session",
    "db_workspace": "cozone.gui.studio.javdb_workspace",
    "db_login_dialog": "cozone.gui.studio.javdb_login_dialog",
    "db_portal": "cozone.gui.studio.db_portal",
    "db_detail_page": "cozone.gui.studio.db_detail_page",
}

#: 并行在建（v0.89 Wave B）的目标模块批次：落地前 getattr 走软失败。
_IN_FLIGHT: dict[str, str] = {
    "db_credentials": "B2",
    "db_login_dialog": "B4",
    "db_portal": "B1",
    "db_detail_page": "B5",
}

__all__ = [
    "db_credentials",
    "db_detail_page",
    "db_gateway",
    "db_login_dialog",
    "db_models",
    "db_portal",
    "db_session",
    "db_transport",
    "db_workspace",
]


def __getattr__(name: str):
    """PEP 562 懒 re-export：首次访问别名时导入真实模块并缓存到包属性。"""
    target = MODULE_MAP.get(name)
    if target is None:
        raise AttributeError(
            f"module {__name__!r} has no attribute {name!r}; DB 模块别名见 MODULE_MAP: {', '.join(sorted(MODULE_MAP))}"
        )
    try:
        module = importlib.import_module(target)
    except ImportError as exc:
        batch = _IN_FLIGHT.get(name)
        if batch and isinstance(exc, ModuleNotFoundError) and exc.name == target:
            raise AttributeError(
                f"cozone.db_module: DB 模块别名 {name!r} 的目标模块 {target!r} "
                f"尚未落地（并行任务 {batch} 在建；原始错误：{exc}）。目标模块合入后"
                f"本别名自动生效，调用方无需改动；映射表见 "
                f"cozone.db_module.MODULE_MAP。"
            ) from exc
        raise AttributeError(
            f"cozone.db_module: DB 模块别名 {name!r} 的目标模块 {target!r} "
            f"导入失败（原始错误：{exc!r}）。请先修复目标模块本体；本门面只做懒 "
            f"re-export，原始错误保留在 __cause__。"
        ) from exc
    globals()[name] = module  # 缓存：后续访问不再走 __getattr__
    return module


def __dir__() -> list[str]:
    """dir() 列出全部别名（含尚未解析/在建的），供补全与 AI 工具枚举。"""
    return sorted(set(globals()) | set(MODULE_MAP))
