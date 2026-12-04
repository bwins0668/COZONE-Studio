# v0.25 托管媒体预算、入场轮转与长等待让位

预算独立树的最后代码提交为 `9750d0ffe4d176c05d962e0d0f2b655683991c2e`。最后串行定向回归实际 **302 passed / 92.75s**，外层 93.797s，退出码 0，source 726 文件、HEAD 和 17 项依赖前后相同。所有阶段使用既有每例 180s 门槛；没有扩大产品超时。

本报告覆盖预算独立树。字幕 `a53751c` 将在另一个组合树合并；完整 v0.25 收集、旧 TAIL 门禁迁移、编译与便携包交付由主线程继续验收。

## 用户行为与范围

- 默认总上限 0，原单任务和 BT 设置继续适用。设置增加总媒体 KiB/s、同优先级平台轮流入场、非 BT 至少 5 分钟的平台限流等待先让位。
- 一个窗口的媒体预算按确认的网页并发加 BT 并发固定分配；空闲名额不借出额度。有限额度永不以 0 解释成无限速，极低额度先减少可入场名额。
- 改总额或并发宽度时，旧任务保持本次分配；新入场暂缓，原进程真实退出且事件读取结束后应用。不会自动暂停现有任务。无限预算间的并发调整保留原行为。
- 总额指应用读取的媒体平均数据速率。API、清单元数据、协议开销、上传、OS/TLS 缓冲瞬时峰值、其它窗口或独立 CLI 不在范围内。
- 原生 MediaDownloader、gallery-dl 自己的 HTTP、yt-dlp 原生 HTTP/HLS/DASH 分片和 BT 下载各有真实本地验证。有限预算拒绝无法控制的外部网络下载方式；本地 ffmpeg 合并仍保留。
- 平台轮流只影响空名额的入场顺序；手动优先级和平台内 FIFO、窗口、账号、本机、平台并发和冷却门保持优先。原 sites 已有长等待让位继续存在；新选项扩展到其它非 BT 平台，cut 不触发让位。

## 实现与接口

`core/bandwidth_budget.py` 负责固定分配、原 owner 租约和只读状态；`core/download_policy.py` 将它接到 Scheduler 的原控制记录、退出观察和公平游标。租约在启动线程/Popen 前保留，迟到的 Popen、被删除任务和同 ID 替换均不能以终态行代替原进程退出。

工作进程只通过单次 Popen 环境副本得到分配；TaskOptions、原任务身份、cookies 和 tasks.json 格式没有预算字段。`engines/bandwidth_runtime.py` 的一个钱包被所有 MediaDownloader 实例及 SDK 原生读流共享。SDK hooks 在 finally 精确恢复原自有/继承属性。

yt-dlp 原生分片使用 SDK 的同一个 HttpQuietDownloader，多个线程因此不能把累计计数存在 downloader 实例上。当前按受控 HttpFD.real_download 的 thread-local 调用范围，在实际 Response.read 新返回字节处收费；重试/续传使用同一钱包，不再用相同或不同的起始时间推测字节差。清单/API 不在该读取范围。允许的是确切 SDK 类和方法身份，任意同名或自定义 subclass 不获放行；ExternalFD 直接 real_download 回退仍拒绝。

BT 在最终 session pack 上压低 download_rate_limit，保持本地网络同样受限；从真实 ses.get_settings 观察实际值的代码位于原 try/close 范围。一个有限预算 worker 拒绝第二个 BT session。BT 的等待反馈来自 peer.read_state 的 bw_limit，不从速度为零推断等待。

Settings 成功 load/save 后发布不可变的五项确认快照：global_download_kb、fair_platform_start、yield_long_waits、max_tasks、bt_slots。保存及发布按顺序完成，getter 不等磁盘锁、不做 I/O。MainWindow 使用这个纯 getter；设置成功后保留原 poke 路径。失败回滚期间，调度线程继续读旧快照，包含两类并发宽度。

Scheduler.budget_state() 返回 Mapping：phase、requested_bps、effective_bps、requested_slots、slot_limit、leased_slots、per_slot_bps、pending、reason、coverage。内部编号不进入用户文案。

TaskState.bandwidth_wait 是不持久化的独立 runtime dict：active/rate_bps/wait_seconds。接受响应要匹配原 State/Spec/attempt/proc；任务结束、新 attempt、暂停/取消不能把旧等待显示到后继。它不改变 WAIT、local_wait、错误或平台冷却。任务单元格和 tooltip 保留原详情并显示本机带宽等待；BT 的 0 秒含义是剩余时间未知。

## 实际红绿链

原件均在 `Temp/og/`，各轮运行前提交并冻结同一独立树；没有在运行期间修改该树。

