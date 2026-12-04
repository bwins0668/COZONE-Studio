# v0.66.0 · Studio 9.0 全盘审计与本地交付记录

- **分支 / 提交**：`feat/studio-9.0`；本轮审计修复提交见 `git log -1`（基于 `27d1dce2` Studio 9.0 P1–P10）。
- **版本**：0.66.0。唯一版本源 `omnigrab/__init__.py`；`OmniGrab.spec`、`build.ps1`、`ship.ps1`、`deliver.ps1` 均从该处读取。
- **审计方式**：4 个只读审计代理（静态/版本一致性、Studio 9.0 新代码、打包交付、核心引擎与来源）并行取证；主代理汇总后按文件边界拆给 6 个互不重叠的修复代理，主代理负责集成、复核、构建、交付与读回。
- **验证环境重建**：工作区搬迁后原 `venv-test` 只剩 `.dist-info`（包文件缺失，`-m pytest` 直接报无 `__main__`）。按 `requirements-dev.txt` + `requirements.lock.txt` + `requirements.native.lock.txt` 新建 `%LOCALAPPDATA%\Temp\og\venv`；`build.ps1 -SkipDependencies` 的 17 项锁定版本校验通过，构建与测试统一使用该环境。

## 一、审计发现与修复（按严重度）

| # | 级别 | 位置 | 问题 | 处置 |
|---|---|---|---|---|
| 1 | P1 | `gui/cnhifi_login_dialog.py` | 关闭/Esc 走 `reject`，不触发 `closeEvent`；运行中的 QThread 被销毁可致进程 abort | 统一 `shutdown()`（取消+释放两个 worker），`reject/accept/closeEvent` 全部接入；补回归测试 |
| 2 | P1 | `core/site_session_base.py` | 所谓 DPAPI 依赖不存在的 `cookies._dpapi_protect`，实际恒明文落盘 | 改用 `proxy_secrets.DPAPISecrets` 严格模式（失败抛错、无明文回退）+ `private_write`；冷却/日计数并入加密 payload |
| 3 | P1 | `core/lan_remote.py` | 搜索结果/任务标题以 `innerHTML` 拼接不可信文本；页面自动填入 URL 里的 PIN → 存储型 XSS 可读 PIN 调 API | 全部改 `createElement + textContent`，加 CSP/nosniff/no-referrer/no-store；补注入测试 |
| 4 | P1 | `core/automation_rules.py` | Webhook 校验 `raise` 被同一 `except` 吞掉、无回环限制、请求自动跟随重定向 | 仅允许回环（字面量或全部解析地址）、禁止重定向；补地址矩阵测试 |
| 5 | P1 | `core/cnhifi_account.py` | 串行限速为实例级，可被并发实例突破“全局 1 并发 + ≥2.5s” | 锁与时间戳提升为进程级；补跨实例节奏/串行测试 |
| 6 | P2 | `core/cnhifi_account.py` | `login()` 无条件清冷却，可绕过 30 分钟熔断；未登录 reset 不落盘导致冷却“复活” | 冷却期内登录拒绝 + 显式 `reset_risk_cooldown()` 且无条件持久化；补测试 |
| 7 | P2 | `core/cnhifi_account.py` | 登录成功后写盘失败 → UI 报登录失败且缓存不失效；旧实例可覆盖新登录 | 写盘失败降级为“本次会话有效”并 invalidate；文件级写锁 + 磁盘身份一致性校验 |
| 8 | P2 | `core/automation_rules.py` | 解压密码库明文落盘（Windows 无 ACL 保护）；损坏库会被新条目覆盖 | DPAPI 信封加密（旧明文可读并迁移）、损坏保留 `.bad` 拒绝覆盖、`remember/remove` 返回保存结果、候选分数阈值 + 16 条上限 |
| 9 | P2 | `core/lan_remote.py` | 6 位 PIN 无失败限速，可枚举 | 按 IP 失败计数 + 指数退避（30s→600s），锁定返回 429 且不泄露 PIN 正误 |
| 10 | P2 | `core/netdisk_source_health.py` | 6 线程并发写 dict、共享 tmp、GUI 迭代时可能 `RuntimeError`；损坏字段直接抛 `ValueError` | RLock + 原子写 + 字段清洗/钳制 + 快照迭代；补并发/损坏测试 |
| 11 | P2 | `core/netdisk_search_adapters.py` | 只校验首跳 URL，随后自动跟随重定向 → 可 302 到内网/回环 | 手动逐跳校验（限 5 跳、限协议、跨主机丢 Authorization）；补 SSRF 测试 |
| 12 | P2 | `core/diagnostics.py` / `page_control_center.py` | 程序日志整文件读入无上限；固定 `.tmp` 名、失败不清理；GUI 线程同步构建 | 单文件 8MB 尾部截断；唯一 tmp + 原子占名 + try/finally；改 FnWorker 后台构建 |
| 13 | P2 | `core/archive_extract.py` | 7z 预检不拒绝符号链接；失败密码尝试留半成品 | 预检拒绝 `Attributes=l`/符号链接；失败清理本次创建物；候选密码 32 条上限 |
| 14 | P2 | `gui/collection_table_model.py` | 列读取字段与 `CatalogItem` 不匹配、`set_cover` 不通知视图（且模块未接入生产） | 按真实字段映射 + `dataChanged`；文件头注明“v0.67 接入”的底座定位，发布说明同步澄清 |
| 15 | P2 | `gui/studio/motion.py` | 抓取预算只看旧页且 28ms、新页快照会改页面尺寸 | 两次 grab 分别 14ms 预算、超限/超高退化为纯淡出、不再 resize；补分支测试 |
| 16 | P2 | `gui/studio/page_discover.py` | 异步搜索失败不会写错误状态，代理提示永不出现 | 失败先暂存、`search_finished` 依据 controller 状态收口；错误角标/重试/代理提示联动；补测试 |
| 17 | P2 | `gui/studio/mini_pill.py` | 仅凭标题非空即显示“正在播放”；hover 分支匹配旧文案成死代码 | 显式 playing 状态机（下载>播放>空闲），暂停/停止清态，删除死分支 |
| 18 | P2 | `gui/studio/theme.py` | SVG 临时文件被清理后 QSS 仍引用失效路径 | 复用前 stat 校验，失效则重建缓存 |
| 19 | P2 | `build.ps1` / 交付链路 | 外测文档让用户双击 `Start-OmniGrab-Test.cmd`，但该文件从未进包；无便携包/SHA256/测试说明生成脚本 | 构建强制装入启动器与版本化外测说明（缺则失败）；新增 `deliver.ps1` 生成四件套 + 安装 + 双快捷方式读回；`ship.ps1` 改为干净归档 Full+Lite 构建后交给 deliver |
| 20 | P2 | `ship.ps1` / `check.ps1` | 默认 venv 指向已损坏的 `venv-test`；快捷方式只建不读回、无“最新版”链接 | `ship.ps1`/`check.ps1` 改用构建 venv（check 还验证工具与 `-Workers`、隔离 pycache）；快捷方式创建后逐项读回断言 |
| 21 | P3 | `engines/dy_abogus.py` | `__main__` 自测打印 msToken 前缀 | 只打印长度/布尔 |
| 22 | P3 | `gui/studio/omnibar.py` | 无样式无引用的死控件 `_util_sep` | 删除 |
| 23 | P3 | `omnigrab/__main__.py` | 无 `--version`，未知参数会启动 GUI 并初始化真实配置目录 | 新增 `--version`（不初始化 Qt、不写用户目录） |
| 24 | P3 | tests/tools | 6 个测试与 1 个基准脚本硬编码本机 `venv-test` 解释器并 `assert` 存在 | 统一 `tests/og_workflow_python.py`（`OG_TEST_PYTHON` → 当前解释器 → 明确 skip） |
| 25 | P3 | 文档/元数据 | README 仍写 v0.63.0；无 v0.66 笔记与外测说明；EXE 版本资源与 `THIRD_PARTY_NOTICES` 缺 Mihomo | 全部补齐；`NOTICE` 要求的 GPL 源码附件纳入便携包并校验 SHA-256 |

