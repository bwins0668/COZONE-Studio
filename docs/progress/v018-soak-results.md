# v0.18 百轮快速浸泡：实际结果与范围

2026-11-13，session61146实际exit0，外层1283.969秒。原始目录：`C:/Users/lvgua/AppData/Local/Temp/og/v018-perf-final/soak-audited-01`。原分析为`PASS`，额外strict为 **`accepted_resource_and_direct_handle_scope`**，只接受资源、直接句柄及实际采样PID范围，不等于完整后代树、构建／安装或发布通过。

本次独立复核只读取既有JSON／JSONL／CSV、报告、源码文本及原始字节hash，复算事件指标与算术；没有重跑soak／strict、导入产品／Qt、读取下载payload或重新探测当前PID。可审核摘要与原始路径／SHA见`evidence/v018-soak-summary.json`，原始大清单仍留在Temp。

## 七项必需指标

增长窗口为派生`done=20..100`，**81点**；单位KB按1024字节。下表均非空、有限数、ok=True，门槛沿用原工具。

| 指标 | 实测 | 原门槛 | 判读 |
| --- | ---: | ---: | --- |
| 私有字节OLS | 原始60.401716KB/批；折扣后32.885767 | ≤50KB/批 | 原始值超限，按既有一次大块规则后通过 |
| 句柄OLS | 0.006143/批 | ≤0.2/批 | 通过 |
| GDI OLS | 0/批 | ≤0.1/批 | 离屏范围通过，不代表原生Windows绘制 |
| USER OLS | 0.000294/批 | ≤0.1/批 | 通过 |
| Python线程首末5点中位数差 | 0（4→4） | ≤2 | 通过 |
| 主窗QObject同口径差值 | 0（342→342） | ≤10 | 通过 |
| Python堆小块 | 1.915594KB/批 | ≤10KB/批 | 通过 |

私有字节不能写成“原始斜率低于50”：最大原始阶跃发生在派生done42，约1888KB；原分析报告新出现一块约1877KB（≥256KB），只抵扣一次后为32.885767，原note及60.401716均保留。该折扣来自原evaluate规则，不是本轮放宽门槛。报告将大块栈定位至pathlib／durable／settings，不据此把它称为新修复或已排除长期增长。

六项事件指标已从原JSONL独立复算吻合。快照`snap_020.pickle`／`snap_101.pickle`分别96248／122789字节，实际非空并保留SHA；命名间距为 **101−20＝81**，不是80或100。原分析小块总量444.4375→599.600586KB，差值除81等于1.915594。快照在batch20／101开始时保存，和OLS派生done20..100是两个索引口径。本次未反序列化pickle；绝对分配量与大块归类沿用原已执行分析器，独立核对报告／verdict一致及除法，不假称重新加载快照计算过。

## 100周期、实际任务与未完成项

计划100轮、间隔12秒、预热20、trace-from10，实际记录102个batch及102个started。原结束条件是done标签达101或started>101，本次以started102满足；**不是六订阅各完成100次，也不是102个已核对空闲点**。仅有21个union-done标签（最大99），原报告“批前空闲点／完成批次”的旧措辞作为原件保留，正式结论使用此处语义。

| FakeEngine平台 | 完成事件／run counter | 新作品 | 已有文件跳过 |
| --- | ---: | ---: | ---: |
| Instagram | 21／1–21 | 8 | 216 |
| X | 102／1–102 | 32 | 1188 |
| Threads | 102／1–102 | 32 | 1188 |
| TikTok | 102／1–102 | 32 | 1188 |
| 微博 | 102／1–102 | 32 | 1188 |
| 哔哩哔哩 | 102／1–102 | 32 | 1188 |

合计531个FakeEngine事件、168个新作品。实际started组合为22次added6/skipped0、80次added5/skipped1，共532次接收入队、80次整体跳过；原hook没有逐平台历史休息／冷却原因，不能把差额全部归为IG节奏。IG保护始终on，不为凑次数关闭。