| 原件目录 | 实际结果 | 证据与修复 |
| --- | --- | --- |
| v025-bandwidth-behavior-red-a | 3F / 10.26s | 两真实 worker 四个 64KiB 文件只用 0.1100s；下一真实进程仍同平台；普通平台 300s 等待不让出进程。 |
| v025-bandwidth-integrated-a | 28P 1F / 31.34s | 三行为红转绿；唯一失败是新 GDL fixture 把 URL 改 MP4 却保留 JPG 元数据。仅修 producer extension/type，保 payload/时间断言。 |
| v025-bandwidth-fragment-red-b | 3F / 2.92s | 真 HLS/MPD 两分片误拒 HttpQuietDownloader；同名假 HttpFD 又被放行。改确切类/实际方法身份，原负向保留。 |
| v025-bandwidth-integrated-b | 32P / 34.52s | native、GDL own、YT HTTP、HLS/MPD、BT、原速率与 GUI DTO 通过。 |
| v025-bandwidth-ledger-red-c | 2F 1P / 11.55s | 两真实并发 fragment 线程/同 downloader/相同 SDK 起始时间，32768 完整媒体字节仅付 16384；取消原例通过。 |
| v025-bandwidth-ledger-green-c | 11P / 21.11s | 原并发 payload、两端时间界、真实付费总量、取消和外部下载拒绝均过。仅控制 SDK 时间碰撞，钱包和外层计时仍真实。 |
| v025-bandwidth-feedback-red-d | 3F 21P / 0.69s | Web/BT 真实 TaskModel cell/tooltip 缺等待；旧无限进程数多于新宽度时 pending 被误作未知。 |
| v025-bandwidth-policy-regression-d | 134P / 25.06s | 新显示原红与旧调度、取消、控制、入场策略全部过。 |
| v025-bandwidth-settings-red-e | 1F / 3.58s | 实际窗口保存/重载/取消和真实写失败回滚已过，但实际调度线程在写盘期间读未保存的 99，磁盘仍为 9。 |
| v025-bandwidth-settings-green-e | 131P / 8.97s | 写失败期间调度线程只读已确认 9/true/true/max6/BT2，未保存 99/false/false/max1/BT4 不生效；含旧 core/local 契约。 |
| v025-bandwidth-lifecycle-red-f | 2F / 0.97s | 启动 callback 抛错后仍 RUNNING；真实 pipe 错后行终态而原进程仍活。保留未捕获线程 warning 和测试清理原进程事实。 |
| v025-bandwidth-final-small-g | 302P / 92.75s | 外围启动 guard 和原进程错误收尾后，所有新增及所选旧回归通过。 |

最后代码提交的回归还包含原 rate-debt 四例、TAIL 六例、旧 GDL、policy/reliability/cancel、v0.20 控制/progress/edge、v0.19 入场、audit2 core 和本地契约。原两 strict TAIL xfail 声明和断言保留，门禁迁移由主线程办理。

## 原件复核与 GUI

独立审计：`Temp/og/v025-bandwidth-independent-9750d0f.json`，SHA256 `db4a8799f1beb88dc32942579789a1024e7ebca71211ed9057c1a8ee8a674d5d`。逐轮重读实际 collection、3 阶段报告、session_finish/unconfigure、空 trace 和前后 map；12 个进程不是一次完整全套门禁。

17 个被额外观察的原 Popen 句柄均对上 PID/原句柄值并实际 reap/Close。旧 pipe 红例的测试清理确实杀了仍活的原进程；绿例的这些原进程在证据清理前已退出。没有把未额外观察的旧子进程也称为已核原句柄。

GUI 记录：`Temp/og/v025-bandwidth-settings-gui-9750d0f.json`，SHA256 `3b204e2ad900dda02104b14aba37138c8394519c95c28b91b79145ea5e77bd4b`。实际 MainWindow 设置入口、点击保存、磁盘重载、取消不改字节、真实 atomic replace 失败和原 rollback 都已验证；隔离 home guard 通过、禁止动作为空、孤儿为 0、app.exec 返回 0、原 handle 关闭、没有硬退出。

最终 720×720/DPR1 offscreen PNG 与已查看的 settings-green-e PNG 字节相同，SHA256 `ebaf1c8dd2950fb6057ea5aeba27e28b74a3402e4c102fe9cfb8fd7612b6183a`。字段、标签和保存/取消按钮完整。这里只验证该布局与实际窗口流程，不外推原生桌面或 highDPI。

## 保留的兼容与后续合并边界

RateLimiter 整类 AST 与 d5f 相同，原债务/取消修复未被覆盖。原 rate/Tail 测试、marker model、IG/common/GDL 文件与 d5f 的 canonical LF 字节相同。预算运行时环境不进入 TaskSpec；已有实际 roundtrip/原 options/cookies 字节断言。

旧 Settings JSON 用新 reader 的默认值和保存重载已测；旧 reader 只保存其已知字段，降级后新预算设置会丢失、旧版不提供此上限。这一旧 reader 事实来自现有字段过滤源码，当前定向回归没有把它宣称为真实降级 E2E。

字幕将按当前实际 MediaDownloader.fetch 路径合并验证；显式 metadata API 不计媒体预算。尚需在组合树证明已有 MP4 时仅大 VTT 请求/真实读字节与该钱包一致，并完成正常关闭、取消、迟回及旧 YT 回归。最终发行还须完整收集/分区、编译及新便携包验收。完成 v0.25 后停止继续推进版本。
