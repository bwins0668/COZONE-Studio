# OmniGrab v0.63.0 Studio 7.0 · P6 验收记录

## Studio 回归和历史用例

`LightboxOverlay` 补齐 `QSizePolicy` 导入，并允许文件信息在长文件名下收缩，让底栏按钮在 1280×820 中保持完整。

| 验证 | 结果 |
| --- | --- |
| `test_v026_workspace_shell.py`，用 `F:\og-venv\Scripts\python.exe` 单独运行 | 13 通过 |
| `test_studio_ui.py`、`test_studio_list_multiselect_delete.py`、`test_discover_expansion.py`，同一项目虚拟环境 | 24 通过 |
| 原有 `test_v05*` / `test_v06*` Studio 回归 | 119 通过 |
| `test_v067_studio70.py` | 新增 15 例，覆盖模态窗、密码切换、统一标识、四源计数、工具状态与搜索空态、向导持久化、胶囊暂停和双主题 Lightbox 几何 |
| `test_v068_studio70_baseline.py` 与 BT 设置路径回归 | 新增 3 例，覆盖历史平台兼容边界与设置路径为目录时的处理 |

- 平台列表先验证「我使用的平台」范围，再逐表检查注册表的完整平台、登录、探测能力与合计行数。保留了隐藏行设置的持久化断言。
- 资料库将 `PAGE=1` 下的手动翻页和可见视口未填满时的自动补页分别断言。原有日期、来源筛选和排序仍在同一用例中验证。
- 批量窗口把回执入口移入说明行并允许说明换行，顶栏控件在 1000×480 内完整可见。
- v0.14 和 v0.16 原生历史升级回退分别通过 4 项和 5 项。旧版从 Git 读取，BT 在回环网络中实际传输，检查文件选择、落盘位置、续传字节和内容哈希。

## Windows 真字体截图

使用原生 Windows Qt 平台，`QT_QPA_FONTDIR=C:\Windows\Fonts` 和 Windows 175% 显示缩放。系统首选字体为 Segoe UI Variable Text 9.5 pt，检查了中文渲染和 Microsoft YaHei UI 可用性。逐张检查了深浅主题共 28 张 PNG，另检查批量窗口 2 张、资料库整理 8 张截图。

确认、密码隐藏和显示、告警、资源二维码、Cookie/令牌登录、Lightbox、四源齐搜、工具链和搜索空态、首启卡片、悬浮胶囊运行与暂停状态都在截图中。1280×820 的 Lightbox 底栏测得外部打开按钮宽度 117，与其建议宽度相同，且不与相邻控件重叠。四源齐搜使用本地确定性结果验证四个标签，各显示 1 条。

[截图索引](../../scratch/studio70/visual_acceptance.md) · [几何与字体数据](../../scratch/studio70/visuals/checks.json) · [批量窗口截图](../../scratch/p6-historic-visual) · [整理窗口截图](../../scratch/studio70/library-visual-final)

## 完整离线基线

完整验证采用独立的 `F:\og-studio70-validation312\Scripts\python.exe`（Python 3.12.14）。测试环境本地包含构建的 17 项锁定依赖和 pytest，原生组件来自该环境自身路径。运行器逐文件启动 pytest，工作区 Shell 保持独立，Windows 流程和计时用例全局串行。日志保留每个用例结果、清单以及运行前后的源码哈希和依赖版本。早期诊断保留在 `scratch/studio70/final-functional` 和 `scratch/studio70/final-timing`，最终基线以新一轮完整运行结果为准。

| 阶段 | 收集 | 通过 | 跳过 | 失败 |
| --- | ---: | ---: | ---: | ---: |
| 功能（518 个模块） | 11,072 | 10,999 | 73 | 0 |
| 串行（110 个模块） | 1,315 | 1,307 | 8 | 0 |
| 合计 | 12,387 | 12,306 | 81 | 0 |

两阶段用例清单无重叠，合起来覆盖完整离线清单。两阶段的源码哈希和 17 项依赖版本在运行前后相同。Ruff 和 Python 编译检查均通过。

[功能阶段结果](../../scratch/studio70/release-functional-final/result.json) · [串行阶段结果](../../scratch/studio70/release-timing-final/result.json)

## 构建与本机交付

构建命令为 `build.ps1 -Full -NoZip -SkipDependencies`，构建环境为 `F:\og-build-venv312`。运行时自检覆盖 WebEngine 和 YouTube JS。公共 `--selfcheck` 的 `built_in_bt_download` 字段沿用旧契约。内置 BT 的包内文件验证由构建单独执行，实际传输由回环回归验证。

| 项目 | 实测结果 |
| --- | --- |
| 完整构建 | 退出码 0，`F:\og-build\v0.63.0\dist-full\OmniGrab`，192 个文件 |
| 构建目录自检 | 退出码 0，版本 `0.63.0`、`full`、Qt WebEngine 和 FFmpeg 可用 |
| 构建原生探针 | YouTube JS 退出码 0，Deno 2.9.8 与 yt-dlp-ejs 0.8.0，内置 BT 文件及模块检查通过 |
| 完整包冒烟 | 7 项通过，包括 GUI 启动与退出、批量队列 SQLite 完整性、DLL 来源、JS 探针及求解器 |
| 部署 | `C:\Users\lvgua\AppData\Local\Programs\OmniGrab-v0.63.0\OmniGrab\OmniGrab.exe`，逐文件 SHA-256 与构建一致，部署位置 `--selfcheck` 退出码 0 |
| 便携 ZIP | `C:\Users\lvgua\Desktop\OmniGrab 便携测试包\v0.63.0\OmniGrab-win64-v0.63.0.zip`，265,329,545 字节，192 个 ZIP 条目，CRC 通过 |
| ZIP SHA-256 | `b1b9a58f6e7ad20da449ce456e9bca96e98cb55cd5b69b9e5b0d071e4a76c6a2` |
| 桌面快捷方式 | `OmniGrab 最新版.lnk`、`OmniGrab v0.63.0.lnk` 已读回并核对目标与工作目录 |

封装冒烟首次运行揭示两个过时断言。构建使用的 Python 将 OpenSSL DLL 命名为 `*-x64.dll`，复验逐一核对构建解释器原件的 SHA-256。Studio 初始化 `bulk_queue.sqlite3`，复验使用该文件并检查 SQLite 完整性及所需表。两次测试之间只有封装冒烟测试源码发生变化，产品与构建输入哈希保持不变。

[构建日志](../../scratch/studio70/build.log) · [封装冒烟复验](../../scratch/studio70/frozen-full-smoke-retest.log) · [部署自检](../../scratch/studio70/deployed-selfcheck.json) · [交付清单](../../scratch/studio70/delivery-result.json) · [快捷方式读回](../../scratch/studio70/shortcuts.json)
