# v0.26.2：移除内置 BT，仅资源与磁链搜索

用户最新指令：内置 BT 实际使用仍无法下载，移除该功能，资源板块只保留资源搜索、磁链搜索，并扩大来源；原有来源保留。这替代继续修复 BT 的旧目标。普通网页和视频下载继续保留，不推进历史大版本路线。

## 本轮范围

- 资源工作台保留搜索、筛选、排序、收藏、详情、磁链补全、复制及导出；移除下载、限速、任务准入、磁力转种子和 BT 原生元数据会话入口。
- 核心调度器、worker、引擎与旧任务恢复均明确拒绝 BT 执行；保留纯磁链/种子解析和历史数据类型兼容，不删除已有文件或任务数据。所有验证只用隔离的临时资料，不读取真实账号、Cookie、日常配置与下载任务。
- 原 28 个内置来源与用户自定义/停用/删除选择保留。新来源按真实匿名搜索元数据与一手接口证据接入，不用 tracker 或死域名凑数量，不把 torrent 文件 SHA 当 infohash。
- 发行包不再携带或要求 libtorrent 和 BT 下载模块，自检不再要求 BT 载荷传输；网页下载、Deno/JS、浏览器及原生代理核心的合法发行材料继续验证。
- 本地交付时更新最新版桌面快捷方式并读回，生成固定目录便携 ZIP、SHA256、测试说明，更新交接与恢复断点后停止。

## 并行分工与验收

核心拒绝/旧任务兼容、搜索 GUI、来源目录与保留策略、新来源在线核实、原生打包移除、独立验收与旧测试退役并行推进，主代理集成核验。依赖就绪后接续；不让旧 BT 传输断言迫使产品继续开放下载。

## 已完成的实现与组件证据

原 v0.26.1 程序、tag、测试包和恢复断点保留为历史。本版新分支为 `codex/v0262-resource-search-only-20261114`，版本号为 0.26.2。

- 资源工作台不再有内置下载、限速、任务准入、磁力转种子与原生元数据探测操作。保留纯链接二维码、搜索、来源管理、详情、筛选、收藏、复制和 JSON/CSV 导出；详情页只从当前来源补全磁链，不连接 BT 网络。
- `bt_policy` 在调度、恢复、重试、worker、直接引擎和旧 CLI 协议入口明确拒绝 BT。旧未完成 BT 行不能被调度；历史完成记录、旧数据库行、下载文件和兼容字段保留。批量文本/TXT/CSV/回执只接收其中有效网页，不把磁链创建为内置下载任务。
- 网页与视频下载保留；带宽预算不再为旧 BT 插槽预留并不存在的下载容量。普通网页批量导入因残留 BT 默认模板造成的回归已按真实失败用例修复。
- 保留原目录文件及全部 28 个来源 DTO；独立附加目录新增 Bitsearch API、Nyaa、LinuxTracker、TorrentsCSV、APIbay、Torlock、nekoBT，共 35 个来源，默认启用 30 个。已保存的自定义、停用与明确删除选择、容量上限和目录同步保护均保留。首批接口不支持分页的来源不虚构页数，镜像不重复计数。
- 生产依赖由 17 项调整为 16 项，去除 libtorrent；full/lite 的 spec、构建脚本及实际归档检查禁止携带 libtorrent 与旧 BT 执行模块，保留 JS、FFmpeg、Qt 与浏览器能力检查。共享测试 venv 中已有的可选 wheel 不卸载，不升级其它依赖。

当前组件证据均是对应 owner 独立提交的实际运行结果，不冒充最终整合 HEAD 或完整历史回归：

| 范围 | 实际结果 | 结果文件（相对于 Temp/og） |
| --- | --- | --- |
| ROOT 首轮集成核心/GUI/目录/打包 | 388 passed，issues=[] | `v0262-integrated-components-a/result.json` |
| GUI 空原磁链详情 + 普通 Web 批量导入 | 89 passed，零失败/跳过 | `v0262-gui-source-bulk-blockers-green-a/result.json` |
| 批量/回执入口、历史 SQLite 保留 | 70 passed，issues=[] | `v0262-bulk-no-bt-final-d/result.json` |
| 实际搜索工作流四组合与解析/HTTP兼容 | 48 passed，issues=[] | `v0262-search-workflow-final-green/result.json` |
| 目录适配、原来源/用户选择保留 | 259 passed | `v026-262-catalog-expansion-final-b/result.json` |
| 包装与自检组件 | 96 passed | `v0262-packaging-source-final-a/result.json` |

