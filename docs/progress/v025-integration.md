# v0.25 集成记录：媒体预算、扫描收尾与可选字幕

## 2026-11-14 最新收尾范围（覆盖下文旧的待办措辞，不改写历史事件）

用户已明确授权新会话接手完成 v0.25，并再次要求排除整轮回归。**本版按用户要求未执行整轮回归，不代表全项目完整回归通过。** 不再执行整个 `pytest tests`、完整 F/T 或全项目收集；下文早期“必须完整 F/T”的措辞只保留为历史计划，不是本次发行条件。

限定收尾保留：最终集成源码必要定向验证、干净源码归档、full/lite 构建、编译冒烟与辅助协议/本地内核检查、ZIP 完整性、桌面便携包和快捷方式读回、完整 Git 恢复断点与真实恢复演练。不同提交的历史定向结果不累加为最终全套通过；限定验收使用独立状态 `limited_targeted_acceptance_verified`，并显式记录 `full_regression_excluded_by_user=true`、`full_regression_passed=false`。

已逐行核对并将 `4f4abff` 的唯一媒体修复合入：仅删除 `_Player.release()` 内重复的 Python `self.player.stop()`，仍先清空 path，再同步 `setSource(QUrl())`。没有用旧工作树覆盖当前设置、路由、控制及字幕/预算修复。Qt 内部 setSource 仍执行停止，不能据此宣称二进制 GIL 根因已被证明。旧 detach/清帧失败候选未采用。

历史定位纠正：633 的两份捕获栈第 897 行实际是 `player.stop()`，`setSource` 在下一行 898；下文早期“release→setSource 处”不是精确捕获位置，也不证明段错误。原完整 F 的 **14F / 6741P / 62skip / 20warning**（12 个 call 失败与 2 个原 180 秒 watchdog 合成失败，21 项未开始，T 未执行）原件完整保留；后续修复和本次排除整轮不会将它改成全绿。

最终发行源码 `8336ad5` 已完成限定 **128P / 384阶段**，737相关源码文件、17锁定依赖及运行期HEAD稳定。干净Git归档1486文件；新full/lite构建与编译实际 **16P+1网络setup未执行、80辅助协议P、4本地SDK P**，双变体实际PE/selfcheck 0.25.0与正常退出通过。七文件、所有ZIP成员CRC/SHA/size/目录一致性和源码Git身份已经独审，本地annotated `v0.25.0` 绑定发布源码。桌面完整ZIP/说明/校验与版本快捷方式已创建，独立COM读回正确且未启动Programs副本。

本轮实际报告、工具及1,015份所选原日志（含36份旧633失败raw）已持久放入 `docs/handoff/2026-11-14-v025-final/`，见该目录README及origin→copy映射。恢复断点目标 `桌面/OmniGrab 开发断点/v0.25.0` 的真实bundle、全部refs/worktree HEAD、fresh Temp恢复/fsck、raw/EOL差异及11文件校验，以断点目录后置生成的 `checkpoint.json` / `SHA256SUMS.txt` 为准；不自引用称本源码commit含后来产生的恢复结果。发布源码与仅文档证据新增的checkpoint HEAD分开记录。

真实 YouTube/账号、编译字幕完整交互/离线字幕链、Explorer 实际定位、完整原生 Settings reader/交互、吞吐及 RSS 门槛仍不作通过声明；不恢复被物理 Esc 停止的 CUA。只完成恢复断点最终化后停止，v0.26+ 延后。

## 历史候选与针对验收记录

本稿记录实际已完成的源码与针对验收。独立候选为 `6335204efcae60a8412e4e8e4fe116fa78f976e8`，733 个验证文件、17 项锁定依赖，源码映射 `86406a2ed33322227209a9c618f1875c355f4b7b7a9b022958b5df0bdf8540e3`。17 个新增模块和两个原 TAIL 节点实际 **99P / 64.84 秒**，外层 65.328 秒；99 个节点的 setup/call/teardown 共 297 条报告全部通过，正常 session_finish/unconfigure，直接读取的 trace 为空。

