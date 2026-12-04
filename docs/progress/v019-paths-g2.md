# 0.19 流程三：保存位置与本机等待

2026-11-13：流程三后端与真实主窗集成定向验收完成；整体 0.19 发布、最终视觉和实物 frozen 构建尚未验收，不能据此声明 0.19 可交付。范围为路径 DTO、独立标准库 helper、非阻塞 Qt controller、纯内存等待投影，以及接收单新任务的原子撤回/取消接口。没有访问真实账号、平台或用户保存目录，没有安装包。

## 旧界面证据与本轮范围

已向 root 交付只读定位：原 `main-12` 仍待精确像素证据，现有状态栏 QLabel/QStatusBar 没有独立证明原要求的左缘 8px 与摘要动作尾部可达。未将实现对应或旧截图算作修复。原设置保存失败回滚已有正式测试，本轮新增预览不得冒称修复旧保护；保存失败后主窗 hook 不执行、既有任务路径不变的集成证据由 root 接续。

## 已实现接口（验证继续中）

- `describe_path(raw, platform_rule='', known_folder='') -> PathDescription`：只词法分类，目录状态始终 unchecked、writable 始终 None。UNC、设备、相对路径不会触发 backend。
- `ProbeRequest/ProbeResult`：有界 JSON DTO；独立 helper 仅允许证明映射为 HarddiskVolume 的本地卷根空间，固定设备根查询，绝不跟随用户子路径，也无 drive/UNC 回退。容量不能证明子目录或写入权限。
- `PathPreviewController.request(..., inspect_root=False)`：默认只排队词法结果；显式检查才启动 helper。一个运行句柄加一个合并最新请求，代次过滤、短 deadline、后台 kill/wait，GUI 无 wait/join。源文件 `-I -B` 自足引导；frozen 早期模式在全 app 启动前分派。
- `Scheduler.peek_wait_snapshot(ids)` 与 `local_wait_view.project(snapshot, ids)`：仅内存快照，保留多个同时生效的等待原因。验证保持为已有调度读取的缓存，时间戳与 known 标识明确；初次未知不能解释为账号无保持。
- `request_local_recheck(ids)`：只过期 queued 的 root/disk 探测缓存，不 wake、不执行探测、不解除任何保护；下一普通调度回合仍遵守所有门禁。不是“立即开始”。
- `withdraw_queued(expected)`：锁内比较 TaskState 身份、queued、从未开始、无进程/刷新/工作线程；只返回实际摘除的 ID，不调用 remove/cancel、不操作文件。UI 只能传本次 added 对象，requeued 不得撤销。

## 已发生的定向红绿证据

首次新测试矩阵：38 passed、3 failed、1 error（0.89s）。其中真实新接口边界为 `withdraw_queued({'missing': None})` 访问空对象；已增加明确缺失拒绝。其余两失败是测试将实际 dict 当 set，teardown error 是测试全局 stat 拦截影响框架后台线程，已收窄成目标用户路径拦截。没有将夹具错误算作产品问题。

修正后 `test_v019_path_preview.py + test_v019_local_wait.py`：41 passed / 0.74s。`test_v019_path_controller.py` 首批：9 passed / 1.10s。真实子进程来自临时 helper，验证 timeout kill、close/cancel 返回、latest generation、最大一运行进程、一个 pending、输出上界与身份拒绝。全程临时三 profile，未跑全套/性能负载。

## 尚未完成

冻结实物 EXE helper 与最终小屏 UI 由后续构建/集成验收，不拿源模式替代。标准库无法证明任意子目录/reparse 安全，始终明确未检查；未知映射不回退探测。服务边界针对主窗持有并复用的单个 controller，关闭时 root 已接显式 close；不是给任意数量独立 controller 的全局进程配额声明。

## 后续边界红绿与接缝

controller 启动工厂抛 RuntimeError 的正式新反证先得到 1 failed / 10 passed（4.18s），同时捕获服务线程未处理异常；边界统一转为 error 响应，服务可处理下一请求。QObject 真实 deleteLater→flush→事件泵测试证明关闭并结束自己的 helper，不再晚到访问 Qt 对象。

协议补充矩阵先得到 7 failed / 26 passed（0.58s）：布尔/负数代次、非字符串 identity、NaN 时间、不完整容量状态均未严拒。修正身份/版本/字段、有限时间、完整容量与 scope 一致性，并禁止 JSON NaN。helper 仍不能断言目录或可写。