详情混合结果曾真实触发空磁链解析错误；普通网页批量导入曾被旧 BT 模板阻断；磁链曾被两个批量生产入口接收。上述 RED 与修复后的 GREEN 均保留，不删失败、不放宽 BT 拒绝策略。专用于已删除 BT 功能的旧成功测试精确登记退役，不计入新版通过，混合模块保留适用断言。

## 预定交付顺序与边界

原定整合最终测试与文案修正后冻结提交，按同一提交进行新版受影响范围源码检查、四组实际搜索流程、full/lite 构建与冻结资源验证。通过后才安装新版本、读回最新版与版本快捷方式、生成便携包与校验/说明，封存真实证据及完整 Git 恢复断点。实际执行结果见后文；最终恢复完成与否以桌面完成回执为准。

## 最终本地交付

最终源码及本地注解 tag `v0.26.2` 均绑定 `a06d3a4661d1a8ecd1cbc127121e988bedfcafaf`。A 候选的产品检查通过后，默认收集发现混合 UI 测试还间接导入旧资源下载 fixture；只迁移该测试并保留三项目录/存储完整函数，另存九项废止定义的精确清单。B 按新提交重新构建和验证，不把 A 的二进制或通过数改记为 B。

| B 范围 | 实际结果 | 结果文件与 SHA256 |
| --- | --- | --- |
| 受影响源码，38 个模块/选择项 | 688 passed，1 skipped，27 typed subtests passed | `v0262-source-final-b/result.json`，`0572630e8a2e82ed567657baff53f88a25e1014bfb3b5afea7b188e6c581aa92` |
| 搜索四组合、旧混合 UI、纯解析及 HTTP | 53 passed，零跳过 | `v0262-workflow-final-b/result.json`，`04fd27ab1a781fa1596d77490924b3517d86969f8dd8007fce7f477b93928698` |
| 搜索原始证据聚合 | 实际 35 源，搜索/复制/导出/无调度/无原生 BT 均 true | `search-only-workflow.json`，`5a66019af09252a4d111cdbf3c91e249b2922c763919b7af5c7c1ddc3823b5c9` |
| full/lite 构建 | 16 锁/metadata/全部源码前后一致；文件与 PYZ 无旧 BT | `v0262-build-final-b-patch-build-evidence/patch-build.json`，`791f00bf4a78ad132c9d22388df4352e3288e4511110e4a7b3e086c16e27d00d` |
| 冻结资源实际检查 | 18/18，零跳过，另进程独立 verify | `v0262-compiled-resource-final-b/result.json`，`625c414c309f909b582d1590026ad5bc68a603269e93d654379ee274c55b3bbf` |
| 冻结启动/退出、JS、CLI、包检查 | 18 passed，1 原网络测试 skipped | `v0262-frozen-smoke-final-b/result.json`，`c880f6b58ace964840c52c02279e305e0d6257ffc5901e4848f134cd72e9c5f4` |
| 实际本地安装与快捷方式 | 新目录、182 个文件、便携四件、两条 COM 读回 | `v0262-placement-final-b/placement-result.json`，`e179d457729f2a647b811a64da04d56efe2c31fdcd697beaeb6f0bd0eb041a55` |

以上是明确范围内的实际结果，不是历史全套 8326 项的重新通过。源码唯一 skip 是未安装独立二维码解码器，不以自编码/解码替代；冻结唯一 skip 是未启用真实公网平台测试。所有实际进程正常回收、句柄关闭，最终受控 Job 活动进程为 0。

默认全量**收集**实际 8210 节点、pytest exit0、0 collection errors、无已退役模块或 libtorrent 导入；这不等于运行 8210 项。严格收集器 v1/v2 原报告保留 failed：唯一额外事件是 urllib3 导入时检测 IPv6 的 `bind('::1', 0)`，已被守卫阻断，无 DNS、connect、公网或 BT 活动。v2 仅增强栈观察，不放宽守卫；解释文件 `collection-final-b-explanation.json` SHA `ffce6821ed9964ae12700bd28784073bcbda2023d47977af051cbfd2debf7311`。