这只是 `-n0` 针对验收。正式 all/F/T 收集、完整功能及串行门禁、同源码归档、full/lite 编译、17 smoke + 80 helper + 4 编译内核检查、新功能编译验收、便携包及恢复断点仍须另行完成。没有预填未来节点总数、映射、标签或交付结果。当前主代理的 v0.24 整轮验收与此独立候选分开保存。

## 用户流程

设置中的三个新策略默认均关闭：总媒体上限为 0（不限），同优先级平台轮流入场及长平台等待让位默认不选。原单任务和 BT 下载上限继续适用，有限总预算下取更严格者。用户确认保存后，状态区分别展示当前上限、目标上限及待生效原因。

有限预算按已确认的网页和 BT 并发名额保守分配，空闲名额不借出配额。总额或并发宽度改变时，正在运行的任务保留本次分配，新任务暂缓入场；原 owner 的进程实际退出且读流收尾得到确认后才归还配额、应用新值。任务行显示完成不足以提前归还。不会自动中断正在运行的任务。设置真实写失败时，调度继续读取此前成功保存的五项快照，包含总额、两个开关、网页及 BT 宽度；未保存值不生效。

同优先级平台轮转只安排空名额的入场顺序，保留手动优先级、平台内 FIFO、账号验证、平台并发、磁盘/根目录/网络及冷却门。长等待选项让符合条件的非 BT 平台在至少五分钟的平台限流等待时让出进程；不提前结束平台冷却，不把本机带宽等待当平台限流。原 sites 已有的让位不重算为本版新能力。

任务行和详情可以显示“本机带宽等待”。该反馈属于本次任务尝试，取消、暂停、结束或新尝试优先；迟到反馈不能覆盖后继任务。BT 的等待剩余时间为 0 时表示未知，不显示“约 0 秒”或已完成。

YouTube 单视频在“下载选项”提供可选字幕入口。默认不选择、不额外查询字幕；显式读取后列出 SDK 为这个视频实际返回的全部语言与人工、自动及已提供的翻译来源，可多选、清空或不下载。非 VTT 项仍显示但不可选；没有把固定语言数当支持范围，也没有把空列表说成永久无字幕。

选择只保存视频 ID、语言及来源，不保存签名 URL。下载时重新取得地址，VTT 原字节放在视频同目录，同语言不同来源使用不同文件名。已有 MP4 可以补所选字幕，不重复请求视频流；已有字幕跳过。YouTube 会话使用匿名副本，不读取原任务 Cookie 文件或浏览器 Cookie。429 停止后续语言并保留原平台保护，取消不把残片当完整字幕，坏 VTT 或指定语言消失会明确失败，不偷偷换语言或转换格式。

字幕媒体走实际 `MediaDownloader.fetch`，复用本次任务同一钱包；显式元数据查询不计媒体预算。组合原件确认：已有 MP4 时仅请求 128 KiB VTT，在 32 KiB/s 下实际计费 131072 字节、耗时 4.000 秒；取消例在 512 字节后结束，不请求下一语言、不重下视频、不留下完整 VTT 或临时残片。

## 带宽与兼容边界

上限覆盖单个应用窗口管理的媒体平均读取速率，包含 MediaDownloader、gallery-dl 自有 HTTP、yt-dlp 原生 HTTP/HLS/DASH/ISM 受控分片路径及 BT 下载。有限预算下，无法控制的外部网络下载器被拒绝；本地 FFmpeg 合并保留。它不是网卡每瞬间硬限速：API/清单元数据、协议开销、上传、操作系统/TLS 缓冲峰值、其它窗口和独立 CLI 不在该总额内。并发固定分配可能保守地低于配置总额。

预算通过运行时工作进程环境副本传递，不覆盖原 TaskSpec、Cookie 或已保存 options。字幕意图是独立可选字段，默认 None 不改变原可选字段省略格式。旧 reader 会忽略其不认识的配置/任务字段，降级后新预算或字幕偏好可能丢失；目前没有把这一源码兼容观察宣称为已完成真实降级 E2E。