合并上述两组及冻结早期分派的 `sys.frozen` 源级模拟、QueryDosDevice/GetDiskFreeSpaceEx 的 ctypes 假 API 范围核验：64 passed / 1.77s。后者明确查询 `\\?\GLOBALROOT\Device\HarddiskVolume5\`，不使用用户 Z: 子目录；非实物 frozen 构建证明。

root 追加的接收单取消接口为 `cancel(task_id, *, expected=None, intent_id=None) -> bool`；撤回为 `withdraw_queued(expected, *, intent_id=None) -> tuple[str,...]`。身份与显式动态 intent token 同锁检查，进程控制在锁外。新同对象换 token、缺 marker、原生 kill 阻塞时锁仍可取得等反证在 `test_v019_local_wait.py`：20 passed / 0.51s。动态 token 不进入任务格式。

GUI 在 retry 返回之后才赋新 token 的间隙已报 root/G1，root 授权后新增 `retry(..., intent_id=None)`，在原有锁内 requeue 成功后写 marker；`try_add(..., intent_id=None)` 同锁查重、写新 marker、插入，通知/refresh 均在 token 可见后发生。G1 接传参并移除事后赋值。event/barrier 测试将旧取消线程放在真实 `_requeue` 中途，证明它等待同锁后因旧 token 被拒绝；普通重试保留 token，早退不改 token，均不持久化。相关 local_wait + 旧 bulk_index 68 passed / 0.69s。

旧 `test_scheduler_cancel.py + test_scheduler_reliability.py + test_scheduler_bulk_index.py`：67 passed / 14.43s，覆盖原真实进程树取消、可靠性与索引，不改变原门禁。相关产品与新测试 Ruff 通过。

新投影反证先 1 failed / 0.41s：两 Sites 域名同一截止时间被错误合并为一条通用冷却原因。纯投影改为显示域名、队列/保存位置按其自身 scope 合并，未动实际冷却行为，最终 local_wait 25 passed / 0.43s。DTO 字段没有扩展。

`test_v019_path_e2e.py` 两条真实 MainWindow→调度→loopback worker 流程首跑 2 passed / 3.75s，原始日志 `C:/Users/lvgua/AppData/Local/Temp/og/v019-path-e2e-first.log`。仅复用原 world 夹具搭建假 HTTP，没有调用旧测试函数。Pinterest 输入经真实 controller/admission 创建 added 收据与 intent token，GUI 的 root_available 被失败替身禁止；根不可用后实际进入本机等待，显式复查保留队列暂停、Pinterest 冷却与 Instagram 真实假 guard；本机恢复仍等冷却，随后实际 gallery-dl worker 经 loopback 保存完整预期图片字节。所有生产根探测线程 ID 均非 GUI。另一条使用临时假 Cookie 与真实 guard 持有文件，根恢复后 Instagram 仍停在 VERIFY_GATE，平台请求为 0。

root 已接主窗关闭第一步骤：先标记 experience_closed，再 controller.close/path.close，随后停止其它后端；GUI 不等待线程/进程结束。单个主窗复用一个路径 controller，QObject destroyed 自动关闭也已反证。

## 收束定向证据

七文件矩阵（4 个本轮 path/wait/controller/e2e 文件 + 3 个旧 scheduler 文件）：140 passed / 19.01s，实际进程 exit 0。原始日志 `C:/Users/lvgua/AppData/Local/Temp/og/v019-path-g2-final.log`。未运行全套、benchmark 或真实平台请求。之后只增加两条真实 `_tick` 选中对象竞态：暂停在 refresh 前，分别撤回/同 ID 替换，证明旧对象既不调用 owner refresh（Cookie 读取入口），也不启动 worker；扩展后 `test_v019_local_wait.py` 27 passed / 0.46s。该后补测试未改产品，不把两个不同轮次冒称一个 142 项运行。

目前没有发现本组阻塞集成的问题。保留的边界是：目录/子路径/写入权限始终未验证；容量只属已证明本地设备卷根；默认 preview 不作实际访问；snapshot 的验证保持是最后已观察的内存快照而非主动检查；显式 recheck 只是受理本地缓存过期，不保证立刻恢复，更不清任何平台保护。新 UI 的最终布局、旧 main-12 精确像素要求与实物 frozen helper 仍需后续各自证据。

## root 界面只读交叉审查（后续授权）

本阶段只读 `input_experience.py/input_details.py/onboarding.py/settings` 接缝；没有修改 root 产品文件。独立反证位于 `tests/test_v019_experience_review.py`，临时三 profile、真实 MainWindow/FnWorker/Qt queued bridge，未跑重负载。

- 取消按钮实际 red：FnWorker 传入 stop callable，UI worker 却用 `stop.is_set()`，真实 done 错误为 `AttributeError: 'function' object has no attribute 'is_set'`，首项前失败。关闭 pending FnWorker 又调用不存在的 `worker.stop()`，真实 close 抛 AttributeError。原始 `Temp/og/v019-experience-review-red.log`；root 已窄修 `stop()` / `worker.cancel()`。
- 保存文件旧信号真实 red：生产 `_on_file_saved` 发出 queued bridge 后、GUI 递送前替换同 ID TaskState，新对象属于新 intent；旧 receipt 仍误接受旧文件事件，因为槽只查被捕获旧对象的 marker，未比对 scheduler 当前 dict 身份。原始 `Temp/og/v019-experience-file-identity-red.log`（1 failed / 0.83s）。root 已增加事件 token + 当前对象同时匹配。首轮误把 hook 写为 `_index_file` 的夹具失败不算产品发现，正式证据已改为实际 `_on_file_saved`。
- 批次计数真实 red：实际 `_input_bulk_receipt` DTO 为 accepted/duplicates/rejected/invalid_records/undecided，视图仅查 rejected_urls/refused，漏显示拒绝链接数。直接实际 adapter 传 accepted=2/rejected=1/invalid_records=1，视图有接收 2 与问题记录 1，却没有暂不能接收 1。G1 同时新增 stale-intent 保护后，夹具补真实 file_results 字段，仍精确复现漏计（1 failed / 0.77s）；没有删除/绕过新的 intent 保护。
- 首用恢复真实 red：已有 BulkQueue 数据先于主窗创建，同步 `_init_bulk` 已知非空 `_bulk_held`，延迟 dispatcher 初始 summary 递送，50ms 帮助判断却仅看全零 summary，错误显示新手帮助。没有清任何恢复保持；问题是恢复状态被误当 fresh。节点 `test_existing_held_bulk_suppresses_first_use_before_summary_arrives`，原始 `Temp/og/v019-experience-review-third.log`。root 已将同步已知恢复状态纳入判断。
- 成功反证：旧取消成功回调不修改新收据；真实 pending worker close 后晚到结果不改状态；path timeout/error UI 保持未知并提供重新检查/修改位置；真实 SettingsDialog 保存 OSError 时不调用新增主窗设置 hook，生效路径、面板路径、queued/running spec 路径均不变。第三轮 7 passed，另两失败如上；root 补 rejected 真实字段 fallback 和已知恢复判断后，九条独立反证整组最终 **9 passed / 2.44s，exit 0**，原始 `C:/Users/lvgua/AppData/Local/Temp/og/v019-experience-review-green.log`。

G3 文件批次收据只有 batch_ids 的等待投影缺口已静态交 root/G3；root 已授权 G3 从 dispatcher 的既有锁内发布纯内存 batch→IDs 映射，避免 GUI 查数据库或遍历 mutable resident。本组未跨写 dispatcher，也未把尚未执行的文件批次等待反证算作通过。

## 受理初查与锁内插入之间的赢家竞态：原子观察入口

root/G1 已保留真实 GUI 两条 red（`Temp/og/v019-admission-race-two-red.log`，2 failed / 0.99s）：编辑器初查没有 active 后、try_add 前另一个来源加入同 runtime URL，原 try_add 只返回 None，导致“已在队列”收据缺 task ID；若是同账号不同页面还误清当前页文本。本组本轮不编辑 GUI，也没有把新增 API 不存在的失败冒称为这两条真实 GUI 根因反证。

经 root 确认并释放独占时段后，本组仅实现 scheduler 原子结果与纯调度测试：

- frozen `TaskAdmission(created: bool, task_id: str, url: str)` 只含不可变值；`Scheduler.admit(spec, priority=PRIORITY_NORMAL, *, intent_id=None)` 返回同一次锁内查重/插入观察。已有 owner 返回其实际 id/url，不改旧 spec、priority、FIFO 或 intent，不通知、不 wake。
- 私有 `_admit_task` 复用原 TaskState 建立、intent 戳、插入以及锁外 on_change→wake 顺序；只在私有 created 分支返回 TaskState。旧 try_add 的签名、成功 TaskState/冲突 None、callback 异常传播与“callback 抛错后不继续 wake”行为保持。
- 快照不是 owner 继续存在的承诺。即使锁外 callback 改 URL 或移除任务，观察结果仍保留决定发生时的 id/url；GUI 不持外层锁，不在 None 后重新 find_active 假装同次观察。G1 接线将以 snapshot URL 比 editor/paste identity：同页重复可清并带真实 ID；不同页保持 busy_other_page 与原文。

`tests/test_v019_scheduler_admission.py` 先新增15节点，原产品 **13 failed / 2 passed / 0.49s**；失败是新 API 缺失，2条旧接口兼容已通过。实现后与旧 `test_scheduler_bulk_index.py` / `test_v019_local_wait.py` 合组 **87 passed / 0.82s**；补默认无 intent/不持久化2条后，最终三文件 **89 passed / 0.79s，exit0**。原始日志 `Temp/og/v019-scheduler-admission-red.log` / `-green.log` / `-final.log` 分开保留。Ruff 和 git diff --check 均通过。未全套、构建、修改 HEAD、接触真实 Cookie/路径或请求平台；fixture 停用真实 scheduler loop，测试仅内存与有界线程竞争。

新增17个完整 nodeID（固定文件前缀 `tests/test_v019_scheduler_admission.py::`）：

1. `test_admission_is_a_frozen_value_with_the_created_identity`
2. `test_existing_other_page_returns_its_locked_url_without_mutation[queued]`
3. `test_existing_other_page_returns_its_locked_url_without_mutation[running]`
4. `test_existing_other_page_returns_its_locked_url_without_mutation[paused]`
5. `test_two_concurrent_admissions_report_the_same_winner`
6. `test_creation_callback_runs_unlocked_and_cannot_change_the_observed_snapshot`
7. `test_terminal_record_does_not_take_active_ownership[done]`
8. `test_terminal_record_does_not_take_active_ownership[failed]`
9. `test_terminal_record_does_not_take_active_ownership[canceled]`
10. `test_terminal_record_does_not_take_active_ownership[need_login]`
11. `test_terminal_record_does_not_take_active_ownership[need_verify]`
12. `test_old_try_add_keeps_taskstate_or_none_and_callback_before_wakeup`
13. `test_default_call_does_not_create_or_persist_an_intent_marker[try_add]`
14. `test_default_call_does_not_create_or_persist_an_intent_marker[admit]`
15. `test_callback_error_preserves_insert_and_does_not_emit_a_later_wakeup[try_add]`
16. `test_callback_error_preserves_insert_and_does_not_emit_a_later_wakeup[admit]`
17. `test_admission_reads_no_cookie_guard_path_or_network`

实际并发测试由 barrier 同时放行 profile/reels 两线程，恰一个 created、两个结果同 winner ID/URL，且仅一次 callback/wake；锁外 callback 测试用另一线程取得同把 scheduler 锁并改 URL/删除原对象，证明不是同线程 RLock 重入假阳性。终态不占 active，QUEUED/RUNNING/PAUSED 都保留正确原页观察。旧行为和默认参数未降低 oracle。

本组稳定范围 SHA256：`omnigrab/core/scheduler.py` = `08AE5116533BDBA973DBAB65CCF125E7B5BD487D1A0EA9249468CB50C12ECDFF`；`tests/test_v019_scheduler_admission.py` = `58145D7DC46059403B4D32A64C47549CE59EB49EE5A577CED6A44AF32E601435`。已通知 root/G1 API 稳定与 pytest 时段结束。后续 GUI 两条反证须由 G1 接线后实际复验，89项不能替代其成功证据。本组停止 scheduler/tests 编辑及所有 pytest/Qt，等待只读 GUI diff 审查授权。

## DONE 历史重排的第二个竞争入口

上轮只读交叉审查发现：若请求页已有 DONE 历史，GUI 即使初查 active 为空，也可能在 Cookie 配置读取期间被另一来源抢入同 runtime 页；后续 `_past_task` 命中旧 DONE 后走普通 retry，绕过新 admit。root/G1 在真实主窗用 same/other 两页均实际复现 **2 failed / 0.99s**（`Temp/og/v019-done-readmission-two-red.log`）：旧 history 已变 QUEUED，并有两个不同真实 ID/URL 的 active task；不是 Cookie/prefs stub 自身失败。本组没有改 GUI。

经 root 确认接口并释放独占时段，新增 `DoneReadmission(outcome, task_id='', url='')` 与 `Scheduler.readmit_done(expected, *, expected_url, options, priority=PRIORITY_NORMAL, intent_id)`。结果只能为 requeued/existing/stale，不把重排伪称 TaskAdmission.created，旧 try_add/TaskAdmission 17项保持原断言与字节。expected_url 是旧 DONE 原 URL 的捕获值，候选要求同对象、仍 DONE、仍原 URL；实际 active/runtime 查重使用既有纯 normalize，因此兼容请求的等价拼写。

- 锁内先看实际 active 赢家并复制 id/url；已有 owner 不改 history、options、token、FIFO，不刷新、不通知、不 wake。
- 无赢家且候选仍有效，复用原 TaskState、TaskSpec 与 ID；同锁 `_requeue`、深拷 options、priority、stamp、队尾及 `_refreshing`/readmission 预约。调度初选和最终启动均尊重此对象的预约，期间旧 `_refresh` 不再对 live spec 重入。旧默认无预约路径保持。
- owner refresh 在锁外操作 detached spec；提交前核对 TaskState/TaskSpec/id/live URL、intent、attempt epoch、membership episode 与本次 reservation。通过后逐字段提交回原 TaskSpec；**构造 requeued 历史快照与释放 hold 在同一锁内**。稍后的移除/换意图只抑制旧通知或 wake，不能把已提交事实改报 stale。
- `_requeue` 统一推进动态 `_attempt_epoch`，不进入 JSON，捕获真实 cancel→retry(不传 intent，保留同 token) 的 ABA；既有 `_task_positions` 则捕获 remove→restore 同一 TaskState/spec/token/epoch 的 membership ABA。候选变化或提交前失效返回 stale/空ID，不自动新建，不把旧副本写进新意图。已经开始的锁外读取无法撤回，晚结果会被丢弃。
- on_change 与 wake 均锁外，原 callback 抛错的传播/后续不 wake 行为保持；refresh 异常按旧策略记日志，finally 总会回收本次 hold/counter。

新增纯调度文件 `tests/test_v019_done_readmission.py` 最初24项：缺 API **23 failed / 1 passed / 8.74s**，唯一通过是原 retry 默认兼容；这只是新接口缺失证据，不冒充上述 GUI 两条竞争根因。首次实现24P0.46s，补真实默认 retry ABA/刷新入口前变化后合组117P0.97s。

root 独立审查还提出三个精确边界，本组先用真实 Event/锁退出控制得到 **3 failed / 0.44s**（`Temp/og/v019-done-readmission-commit-aba-red.log`）：同对象重新入表时旧副本仍能提交、on_change 后换 token 将已提交事实误报 stale、hold 释放后一瞬移除又被误报 stale。补 membership/reservation 与同锁捕获历史观察后四文件120P0.93s。随后原 live spec 在 refresh 中改 URL+reindex 的单项先 **1 failed / 0.40s**（`Temp/og/v019-done-readmission-live-url-red.log`），增加 live original_spec.url 检查后通过。

最终完整定向四文件：

- `tests/test_v019_done_readmission.py`：32项，覆盖同 ID/spec 复用与原子队尾、同/异页赢家、删除/替换/改 URL/非 DONE、三 active 状态不夺权、真实 tick 不提前刷新/启动、refresh 中取消/暂停/关闭/换 token/spec/URL、两种实际 ABA、refresh 前失效、提交后历史观察、锁外 callback/refresh、异常回收与旧 retry 默认。
- 原 `tests/test_v019_scheduler_admission.py` 17项、`tests/test_scheduler_bulk_index.py`、`tests/test_v019_local_wait.py` 共89项：原 oracle 未降。
- 合计 **121 passed / 0.94s，exit0**，原始 `Temp/og/v019-done-readmission-api-final-02.log`。之前各红/中间绿分开保留，最终数不拼接为其它全套。Ruff / diffcheck 均通过。未运行全套、Qt、真实平台、构建或修改 HEAD。

本组稳定源码 SHA256 `omnigrab/core/scheduler.py` = `AB00F2E62231B54083C65567D8C0C70B79DE5752B9AA05CEB50AE4DD650939FB`；新 DONE 测试 = `D672C907F63055EDD800A0462C37CE53AEBF6E47C8916E0C997F8E3FDEBB1935`；原 admission 测试仍 `58145D7DC46059403B4D32A64C47549CE59EB49EE5A577CED6A44AF32E601435`。已向 root/G1 明确释放独占 pytest；G1 后续 GUI接线不得再无 token 地 move_to_back，existing 复用同页/异页语义，stale 保留输入。真实 GUI DONE 两条最终绿尚由 G1后续提供，API121项不能替代它。本组只补此自有文档后即停止所有产品/测试编辑和运行。


### DONE 新增32个精确 nodeID

以下由现有测试文件 AST 与静态状态字符串解析得到，仅列名，不新增或重跑 collection/pytest：

1. `tests/test_v019_done_readmission.py::test_readmission_preserves_state_and_spec_identity_and_moves_to_tail_atomically`
2. `tests/test_v019_done_readmission.py::test_other_owner_wins_without_changing_the_done_candidate[https://www.instagram.com/readmission_test/]`
3. `tests/test_v019_done_readmission.py::test_other_owner_wins_without_changing_the_done_candidate[https://www.instagram.com/readmission_test/reels/]`
4. `tests/test_v019_done_readmission.py::test_changed_candidate_is_stale_and_is_never_replaced_with_a_new_task[removed]`
5. `tests/test_v019_done_readmission.py::test_changed_candidate_is_stale_and_is_never_replaced_with_a_new_task[replacement]`
6. `tests/test_v019_done_readmission.py::test_changed_candidate_is_stale_and_is_never_replaced_with_a_new_task[url]`
7. `tests/test_v019_done_readmission.py::test_changed_candidate_is_stale_and_is_never_replaced_with_a_new_task[failed]`
8. `tests/test_v019_done_readmission.py::test_changed_candidate_is_stale_and_is_never_replaced_with_a_new_task[canceled]`
9. `tests/test_v019_done_readmission.py::test_changed_candidate_is_stale_and_is_never_replaced_with_a_new_task[need_login]`
10. `tests/test_v019_done_readmission.py::test_candidate_already_active_returns_its_owner_snapshot_without_restamping[queued]`
11. `tests/test_v019_done_readmission.py::test_candidate_already_active_returns_its_owner_snapshot_without_restamping[running]`
12. `tests/test_v019_done_readmission.py::test_candidate_already_active_returns_its_owner_snapshot_without_restamping[paused]`
13. `tests/test_v019_done_readmission.py::test_a_real_tick_cannot_refresh_or_start_while_detached_refresh_is_pending`
14. `tests/test_v019_done_readmission.py::test_late_detached_refresh_cannot_write_to_a_changed_owner_or_notify_it[removed]`
15. `tests/test_v019_done_readmission.py::test_late_detached_refresh_cannot_write_to_a_changed_owner_or_notify_it[replacement]`
16. `tests/test_v019_done_readmission.py::test_late_detached_refresh_cannot_write_to_a_changed_owner_or_notify_it[token]`
17. `tests/test_v019_done_readmission.py::test_late_detached_refresh_cannot_write_to_a_changed_owner_or_notify_it[cancelled]`
18. `tests/test_v019_done_readmission.py::test_late_detached_refresh_cannot_write_to_a_changed_owner_or_notify_it[spec]`
19. `tests/test_v019_done_readmission.py::test_late_detached_refresh_cannot_write_to_a_changed_owner_or_notify_it[url]`
20. `tests/test_v019_done_readmission.py::test_late_detached_refresh_cannot_write_to_a_changed_owner_or_notify_it[paused]`
21. `tests/test_v019_done_readmission.py::test_late_detached_refresh_cannot_write_to_a_changed_owner_or_notify_it[shutdown]`
22. `tests/test_v019_done_readmission.py::test_callback_and_refresh_are_both_outside_the_scheduler_lock`
23. `tests/test_v019_done_readmission.py::test_cancel_then_ordinary_retry_is_detected_even_with_the_same_object_spec_and_token`
24. `tests/test_v019_done_readmission.py::test_remove_then_restore_same_object_is_a_new_membership_episode`
25. `tests/test_v019_done_readmission.py::test_post_commit_callback_cannot_rewrite_the_completed_admission_observation`
26. `tests/test_v019_done_readmission.py::test_commit_and_hold_release_capture_observation_before_any_later_membership_change`
27. `tests/test_v019_done_readmission.py::test_a_changed_owner_before_refresh_entry_is_not_passed_to_the_hook[remove]`
28. `tests/test_v019_done_readmission.py::test_a_changed_owner_before_refresh_entry_is_not_passed_to_the_hook[token]`
29. `tests/test_v019_done_readmission.py::test_a_changed_owner_before_refresh_entry_is_not_passed_to_the_hook[spec]`
30. `tests/test_v019_done_readmission.py::test_refresh_failure_is_logged_without_leaking_the_admission_hold`
31. `tests/test_v019_done_readmission.py::test_callback_failure_releases_hold_and_preserves_legacy_exception_order`
32. `tests/test_v019_done_readmission.py::test_ordinary_retry_keeps_its_default_contract`

### 本组运行口径纠正

本组给 root 的一条消息中“和230无关旧scheduler矩阵”混入了此前日志抽屉保存高度230像素的语境；**没有本组230项旧scheduler验收轮**，无此轮命令/log/时长，不能补造。准确最终命令为：

```
C:/Users/lvgua/AppData/Local/Temp/og/venv-test/Scripts/python.exe -X utf8 -m pytest tests/test_v019_done_readmission.py tests/test_v019_scheduler_admission.py tests/test_scheduler_bulk_index.py tests/test_v019_local_wait.py -q -p no:cacheprovider -n 0
```

原始输出 `C:/Users/lvgua/AppData/Local/Temp/og/v019-done-readmission-api-final-02.log`，121P / 0.94s，实际 exit0。此前89P / 0.79s来自较早 TaskAdmission 阶段的三文件运行 `v019-scheduler-admission-final.log`，不是同轮额外89项；117P/120P又是本轮逐项补反证前的中间运行，不相加。最终记录有 post-run产品/测试SHA，且本组在运行期间没有另改产品，但没有本轮完整source/dependency before-after快照，因此不将其写成已独立证明全树零漂移的冻结完整门禁。后续root新候选全量source快照及完整phase应另行证明。

## 非法 detached 身份的故障政策补齐（独立小轮次）

G1 在 GUI接线后只读指出：refresh hook 若仅改 detached.id/url、live owner 仍有效，原防御分支在已 requeue 后报 stale/空ID并释放 hold，会留下可运行 QUEUED 项而让 GUI显示0受理。正常主窗 `_refresh_spec` 不修改 id/url，但此分支的返回分类与实际队列状态确实不一致；前32项没有覆盖，不能倒推为已验证。

root 释放新独占纯调度时段后，本组新增正式2参数反证：

- `tests/test_v019_done_readmission.py::test_invalid_detached_identity_discards_the_whole_refresh_but_reports_real_readmission[id]`
- `tests/test_v019_done_readmission.py::test_invalid_detached_identity_discards_the_whole_refresh_but_reports_real_readmission[url]`

两项先 **2 failed / 0.45s**，原始 `Temp/og/v019-done-invalid-clone-red.log`。修复政策严格限定：live仍 current 时，非法 detached 身份视为 refresh 错误，**丢弃整份 clone**（包含故意污染的 out_dir、Cookie 和 max_items999），保原 TaskState/TaskSpec/id/url 与已经准备的 options7，锁外记日志，并返回真实已提交 requeued 历史观察；live 已失效仍由原 guard 返回 stale，不回滚他人的意图。

新反证还以另一个真实线程取得 scheduler 锁，证明错误日志回调没有跨锁；检查原对象身份、准备选项、通知/wake、hold/counter回收。原17+32项 oracle 未放宽。最终同一完整四文件命令仍为上一节所列，**123 passed / 0.98s，actual exit0**，原始 `C:/Users/lvgua/AppData/Local/Temp/og/v019-done-invalid-clone-final.log`；这是新34项 + 原89项的本轮结果，不与前121或其它中间轮相加。Ruff与diffcheck通过；未Qt、全套、构建或改HEAD。

本轮稳定 SHA256：scheduler `53F37752151649DAF552076FD7580D2339C10B177110048DBBA6AC2133455CE2`；DONE34测试 `58E4FA31F8769B8AF40F087FA6CBD8208312049F1EBBC0CA2D78FCA24C151B84`；admission17测试仍 `58145D7DC46059403B4D32A64C47549CE59EB49EE5A577CED6A44AF32E601435`。已明确向 root/G1 释放独占pytest与产品编辑；本组只补此文档即停止写入/运行，完整候选来源与最终GUI矩阵由后续独立门禁给出。

## Windowed helper 二进制 stdin 的真实管道反证与最窄修复

root 在候选3f0串行B结束后明确解冻本组 `core/path_preview_worker.py`、`test_v019_path_preview.py` 与本进度文件，授予单独定向pytest时段。没有修改全局 `_ensure_stdio`、旧 worker 协议、其它组产品/测试或HEAD。

已有 source/fake-frozen 早期分派测试只设置 sys.frozen，仍持有正常 TextIOWrapper stdin，未触及 windowed 重开流。新正式子进程 wrapper 先保活六个 original_streams（防 GC 关闭真实继承 fd），再将 sys.stdin/__stdin__/stdout/__stdout__/stderr/__stderr__ 全置 None，走真实 `__main__.main --path-preview-helper` 和 `_ensure_stdio`，不 stub 入口或换 BytesIO。真实 Popen stdin/stdout/stderr pipes，-I -B 自足ROOT，无PYTHONPATH依赖，profile继承测试隔离；5秒原Popen句柄上限，超时只终止本进程句柄。本轮所有子进程均正常退出，无超时/强杀。

wrapper 的审计拒 Qt/gui/engine/settings/Cookie 导入、socket/子进程、文件路径写入；仅允许 fd0/1/2 标准流重开。stdout保持真实产品协议，stderr仅允许wrapper一行 `OG_PATH_STDIO` 结构审计记录（678字节），测试严格解析、拒其它行，并核验 loaded modules / forbidden attempts 均空、stdin 是无buffer属性的 BufferedReader、fd0/1/2均被真实重开。不能把该唯一诊断行说成产品stderr空或隐藏异常。

有效 UNC inspect 请求先正式 **1 failed / 0.56s**：stdin重开为BufferedReader，helper固定读取sys.stdin.buffer而caught AttributeError→child exit2/stdout0。子进程 PID61764 / 原handle752，0.079s内正常结束；原始 `Temp/og/v019-helper-stdio-red-01.log`，目录同名 `/valid_unc` 保存events.jsonl、stdout.raw、stderr.raw及6声明源码scope before/after SHA。请求168字节，SHA `c2d99a15cf87aba2c04dfd49df9a950306a82ac0c624e2aa3f1130307d26d654`。

修前 oversized 与 bool-generation 负例先 **2 passed / 0.64s**（`v019-helper-stdio-reject-before-01.log`及同名case目录），均exit2/无stdout，不能将“所有输入都坏了”当拒绝策略正确。最窄产品修复仅改helper读取为 `stdin=getattr(sys.stdin,'buffer',sys.stdin)` 后按原MAX_WIRE_BYTES+1读；全局ensurestdio仍为stdin重开binary，旧worker依然用os.read，输出/DTO/audit/早期分派不变。

新增三个精确 nodeID：

1. `tests/test_v019_path_preview.py::test_windowed_helper_reopens_real_pipe_streams_without_application_imports[valid_unc]`
2. `tests/test_v019_path_preview.py::test_windowed_helper_reopens_real_pipe_streams_without_application_imports[oversized]`
3. `tests/test_v019_path_preview.py::test_windowed_helper_reopens_real_pipe_streams_without_application_imports[bool_generation]`

最终完整命令：

```
C:/Users/lvgua/AppData/Local/Temp/og/venv-test/Scripts/python.exe -X utf8 -m pytest tests/test_v019_path_preview.py tests/test_contracts_v014.py::test_a_real_long_worker_stops_on_request_and_exits_cleanly tests/test_contracts_v014.py::test_a_real_worker_reads_its_spec_with_os_read tests/test_contracts_v014.py::test_read_spec_stops_at_a_whole_json_line tests/test_contracts_v014.py::test_the_control_reader_uses_os_read_and_stops_at_eof -q -s -p no:cacheprovider -n 0
```

仅产物路径环境 `OG_V019_PATH_STDIO_EVIDENCE=C:/Users/lvgua/AppData/Local/Temp/og/v019-helper-stdio-green-01` 保留新三case证据，不改变产品行为。整路径模块+旧真实worker源码/缺失stdio、真实read_spec管道、line/control相关节点合计 **44 passed / 2.44s，actual exit0**；原始 `v019-helper-stdio-green-01.log`。有效请求内容与red完全相同，green子PID39540 / handle812 / exit0 / stdout478字节，返回identity/generation/原UNC路径、unchecked/none/unc；两个负例仍exit2/stdout0。

各case scope严格比较6文件（__main__、path DTO、helper、worker_proc及两个相关测试文件）前后SHA，均 unchanged；这是明确有限范围，不冒称全595文件/17依赖完整冻结门禁。raw child events含PID/原handle/exit/timedout/字节数与scope结果，SHA manifests单独落盘，所有失败前也先保留原始数据。

Ruff / diffcheck通过。本轮稳定SHA：helper `C6B42C8D3335CBA0D3D0F331B72754ABFC04CDA50D02EEA93DA6A529BEB27A48`；path_preview测试 `9EDA4679D6B46ABF0543F61A0F5EF68C68681092F6A56621C9828931617C4323`。__main__仍 `E60EEAE3CD262B4373700B2AF23A1B3E8A24C01A9AE484E98EFE6BD09C0CA180`，worker_proc仍 `BADB440AC8D7AF34C7C21360E3A3CF4712A2031BE6FC9187EF896406D7B4D101`。本组已向root释放独占时段，仅补此记录即停写停测。

这仍是**source进程对windowed标准流的真实管道模拟**，不是已构建full/lite EXE。实际两变体的 frozen helper 协议检查仍必须后续执行；既有候选3f0串行B的绿也不覆盖此新产品补丁字节，不将该旧结果改写为最终新候选验收。
