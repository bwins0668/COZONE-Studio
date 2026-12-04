"""cozone.db_module 门面包（B8）的契约测试。

覆盖：① 已存在别名的 import 等价性（门面别名 is 真实模块；JavdbApiClient 可经门面取到）
② 并行在建别名（B1/B2/B4/B5）落地前软失败——AttributeError 带目标路径与批次提示，
落地后自动变为等价 re-export ③ PEP 562 懒加载：import 门面不触发 requests 导入
（javdb_api.py:27 顶层 import requests），按别名逐个加载 ④ __all__/dir()/MODULE_MAP/
README 模块地图对账。
"""

from __future__ import annotations

import importlib
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

import cozone.db_module as db_module

ROOT = Path(__file__).resolve().parents[1]

#: 当前已存在的别名 → 真实模块（B8 落地时点）。
EXISTING_ALIASES = {
    "db_gateway": "cozone.core.javdb_api",
    "db_models": "cozone.core.javdb_models",
    "db_transport": "cozone.core.javdb_transport",
    "db_session": "cozone.core.javdb_session",
    "db_workspace": "cozone.gui.studio.javdb_workspace",
}

#: 并行在建别名 → 真实模块（B1/B2/B4/B5；落地前软失败，落地后等价）。
IN_FLIGHT_ALIASES = {
    "db_credentials": "cozone.core.db_credentials",
    "db_login_dialog": "cozone.gui.studio.javdb_login_dialog",
    "db_portal": "cozone.gui.studio.db_portal",
    "db_detail_page": "cozone.gui.studio.db_detail_page",
}

#: 并行在建批次标签（软失败提示里必须带）。
BATCHES = {
    "db_credentials": "B2",
    "db_login_dialog": "B4",
    "db_portal": "B1",
    "db_detail_page": "B5",
}


def _run_child(code: str) -> subprocess.CompletedProcess:
    """子解释器里跑探针（冷启动纯度必须在干净进程里验证）。"""
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_module_map_is_the_declared_surface() -> None:
    assert db_module.MODULE_MAP == {**EXISTING_ALIASES, **IN_FLIGHT_ALIASES}


def test_all_exports_sorted_and_complete() -> None:
    assert db_module.__all__ == sorted(db_module.MODULE_MAP)


def test_dir_lists_every_alias() -> None:
    listing = dir(db_module)
    assert isinstance(listing, list)
    assert listing == sorted(listing)
    for alias in db_module.__all__:
        assert alias in listing


def test_from_import_gateway_is_core_javdb_api() -> None:
    from cozone.core import javdb_api
    from cozone.db_module import db_gateway

    assert db_gateway is javdb_api


@pytest.mark.parametrize("alias", sorted(EXISTING_ALIASES))
def test_existing_alias_reexports_real_module(alias: str) -> None:
    target = EXISTING_ALIASES[alias]
    resolved = getattr(db_module, alias)
    assert resolved is importlib.import_module(target)
    # 门面别名是属性 re-export，不得伪造 db_module 子模块条目
    assert f"cozone.db_module.{alias}" not in sys.modules


def test_javdb_api_client_reachable_through_facade() -> None:
    from cozone.core.javdb_api import JavdbApiClient

    assert db_module.db_gateway.JavdbApiClient is JavdbApiClient
    assert isinstance(db_module.db_gateway.JavdbApiClient, type)


def test_resolved_alias_is_cached_on_package() -> None:
    vars(db_module).pop("db_models", None)  # 撤缓存，测试顺序无关
    first = db_module.db_models
    assert vars(db_module).get("db_models") is first
    assert db_module.db_models is first


def test_unknown_attribute_raises_attribute_error() -> None:
    with pytest.raises(AttributeError, match="has no attribute 'not_a_db_alias'"):
        getattr(db_module, "not_a_db_alias")
    assert not hasattr(db_module, "not_a_db_alias")


@pytest.mark.parametrize("alias", sorted(IN_FLIGHT_ALIASES))
def test_in_flight_alias_soft_fails_with_hint_or_reexports(alias: str) -> None:
    target = IN_FLIGHT_ALIASES[alias]
    vars(db_module).pop(alias, None)  # 撤缓存：探测当前磁盘状态，不吃旧结果
    try:
        resolved = getattr(db_module, alias)
    except AttributeError as exc:
        message = str(exc)
        assert target in message, message  # 提示带真实模块路径
        assert BATCHES[alias] in message, message  # 提示带批次标签
        assert "并行" in message, message
        # 只允许「真没落地」走软失败；文件已存在但 import 失败是真实缺陷
        assert importlib.util.find_spec(target) is None
    else:
        # 并行模块已落地：别名自动升级为等价 re-export
        assert resolved is importlib.import_module(target)


def test_importing_facade_stays_cold() -> None:
    proc = _run_child(
        "import sys\n"
        "import cozone.db_module\n"
        "assert 'requests' not in sys.modules, 'facade import pulled requests'\n"
        "assert 'cozone.core.javdb_api' not in sys.modules\n"
        "assert not any(m.startswith('cozone.core.javdb') for m in sys.modules)\n"
        "assert not any(m.startswith('cozone.gui') for m in sys.modules)\n"
        "print('COLD_OK')\n"
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "COLD_OK" in proc.stdout


def test_alias_access_is_lazy_per_module() -> None:
    proc = _run_child(
        "import sys\n"
        "import cozone.db_module as facade\n"
        "assert 'requests' not in sys.modules\n"
        "facade.db_models\n"
        "assert 'requests' not in sys.modules, 'db_models must stay requests-free'\n"
        "facade.db_gateway\n"
        "assert 'requests' in sys.modules, 'javdb_api top-level requests now loads'\n"
        "assert facade.db_gateway is sys.modules['cozone.core.javdb_api']\n"
        "print('LAZY_OK')\n"
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "LAZY_OK" in proc.stdout


def test_readme_module_map_matches_facade() -> None:
    readme = (ROOT / "cozone" / "db_module" / "README.md").read_text(encoding="utf-8")
    for alias, target in db_module.MODULE_MAP.items():
        assert f"`{alias}`" in readme, alias
        assert f"`{target}`" in readme, target