最终任务＋archive共736项：731 done、5 queued。FakeEngine事件数与调度最终DONE数不同，不能混算；未完成为IG1、Threads1、TikTok1、BT2，消息原文保存在摘要。Threads／TikTok排队项仍带增量停止提示，BT为“上次未完成，已重新排队”。failed_tasks=0，未出现失败／需登录／取消状态或hook/probe error。252个采样点是时间频数，不是空闲次数。

BT使用真实引擎、仅loopback tracker／seeder，各16MiB，每周期2个。102组请求与磁力文件均在：**204 magnets／204 added，202 done、2 queued，失败／需登录／取消0，hook错误0**，符合原done≥added−2规则。tracker为127.0.0.1；stop文件存在，seed日志记录stopped。此处是实际任务结果，不是带宽门禁或所有BT payload再次逐字节校验。

## 隔离、来源与真实退出

- 父launcher、driver、被测GUI分别使用run内临时APPDATA／LOCALAPPDATA／USERPROFILE；GUI为`soak/appdata`、`soak/profile/AppData/Local`、`soak/profile`。明确offscreen及系统Fonts，OG_BT_LOOPBACK=1。六平台为合成FakeEngine，不是实际账号／网络抓取，也未覆盖四个新增引擎或Sites。
- PREPARE PID9128原句柄exit0后、真实GUI启动前应用额外隔离fixture。before/after原字节及guard收据吻合，实际只将use_system_proxy从true改false，watch_clipboard原已false；其它设置语义不变。退出后两者及check_updates／auto_update_kernel／health_probe／autostart均false。完整IG配置前后／退出后相同：mode=on、rest30–90秒，其余会话配置亦未变。这是外层fixture，不是产品修改。
- 父源前后559文件、17项锁定依赖及HEAD一致，映射仍`852e7f80ee1bf10faffa05854e753df5e70a1ab67c2abcdd339c91768e03bf4c`。包括文档／cache的完整原源与复制源前后四份清单均1177项、逐项相同，共同compact SHA为`8ffbb63fd638d48a3336f2e99a88b7b60c32afa4a208d42c8ee98d6da386e536`。四个原helper前后不变，实际原文件／副本及注入sitecustomize字节均匹配；两个Temp driver／verifier输入也前后一致。此结论限soak时段，之后获准文档更新须另入候选build清单。
- 直接GUI句柄PID64464观察到exit0，`--quit` PID25484观察到exit0；soak.json为`--quit rc 0, GUI rc 0`、gui_died=false，无GUI kill意图、无driver补救。采样还真实记录hooked GUI PID52320，PPID64464；分别保留身份，不把两个PID混作一个。
- sampler PID23372实际exit1是原fast_soak `_kill_tree`预期收尾：唯一taskkill目标23372、invoker46784 exit0、原sampler句柄确已退出；不是默默忽略辅助失败。seeder PID52308见stop后自然exit0，无强杀。PREPARE／GUI／quit／seeder／sampler／taskkill共六个直接句柄均有真实退出，driver救援0。
- samples.csv共2184行、869个不同PID；与原退出probe集合及strict逐项相同。原时点867个OpenProcess error87、2个句柄signaled（sampler23372、GUI64464），均支持当时已观测身份退出；本次未重新查询可能复用的PID。**`full_descendant_tree_empty=null`仍保留**：不能证明未采样、短命或脱离的完整孙进程树为空。原lifecycle的`observed_not_yet_verified`是strict之前观察阶段标签，未改原件；最终接受范围来自strict与上述核对。

合作锁日志明确acquired／released by `v018-final-audited-soak`。父raw.log为空；实际原生输出在`audit/driver.raw.log`及GUI／sampler／seed日志，不把空外层日志当无证据。原报告、verdict、严格结果、事件、CSV、双快照、设置收据与全部来源／退出清单都保留，主要路径SHA在摘要。

结论为既定折扣规则下的资源及已观察退出范围通过。GUI严格预算、HTTP原median87.4<90、BT S2等既有性能限制不被这次浸泡消除；候选构建、frozen smoke、安装与发布仍需独立验收。