新安装目录为 `C:\Users\lvgua\AppData\Local\Programs\OmniGrab-v0.26.2\OmniGrab`。桌面 `OmniGrab 最新版.lnk` 与 `OmniGrab v0.26.2.lnk` 均指向其中的 `OmniGrab.exe`，工作目录为该文件夹、参数为空；两条链接均 1516 字节，SHA `2243c5fe6dd146d5179f542077d1702ea7bf438f223f95064404d959751ad502`。

桌面固定目录 `OmniGrab 便携测试包\v0.26.2` 严格四件：

- `OmniGrab-win64-v0.26.2.zip`：258591327 字节，SHA `952d21b99331336091d5760505ef954b336de02539a55001e3ab123018f85e4e`。
- `OmniGrab-native-sources-v0.26.0.zip`：336198773 字节，SHA `f2a433590bb6581308c137d31cda2cac599bde8dd5c530701da2ff9c07c64f8b`。它绑定仍相同的 Mihomo 8a8f…核心及 Go 依赖，原名与内部版本保持，不冒称新源码包。
- `测试说明.txt`：1804 字节，SHA `153c71e85c4fb9b16857e9c066decbd6b281eb77856273a147281b0ca2346f00`。
- `SHA256SUMS.txt`：278 字节，SHA `017e0c7d35a1e90abc53dd7f8a29994d21d66311e05fd0d78ee2d5bbb3107df2`。

full EXE 为 15977736 字节，SHA `2414a6341b3877c6b92cb82c6d9126d9ce8b2070221d595468684e67afc6e3f6`；lite ZIP 为 148834034 字节，SHA `82fabf71741cf04280c9369fe4a6245c2241fd074cb69c055ea4adc02c7ee5f9`，保存在构建输出作为对照。本地分发默认 full。

原版本、旧文件和用户数据保持。验证未启动用户日常程序、不读取真实账户、Cookie 或真实下载任务，不修改系统代理、不推送。所有程序运行用隔离临时配置与本机夹具；来源核实只读取匿名公共搜索元数据。

独立交付读回也已实际通过：新 182 文件、四件测试包、CRC/全部成员 SHA、两新快捷方式及安装 EXE 的 CArchive/PYZ 全部复核；旧 v0.26.1 的 192 文件、版本快捷方式与 latest 备份保持原字节。主报告 `v0262-independent-placement-readback-b/result.json`（12093 字节）SHA `1fb146fb2c09e15b7e2513b0477d94760d88804af3f97da6a9e0f1fff1ce6129`；旧版子报告（36823 字节）SHA `e9b844285a19b47ecc8493526c9e3dbc52cd9b6d794cf94be66aa9f36f7f2f71`。COM 进程均回收、句柄关闭，读回未启动产品。

## 交接与恢复状态的判定

本轮真实元数据、RED/GREEN、部分测试退役映射与验收工具封存在 `docs/handoff/2026-11-14-v0262-search-only`。原始日志按原字节保存，包括混合编码构建日志；profile、SDK、venv、媒体载荷及发行二进制不进入该 metadata 档案。源码、构建、测试包与实际交付互相以 SHA 绑定。

归档已实际完成：565 文件、38233439 字节；索引219610字节，SHA `58c63b9c63e833f86965e4d4acfb442ad18da1f62ec55e3655a689316d281241`；证据 ZIP7655962字节，SHA `9ef4f0c1ec29ab9e5dffd494c708fbed74b463f1893575420a57b34c076da52f`。另进程复读全目录与ZIP CRC/所有成员SHA通过，565个暂存Git blob也以 `cat-file --batch` 实际读取并和索引/raw逐字节相同。结果分别在归档父目录 `archive-result.json`、`independent-archive-readback.json`、`staged-metadata-readback.json`，不修改已生成的immutable metadata索引。

最终完整断点输出固定为桌面 `OmniGrab 开发断点\v0.26.2`，对最终文档提交实际生成全部 Git refs/bundle、规范 Git blob 源码 ZIP、证据 ZIP 和清单；必须 fresh mirror/work clone、fsck、refs、raw/EOL 与 ZIP CRC 全部通过。完成结果不在此预写：以同级 `v0.26.2-完成回执.json` 的实际成功状态与 11 件清单为准。若回执尚不存在，按新断点工具执行剩余恢复核验；若实际成功，工作结束，不继续历史 v0.27/v0.30/v0.38 路线。
