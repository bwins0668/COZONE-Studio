# cozone.db_module — DB 模块门面（v0.89 B8）

> 代码层「DB 模块」的统一入口。**用户可见名称仍是 JavDB**：任何 UI 字符串零外显「DB模块」。
> 方案 A 第一批（门面 re-export + PEP 562 懒加载），**不做物理 git mv**；v0.90 起分批物理更名
> （A10 批 3/4/5），终态收敛本门面。规划全文见 `research-v089/A10-rename-impact.md`。

## 用法

```python
from cozone.db_module import db_gateway   # == from cozone.core import javdb_api
db_gateway.JavdbApiClient                    # 类/函数照常经别名模块取用
```

- **懒加载**：`import cozone.db_module` 只加载本包（顶层仅 stdlib `importlib`），不会拉起
  `requests`/PySide6；首次访问别名才 import 真实模块，并缓存到包属性（后续访问零开销）。
- **软失败**：并行在建目标（下表 B1/B2/B4/B5）落地前，访问别名抛 `AttributeError`，报错带
  目标模块路径与批次提示；目标模块合入后别名自动生效，调用方零改动。
- **唯一事实源**：`cozone.db_module.MODULE_MAP`（别名 → 真实模块）。本 README 是人类可读版，
  改映射必须两处同步（`tests/test_db_module.py` 有对账断言）。

## 模块地图（新 AI 工具定位指南）

| 门面别名 | 真实模块 | 职责（一行） | 状态 |
|---|---|---|---|
| `db_gateway` | `cozone.core.javdb_api` | 官方移动 API 签名客户端（`JavdbApiClient`/`jd_signature`；顶层 `import requests`，靠门面懒加载隔离冷启动） | 已存在 |
| `db_models` | `cozone.core.javdb_models` | 数据模型/页面状态/`JAVDB_CATEGORIES`（纯 stdlib） | 已存在 |
| `db_credentials` | `cozone.core.db_credentials` | 凭据存取 | B2 并行在建（软失败） |
| `db_transport` | `cozone.core.javdb_transport` | 加固 HTTP 传输 + CDN XOR 解混淆 | 已存在 |
| `db_session` | `cozone.core.javdb_session` | RAM-only 会话存储 + DPAPI 导出 | 已存在 |
| `db_workspace` | `cozone.gui.studio.javdb_workspace` | 工作区对话框/控制器/`open_workspace` 入口 | 已存在 |
| `db_login_dialog` | `cozone.gui.studio.javdb_login_dialog` | 账号登录对话框 | B4 并行在建（软失败） |
| `db_portal` | `cozone.gui.studio.db_portal` | DB 门户页 | B1 并行在建（软失败） |
| `db_detail_page` | `cozone.gui.studio.db_detail_page` | DB 详情页 | B5 并行在建（软失败） |

## 新 AI 工具三步定位法

1. **找实现**：查 `MODULE_MAP`（或上表）拿真实模块路径，直接打开真实模块——门面只是别名，不含实现。
2. **新增 DB 子模块**（Wave B 评论/磁力/片单/画廊等）：新文件直接 `db_*.py` 前缀建在对应包，然后在
   `MODULE_MAP` + 本表 + `tests/test_db_module.py` 三处同步登记。
3. **别破坏懒加载**：不要在本包顶层 import 任何 javdb_*/db_* 实现模块（会拉起 requests/PySide6，
   违反冷启动纯度断言）。

## 硬边界（A10 §2.2，更名即破坏）

`source_id="javdb_full"/"javdb_preview"`、域名白名单（`javdb.com`/`jdforrepam.com`）、cookie 名
`_jdb_session`、`_DPAPI_ENTROPY` 值、UI 品牌文本「JavDB」——一律保持不动。

## 测试

`tests/test_db_module.py`：别名/真实模块 import 等价性、在建别名软失败提示、懒加载冷启动纯度
（import 门面不拉 requests）、`__all__`/`dir()`/`MODULE_MAP`/本 README 对账。
