# v0.18 发布范围口径：原要求、失败门禁与硬件说明

2026-11-13，独立只读审查。仅读取原计划、README、现有测速源码及已经保存的本轮报告，未运行函数/测试/测速/Qt，未改产品、测试、工具或门槛。本文不批准发布，不把未达标项改成pass；0.19及后续路线仍未实施。

## 结论与原文的边界

1. HTTP四分块≥90MiB/s、BT S2≥114MiB/s及三run取median是既有明确数值门槛，不是本轮统计加严。`--only gates`约定任何一项不过则exit1；“磁盘受限”不改变源码里的pass=False。因此当前完整带宽门禁仍失败。
2. 原v0.14计划明确要求把磁盘受限单独报告；现有README也确实公开记录v0.14 S2未达标且保留原依赖/产品设置的历史事实。但本次读取范围中，**没有找到“硬件受限即可发布”或“标硬件限制便等同门禁通过”的明文豁免**。
3. 本次也**没有找到统一的“任何一项性能数值未过绝不能交付”原句**。不能据“未找到”反推自动交付许可；门槛存在、工具失败和当前交付范围决定是三件事。root如选择附限制交付，须公开记为范围决定，不能说所有原门禁已过或已有自动豁免。
4. 原每行≤1ms有明确数值，但未写cold、每次max、分位数、均值或完整七列统计口径。新cold/max七列检查是明确、有效的额外严格判定，四组合失败保留；历史三格均摊146µs及七列暖态mean约0.57ms回答其他问题，均不能替代strict失败。

## v0.18原计划：性能、打包、发布的准确短引

原始文件为仓库实际存在的 [v018_plan_dump.txt](C:/Users/lvgua/OneDrive/Desktop/视频全平台/OmniGrab/docs/progress/reference/v018_plan_dump.txt)，不是根据旧摘要猜引。

| 原位置 | 短引用 | 可支持的结论 |
|---|---|---|
| [397行](C:/Users/lvgua/OneDrive/Desktop/视频全平台/OmniGrab/docs/progress/reference/v018_plan_dump.txt:397) | “基准，在基准锁下跑” | 原文列路由语料、300行extract_urls、判定冷启、10万Sites导入、guard开销、平台页打开时间；该句未补出HTTP/BT新数字或性能发布豁免 |
| [403行](C:/Users/lvgua/OneDrive/Desktop/视频全平台/OmniGrab/docs/progress/reference/v018_plan_dump.txt:403) | “打包两种变体的完整检查、在临时 APPDATA 里测 exe、快速浸泡” | 双变体/临时profile/浸泡均为发布收尾范围；ship仅装full不等于lite无需检查 |
| [404行](C:/Users/lvgua/OneDrive/Desktop/视频全平台/OmniGrab/docs/progress/reference/v018_plan_dump.txt:404) | “发布前多维审查……修复后再做一次回归” | 不是只凭一个性能数字或某组完成便宣布整体发布完成 |
| [423行](C:/Users/lvgua/OneDrive/Desktop/视频全平台/OmniGrab/docs/progress/reference/v018_plan_dump.txt:423) | “从干净的 git archive 打完整版（PIP_NO_INDEX=1，不联网）” | 明确正式源码来源与不装依赖/不联网执行边界；后文要求新版本目录/快捷方式、不启动真实profile、不删旧版本及快捷方式 |
| [388行](C:/Users/lvgua/OneDrive/Desktop/视频全平台/OmniGrab/docs/progress/reference/v018_plan_dump.txt:388) | “打包时惯例的匿名 network-dry 探测本轮也跳过” | 真实平台表现交用户真机清单；这是明确排除的一类验证，不是其他性能门禁豁免 |

354行“本轮什么门禁都不跑”及473行延期是原实现阶段安排；当前用户已授权后续审计/门禁，不能把早期暂缓执行当作永久无需验收。本文不恢复该过时阶段限制，也不由此引申新的发布授权。

## 旧带宽要求：门槛和磁盘注记同时存在

`C:/Users/lvgua/AppData/Local/Temp/og/v014_plan_dump.txt` 本轮已确认实际存在并读取；没有假设不存在的文件或只引用转述。