## 二、验证记录

### 静态与测试
- `ruff check --config ruff.toml --no-cache omnigrab tests run_omnigrab.py`：**All checks passed**。
- 定向回归 A（cnhifi / studio90 / 安全加固 / 诊断 / 来源 / 自动化 / 局域网 / 链接智能 / v060–v065 界面 / 主题 / CLI）：**175 passed in 34.02s**。
- 定向回归 B（v026–v029 工作流、v014 复核、main help）：**56 passed, 5 skipped in 171.19s**（5 个 skip 为 v028 既有标记）。
- 全量离线套件（`pytest tests`）：本机并行运行多次在末段（约 80% 之后）出现失败项与长暂停；末段失败尚未定位、完整汇总未取得。按用户当面指示跳过该轮全量验证，本轮交付以 ruff + 定向回归 + 构建自检 + 打包产物冒烟为准，全量末段失败列为待跟进项。

### 构建（`build.ps1 -SkipDependencies`，两变体）
- 完整版：文件夹 605 MB / 196 文件；`--selfcheck` 报告 version 0.66.0 / variant full / webengine true / multimedia ffmpeg / media_types 7 类 / 聚合契约通过；`--native-probe js` ok；内置 BT 传输存在；ZIP **265,299,660 字节，SHA-256 `9d128df48a599c644da18eae4ef1133525efd88180366040421fca62095308fe`**。
- 精简版：文件夹 343 MB / 155 文件；`--selfcheck` variant lite / webengine false、其余契约同上；`--native-probe js` ok；内置 BT 文件与 PYZ 均不存在；ZIP **151,506,244 字节，SHA-256 `5e5ac07b0c0b83bb60c9be908c3793ec9e3cf76e3183a950063d82b3c59dc00d`**。
- 两个包内均含 `Start-OmniGrab-Test.cmd` 与 `外测说明.md`（构建缺任一项会直接失败）。
- 构建告警仅既有可选依赖：`urllib3.contrib.emscripten` 需浏览器 `js`、`curl_cffi` 未安装；不影响运行。