字幕读取使用真实 FnWorker，取消或窗口关闭后拒收迟到结果，后台函数不持有 Qt 对象。一次已阻塞的 SDK 调用仍可能等到 socket 超时或系统 DNS 返回；不声称取消能强制杀死线程。正常退出的独立子进程已验证取消、原视频变化、关闭删除后的迟回，最终孤儿数为 0。720×480、DPR1/1.5 的字幕入口整块可见并真实可点，四张源码离屏图已实际查看；这不扩大为原生桌面或编译产品验收。

## 实际修复与证据

| 来源 | 已完成的实际验证 | 范围 |
| --- | --- | --- |
| `7513076` | 六个真实 runner 红例修后通过；原两 strict 用例 XPASS 原件保留；旧 200P | TikTok 记录真实已列 ID/深度；Instagram 见到帖子但零文件时仍保存 incomplete/cut，保原错误与冷却。未知深度不伪造，完整全扫才清 marker。 |
| rate debt 独立链 | 四个新生产反例与六个旧速度用例实际 10P | 保真实付费债务、低速、取消与线程唤醒；不重算为磁盘舍入修复。 |
| `9750d0f` | 12 轮真实红绿、最终所选新旧回归 302P | 包含跨真实 worker 总量、入场顺序、让位、SDK 类型误拒、并发分片漏计费、设置保存失败与原进程收尾。失败原件不删。 |
| `a53751c` | 字幕作者新旧针对回归 258P | 真实本机 fixture、SDK fallback、匿名、429、VTT、选择与既有视频补字幕；不访问真实 YouTube。 |
| `fdb461a` | 组合 24P | 大 VTT 同钱包、真实 Control 取消、正常 GUI 子进程收尾及小窗入口。 |
| `6335204` | 17 个新模块 97 个实际节点，加原两个 TAIL，合计 99P | 297 阶段全部通过；10 个额外观察的 Popen 原 PID/句柄对应并已 reap/Close，证据清理没有补杀。两个负向策略 fixture 子进程 exit1 属原测试预期。 |

`6335204` 是 `ca1562d` 与 `fdb461a` 的无冲突独立合并后，仅额外变更版本号、conftest 的 16 个 timing 模块声明，以及两个原 KNOWN 参数上的 strict-xfail marks。唯一 functional 新模块为 `test_v025_bandwidth_pool.py`。17 个模块 Git 原字节、源码 snapshot 和预声明 policy `18849a95…68aa` 全部一致。

精确 TAIL 政策 `cc34d614…d8d6c` 保留原节点 ID、F 分区、KNOWN/KNOWN_WHY 向量、测试体、执行和原 80 个定义，只移除精确 marks。候选 targeted 已得到两项真实 setup/call/teardown 硬通过；正式十 worker 功能阶段仍须再次按此政策读核。不能把修改标签本身当修复或完整门禁。

原件：`Temp/og/v025-final-candidate-targeted-a`。汇总 `v025-final-candidate-targeted-6335204-report.json` SHA256 `3aa74c9939272976e4df9e10976f196678716079436ec468c1a585e2c028aef6`；候选准备报告 SHA256 `3def38cf6f4c2415e119edd5b86940188eed16671fd6bfb31a64cbd117e2376a`。其它历史红绿的逐项路径和 SHA 见 `v025-bandwidth-implementation.md` 与对应独立报告。

## 继续公开的限制与结束条件

任务 12 原称“小数带宽及 LOWER 舍入”是错名。`tests/test_disk_model.py` 的 `SOFT.BAND_HOURLY/LOWER` 实际涉及磁盘保留空间在保守 0.1 GB 阈值附近的等待。v0.21 已修原三条 STALE 和每小时 LOWER 硬回归；剩余随机 soft 边界仍保留。本版没有重算这些旧修复，也没有声称修好了新的带宽舍入缺陷或扩展此项需求。

