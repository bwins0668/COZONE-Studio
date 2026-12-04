# 0.20 批次控制 G3

本轮已授权实施，非版本完成声明。范围仅 bulk_queue/bulk_dispatch/bulk_control、mw_bulk/bulk_dialog 与独立控制测试；不改 scheduler、普通队列、收据、版本号或 HEAD。不读真实账号/用户文件，不安装依赖。

## 运行期接口与兼容声明

新增 `BatchControlIntent(operation_id,session_epoch,store_generation,batch_id,action,platform=None)` 与 `BatchOperation(intent,outcome,phase,done,total,reason,batch_name)`，全部 frozen，仅运行期；action 为 hold_user/continue_user/retry。outcome 区分 requested/applied/skipped/stale/failed；完成事实不因晚到 UI 变化改写。

dispatcher 新增 session_epoch、submit_control、stop_retry_remaining、operation_snapshot；异步事件使用现 bulk_update 的独立 control 载荷，不修改旧 op 事件。Dialog 新增 batch_control_requested(batch,action,platform) 和 retry_stop_requested(operation_id)。旧 action/release_rows/resume_held、调度公平、所有 DDL、旧 bulk_ops 值、settings/tasks/waits/subscriptions/manifest/收据 schema 均不改变。

普通队列选中/可见/驻留范围继续包含 bulk-owned 行，走 G2 scheduler 原子身份接口，既有 dispatcher park/settle 保持；新批次平台门不替代单行控制。

## 步骤记录

1. 已静态复读 brief/control-contract-review 与真实 begin_op/step_op。确认平台限定 retry marked=False；整批 retry 才有旧持久断点。新停止事务须分别校验，不以缺 mark 假成功。
2. 首批正式测试建立用户原因释放、两种 retry 部分停止、旧 token/store 换代边界；先执行红阶段，随后实装。