| 原位置 | 准确短引 | 解释边界 |
|---|---|---|
| [71–75中的73行](C:/Users/lvgua/AppData/Local/Temp/og/v014_plan_dump.txt:73) | “HTTP：2 GiB 负载，从首字节量到末字节，3 次取中位数” | 固定工作量与统计量；单次好值不是替代结果 |
| [74行](C:/Users/lvgua/AppData/Local/Temp/og/v014_plan_dump.txt:74) | “BT：至少 6 GiB 负载，取中间 30 秒，3 次取中位数” | 不能用较小载荷或短诊断替代 |
| [574行](C:/Users/lvgua/AppData/Local/Temp/og/v014_plan_dump.txt:574) | “下载 ≥ 114 MB/s（95%），含校验和写盘” | S2的真实数值门槛 |
| [574行后半](C:/Users/lvgua/AppData/Local/Temp/og/v014_plan_dump.txt:574) | “磁盘跟不上的轮次单独标成「磁盘受限」” | 要求解释/分类，未说被标记的轮次变pass或可省略 |
| [575行](C:/Users/lvgua/AppData/Local/Temp/og/v014_plan_dump.txt:575) | “下载 ≥ 不限上传时中位数的 95%” | S5对照要求，不能与S2混为一项 |
| [576行](C:/Users/lvgua/AppData/Local/Temp/og/v014_plan_dump.txt:576) | “只报告、不当门槛” | 原文对S1/S3/S4/S6/S7/S8明确作了此区分；没有把S2/S5列为只报告 |
| [577行](C:/Users/lvgua/AppData/Local/Temp/og/v014_plan_dump.txt:577) | “这些数字在构建轮实测之前都只是目标” | 原计划的前期不确定性；后续正式工具/README已经明确pass判据，不能用这一句事后清除失败 |
| [828行](C:/Users/lvgua/AppData/Local/Temp/og/v014_plan_dump.txt:828) | “4 分段 ≥ 90 MB/s” | HTTP既有数值要求，不是新GUI harness类统计加严 |

单位按原文MB=2^20字节有效数据，本文写MiB/s以消除十进制歧义，没有改数值。早期v0.14计划对升级libtorrent另列条件和同意要求（8、577行），不是当前允许装包/改依赖的依据；本轮现有依赖保持原样。

现有 [tests/README.md:391](C:/Users/lvgua/OneDrive/Desktop/视频全平台/OmniGrab/tests/README.md:391) 明确：“有一项不过就退出码 1”；396/400行分别列HTTP median≥90、BT median≥114。源码 [bandwidth_bench.py:22](C:/Users/lvgua/OneDrive/Desktop/视频全平台/OmniGrab/tests/tools/bandwidth_bench.py:22) 同样写“Gates (exit 1 when one misses)”。[bt_bench.py:451](C:/Users/lvgua/OneDrive/Desktop/视频全平台/OmniGrab/tests/tools/bt_bench.py:451) 直接以median≥114计算pass，452行仅另设磁盘note；汇总工具保留False并将overall变为False，没有磁盘豁免分支。

## 历史已公开的限制事实，不是本轮自动许可

[tests/README.md:408](C:/Users/lvgua/OneDrive/Desktop/视频全平台/OmniGrab/tests/README.md:408) 对v0.14集成实测原话：“S2 只有 82.7 MB/s（另一次合并运行里 105.7），没过，每次都是「磁盘受限」。”413行写“产品设置没变；没有证据指向 libtorrent，2.1.1 没有下载”。[README.md:136](C:/Users/lvgua/OneDrive/Desktop/视频全平台/OmniGrab/README.md:136) 也公开写“满速下载的目标是 114 MB/s”及该机“只到 83–106 MB/s”，而非声称所有性能已过。

这证明历史说明可以同时保留“功能存在”和“性能未达目标”的真实信息，并曾公开保留具体硬件限制。**这些段落不是一份当前发布批准，也不包含普遍规则“报告硬件限制即可交付”。** 历史作者对当时BT磁盘的诊断不能搬成当前HTTP原因；旧BT有限交付的公开事实更不能替当前新增HTTP未达标项自动授权。

## GUI原要求与新增严格统计：不能互换结论

[v016_plan_dump.txt:499](C:/Users/lvgua/AppData/Local/Temp/og/v016_plan_dump.txt:499) 原句：“每行绘制 ≤ 1.0 ms（原型 810 µs，现在 528 µs）。”没有明文指定cold、每次max、p99、均值、样本数或七列范围。[v017_plan_dump.txt:468](C:/Users/lvgua/AppData/Local/Temp/og/v017_plan_dump.txt:468) 写“基准（数字写进报告）”，随后明确十万行<0.6s、place300≤10ms、200预览≤15ms，也没有给这些指标写分位/max合同。

历史原型 [paint_bench.py:35](C:/Users/lvgua/AppData/Local/Temp/og/audit3_visual/paint_bench.py:35) 为3000行循环；46行返回总耗时/N，52–59行五run均摊取median，单位明确三格（平台/状态/进度）。[NOTES.md:71](C:/Users/lvgua/AppData/Local/Temp/og/audit3_visual/NOTES.md:71) 明写“3 cells”。所以旧引述的810/528µs有可读算法，不能改说它原本测cold/max七列；反过来也不能凭旧算法说当前strict四组合失败不存在。

