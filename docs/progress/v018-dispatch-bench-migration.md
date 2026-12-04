# v0.18 百万队列驻留基准的独立诊断与工具迁移

2026-11-13，父代理授权；产品、正式pytest测试及既有时限保持冻结。仅迁移 `tests/tools/bulk_dispatch_bench.py` 的压力fixture，未修改其验收断言。本轮运行取得既有 `v014_benchlock.py` 合作锁 `v018-dispatch-g3`，完成后已释放，无并发测量。

## 1. 原失败与源码解释

原失败保留于 `C:/Users/lvgua/AppData/Local/Temp/og/v018-perf-final/dispatch/raw.log`，旧脚本第47行 `len(scheduler.tasks) == len(dispatch.task_ids) == 200` 失败。未把裸assert臆测成启动保护或媒体选择错误。

当前 `omnigrab/core/bulk_dispatch.py` 的 `resident_cap(limit)` 为 `max(4, 2 * max(0, n))`；`_quotas` 从 `scheduler.get_limits()` 读取平台并发，未设置的平台取2。旧bench两个Scheduler均传 `(0, {})`，所以百万条全部属于Instagram的fixture只能驻留4条，200总窗口不是绕过单平台配额的承诺。Dispatcher构造时startup_held默认空，`_prepare`不会自行给此批次加启动hold。

## 2. 正式反证：隔离DB副本、精确状态

工具：`C:/Users/lvgua/AppData/Local/Temp/og/v018-dispatch-g3-diag.py`；原始日志：同目录 `v018-dispatch-g3-diag.log`。

通过sqlite backup从capacity报告指向的原TXT数据库建立新副本 `v018-dispatch-g3-diagnosis/fresh.sqlite3`；APPDATA/LOCALAPPDATA/USERPROFILE全部指向独立临时profile，并用Python audit hook拒绝socket DNS/connect/sendto，不启动scheduler线程或下载。

实测8次tick均为tasks=4、task_ids=4，批次ready、pending=999996、claimed=4、hold为空、platform_holds={}、scheduler.platform_states={}、startup_held=[]。媒体options为images/videos双True，4个任务全queued，配额明确Instagram=4。由此确认是旧bench压力设置与当前平台配额契约不符。

## 3. 窄工具迁移

新增共享 `capacity_limits()` 返回 `(0, {"instagram": 100})`，仅用于该bench初始与恢复的两个Scheduler，使真实单平台驻留配额达到200。两个scheduler仍paused且均不start，因此没有开启真实高并发下载。保留原200驻留、暂停后清空/百万pending、暂停恢复原ID、完成/登录失败落盘、重启恢复相同ID及所有interrupted断言；不改总窗口，不改产品配额，不降低任何验收值。

100k GUI流程使用append_text而非place_links，保留原preview count=100000与显示源6行的断言，未按猜测改它。父代理已有LOCALAPPDATA隔离、系统字体目录和end_process退出改动全部保留。

该文件是独立CLI基准，名称不匹配pytest的test文件收集规则；全库文本检索未发现正式pytest用例调用它。此次工具迁移单列，不将其冒充两轮已通过的正式pytest产品源变更。

## 4. 完整新副本验收

执行器：`C:/Users/lvgua/AppData/Local/Temp/og/v018-dispatch-g3-complete.py`；新DB通过sqlite backup复制到 `v018-dispatch-g3-complete/input/dispatch-input.sqlite3`，不复用前次失败或诊断的已变更DB。

隔离三profile、Qt offscreen和系统字体；继承父代理的拒绝外网sitecustomize，原始stdout/stderr合并写盘，外层180秒超时。完整进程退出0、耗时11.567秒。

- 百万队列：resident_max=200，pause_resume_identity/restart_identity/interrupted_rescan均true，legacy_json_bulk_rows=0；分页first/middle/last分别1.165/27.507/51.518ms。
- 100k真实Qt粘贴：accepted=100000、表100行，输入0.153秒、导入4.890秒、heartbeat最大35.28ms。
- 原始日志：`C:/Users/lvgua/AppData/Local/Temp/og/v018-dispatch-g3-complete/raw.log`，SHA256 `d57c44fa9e7ce5a2e22b858a0f234036cce808146341860306c69daa46423e98`。
- 执行器退出/env记录：同目录 `launcher-result.json`。
- 完整报告：同目录 `bulk_dispatch_acceptance_hzcyiqrn/report.json`。

## 5. 来源与边界

源快照在临时根 `C:/Users/lvgua/AppData/Local/Temp/og/`：`v018-dispatch-g3-before-tool.json`、`v018-dispatch-g3-after-tool.json`、`v018-dispatch-g3-after-run.json`。558项映射的迁移差异只有该bench工具；完整运行前后差异为空。产品和正式测试没有因本轮改写。

工具SHA256：迁移前 `c4d6cd0425c078f36edcec6f180207351cfcf33f7f61ee06e7c05716637ecc25`；迁移后 `7092cdd55d39b37eea6e757edfce9c68fe988ad366a3dbe4af2d5f116ebe2ddf`。该文件Ruff与git diff --check通过。没有重新执行已通过的完整pytest轮次，没有构建/安装/连接真实平台或账号。