### 交付
- 便携测试包：`C:\Users\lvgua\OneDrive\Desktop\OmniGrab 便携测试包\v0.66.0\`，含完整版/精简版 ZIP、`OmniGrab-native-sources-v0.26.0.zip`（GPL 源码附件，SHA-256 读回匹配 NOTICE）、`SHA256SUMS.txt`、`测试说明.txt`、`外测说明.md`、`交付回执.json`。
- 安装：`%LOCALAPPDATA%\Programs\OmniGrab-v0.66.0\OmniGrab`（完整版，自检通过）。
- 桌面快捷方式（独立读回）：`OmniGrab v0.66.0.lnk` 与 `OmniGrab 最新版.lnk`，Target 均为已安装 `OmniGrab.exe`、WorkingDirectory 为其目录、Arguments 为空、图标指向同文件。
- 打包产物 GUI 冒烟：从安装副本以 `--test-profile`（offscreen）启动，运行 18 秒后 `--test-profile --quit` 信号送达，进程退出码 0，并生成隔离配置目录 `%LOCALAPPDATA%\OmniGrab-Test\v0.66.0-b48ea97bd735`（未触碰日常 `%APPDATA%\OmniGrab`）。

### 证据文件
- `docs/progress/evidence/v066-build-receipt.json`（自检/探针原始 JSON、ZIP 大小与 SHA-256）
- `docs/progress/evidence/v066-portable-delivery.json`（便携包与快捷方式读回回执）
- `docs/progress/evidence/v066-SHA256SUMS.txt`

## 三、已知边界与未完成（如实记录）

1. `CollectionTableModel` 与 `SiteAccountSessionBase` 是 v0.67 预留底座：已完成单元级验证与缺陷修复，但**未接入**现有音乐/电子书工作台与 CNHiFi/Z-Library；发布说明已按事实措辞。
2. P8/P9 计划中的嗅探雷达侧栏、局域网遥控 2.0 等扩展项不在本版范围。
3. `tests/tools/behaviour_diff.py` 的 `RELEASE_REF` 仍为 v0.17 历史基线，门禁只覆盖历史驱动；本轮未重定基线。
4. 自定义代理 URL 中的口令仍按既有设计明文存于 `settings.json`（本次未改存储格式，避免影响既有配置兼容）。
5. 7z 解压密码仍短暂出现在子进程命令行（已用 32 候选上限缩小窗口）；Webhook/网盘 SSRF 校验未做连接层 IP 固定（DNS rebinding TOCTOU 为已知残余风险，回环限定已大幅缩小面）。
6. 本机并行全量套件曾出现 GUI 相关用例被系统级长暂停（faulthandler 180s dump，非断言失败）；定向与串行套件均稳定通过。`check.ps1` 已提供 `-Workers` 便于在慢机/同步盘上降并行度。
7. 旧版程序无法读取新版 DPAPI 加密的密码库条目（新版可读并迁移旧明文）。