本轮已保存诊断中历史三格算法得到五run均摊中位数146.290µs/三格行；七列暖态算术mean约0.551–0.578ms；完整七列首次/正式max约束四组合真实fail。工作量、QPA、DPR和计时构造不同，不作跨方法速度倍数，也不把两种有利统计当成原strict pass。详细已读方法与数据见 [v018-performance-budget-review.md](C:/Users/lvgua/OneDrive/Desktop/视频全平台/OmniGrab/docs/progress/v018-performance-budget-review.md) 和 [v018-performance-diagnosis.md](C:/Users/lvgua/OneDrive/Desktop/视频全平台/OmniGrab/docs/progress/v018-performance-diagnosis.md)。

本审查没有找到原文明确要求“cold/max七列每次≤1ms方可发布”，也没有找到原文允许“只看p50或任取低值即过”。这项统计口径不足须公开记录，不能事后默选有利统计。此前fresh200已知15ms缺口已被root要求本轮收口；其后优化/复测单独对账，不与行绘制混同。

## 当前真实失败与诊断能支持的范围

根据已保存 [v018-bandwidth-results.md](C:/Users/lvgua/OneDrive/Desktop/视频全平台/OmniGrab/docs/progress/v018-bandwidth-results.md) 及root提供的状态：

| 事项 | 当前能写的结论 | 不能写的结论 |
|---|---|---|
| 完整原带宽门禁 | overall exit1，7项中5过、2未达标 | 全部性能通过 |
| HTTP四分块 | 87.4/84.9/94.8，median87.4<90，保持fail | 拿94.8或r2单次98.55替换三run失败 |
| BT S2 | 67.3/109.0/104.6，median104.6<114；disk probes82.4/94.5/120.5及原磁盘提示 | 磁盘提示自动变pass，或已证明全部差额都是硬件 |
| r2 A/B | 单次A98.55/B99.27的完整有界诊断；未见持续产品IO压倒供给的证据 | 三run已过、原失败已修、磁盘永非瓶颈或差额唯一原因已定位 |
| strict七列 | 四组合在新增cold/max定义下失败；保留全部first/max/raw | 用warm mean≈0.57或三格146µs清除fail |

r2阶段隔离/插桩/验证计时不同，且每阶段只有一次；其`diagnostic_complete`、`not_a_gate=true`不是pass。完整报告与首次harness_error都应保留。本轮不再追加挑值重测；任何后续改动或新测量须先明确要回答的不同问题和一次性接收标准。

## root需公开记录的范围决定与后续追踪

本文不替root作发布批准。可审的决定至少应区分：功能/数据/账号保护与已通过门禁；两项旧带宽未达标；原GUI数值但统计未明确处；新增strict失败；未完成的浸泡/双变体/native/GUI烟测；真实网站未验证范围。若选择继续候选而不正式交付，写明尚未满足项；若选择有条件/有限范围交付，公开写出保留失败与限制、执行范围和责任决定，不称“全部验收通过”或“原计划已经豁免”。

规划追踪可接现有 [v019-v030-roadmap.md:15](C:/Users/lvgua/OneDrive/Desktop/视频全平台/OmniGrab/docs/progress/v019-v030-roadmap.md:15)：0.25为全局带宽/公平性与解释，0.26为界面/高DPI/可访问性。建议分别挂：

- 0.25：HTTP原90门禁的供给/消费者因果定位与BT S2实际存储条件；保留原三run，任何新结论须控制工作量/链路/校验/fsync，不能靠删数据保障或增加账号请求。
- 0.26：完整七列首次与长尾、字体/布局/role开销；冷首次、暖态、完整行、viewport分开报告；不提前预热隐藏首次，不拿三格均摊替七列。

这是追踪建议，**不是把明确的当前功能缺陷移到后续版本、不代表0.19/0.25/0.26已实施，也不构成附限制发布许可**。当前未证明有持续产品IO缺陷或必须重构的唯一算法；保留失败并作范围决定比无限重测择优更可审。

## 来源快照与查找限制

本轮读取的原计划SHA256：v018仓库原文 `93328e1bb8e996dc61867f3a5cf3cc7d3a63cd3e28e6409ba6a154d3f3f9f453`；Temp v014 `55e889cc9ab837ad54f45e82edd68535a8ddb914961fd5d393e17d4d5b562a92`；Temp v016 `85cae1f2c99e2fceaff9dd83494fbe988bdc9f238b854057e340146c50636e7d`；Temp v017 `e5d93c20ecacf4f322db1e490b152ed2ced510cb4ed90a2770ebdbedee5771fe`。

“未找到明文”仅限上述原计划、当前README/tests README及相关测速代码/现有报告的实际读取范围，不声称穷尽所有历史聊天或隐含偏好。本轮未执行Git历史提取、未跑任何负载，唯新增本文。