HTTP 原四分块 90 MiB/s、BT 114 MiB/s、首次表格取数 1 ms 等门槛不因功能通过变成达标。原百轮私有字节原始斜率约 60.4 KB/周期，高于 50；原工具扣一次大块后的约 32.89 是原规则的另一口径，不能写成原始值达标或本版新 RSS 修复。没有新的吞吐、百轮浸泡或完整后代进程树通过声明。

历史 v0.22 BT 首次 X 元数据 60 秒失败、本次 v0.24 T4 的 Y 元数据 120 秒失败分别保留，原因均未确认。后续单例或被动观察通过不解释历史原因、不替代完整阶段；不笼统写成 flaky、并发或已修。本稿不预判仍在进行的主代理完整复验。

所有已列验证使用专用临时配置、手写 fixture 或 loopback，没有真实平台、账号、浏览器 Cookie 或用户下载数据验证。完成 v0.25 的正式同源门禁、独审修复、编译验收、本地交付、新便携 ZIP/SHA/说明、快捷方式读回与恢复断点后停止。v0.26–v0.30 保持延后，不启动。


## 首轮完整F的真实失败及当前修复边界

主树真实合并633为402c64d，随后只合入已独审settings修复9c46cfe。633候选原99P/实际collection7536=6838F698T仅是针对通过与收集完成，不能代表完整发行。完整F正常exit1，raw14 failed/6741 passed/62 skipped，297.12s/outer297.64；真实12个call失败，另2个视频worker在媒体release→setSource(empty)处触发原180秒watchdog。两worker没有session_finish/unconfigure，21个预选节点未实际开始，因此不是完整阶段覆盖，T没有执行。原失败和trace保留，不改称native segfault或仅负载。

7个settings失败来自新默认global_download_kb=0、fair_platform_start=False、yield_long_waits=False尚未声明进legacy producer。独立9d907c5只新增精确三键/default/type/all-or-none/order投影并由v019 compose，保5旧suite整个AST及所有oldassert。52P/156阶段5.57s，17deps/735源/HEAD稳定，独审4a438c59；主树cherry为9c46cfe。非默认、类型漂移、部分键、未知/旧字段不被隐藏。

两个route失败来自测试文本新增后排序语料新组合，产品router本轮没有改动。Library30d28d3以独立完整literal ED2K32hex+逗号/分号+第二BT-header token的窄投影声明既有边界；不调用候选parser、不改v017/v018冻结声明。meta无depth失败是旧counterfactual stub没有接新seen_posts关键字；只接收并丢弃它，不向real转发，原无depth oracle和1704等断言保留。该候选342P/1026阶段19.38s，独审4c79a7bb；其新12例动态corpus成员检查还在改为绑定历史两个固定真实向量，以避免后续无关测试文本改变排序。

剩余status-bar默认单任务限速文案与旧显示合同、同originalProc两次kill的幂等收尾、两个实际媒体释放watchdog在独立组诊断，尚未通过，不提前构建发行。所有修复后将按实际新模块/源码重声明phase政策，重新执行完整F/T及编译门禁，不复用failed633为绿色。

主树曾显式将42个旧CRLF/混合行尾与候选LF对齐，源码733 rawmap确为86406a2e；Git status M但diff空的元数据状态经only-42-paths git add --renormalize消除，没有staged blob变化，733个文件字节在该索引操作前后完全相同。初次clean断言失败与两次未执行写入的restore尝试如实记录，未虚称恢复旧混合行尾。最终集成证据d1a88cb3；旧raw与Git/克隆EOL区别不能静默混同。

.24完整断点实际45,086,811字节bundle SHA665b2f72，27refs=15 normal含HEAD+12 managedworktree HEAD，Desktop exact11；外部独审5e98e9e8执行README16个命令，真实mirror clone、12 alias fetch、workclone和HEAD/tag切换及fsck通过。恢复新clone与原.24源有42个明确EOL差，非raw完全相同。该快照边界是1d4d9f4，后续.25合法新提交不属于该.24断点。
