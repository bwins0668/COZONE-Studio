# 0.20 控制接口只读评估

状态：以下保留实施前的接口评估；0.19已完成交付，0.20正在实施及定向审计。运行期DTO、prepare/apply/poll、owner/member/attempt校验及后台控制已实现，实际签名与证据见task_control.py、scheduler.py及v020-integration.md。本文候选接口名称不替代实际代码；0.20完整门禁仍待完成。

## 固定范围与身份

一次任务操作必须捕获点击时的所选、当前筛选的全列表（包含未滚动行）或主列表驻留任务，不重新查询后来筛选，也不扩到后来新建的同URL任务。空选择始终是零项。全局/平台后续派发门属于持续规则，另外表达，不假装成一次任务ID快照。

候选值契约包括ActionScope、TaskControlRef、ActionRequest、ActionItem，具体签名开工前统一。公开值只含任务ID、对象身份token、membership episode、attempt epoch、intent、捕获状态和显示快照，不含Qt、Cookie或Settings。执行侧私有绑定需保原TaskState/TaskSpec并做is检查：现_TaskMap同ID原地替换时_task_positions不变，position单独不能证明对象身份；attempt epoch只在_requeue推进，也不能独立识别新对象。原对象移除再恢复、cancel后默认retry仍同intent均要有反证。

保留旧selected快捷键对批量驻留行的能力，不能悄悄丢掉bulk-owned行；普通调度与批次控制的接缝开工时明确归属。若某新范围确有限定，必须显示排除数量，不改变旧默认行为。

## 受理事实与停稳状态

逐项outcome为applied/requested/skipped/stale/failed，计数从真实结果派生。applied只表示已提交转换，继续/重试落实为重新排队，不表示已经下载。运行中pause即使proc=None也只能先requested，不能以零进程当停稳。接受事实不可事后改写；另用同operation/ref/run token的StopProgress记录实际回执、进程退出、最终状态及finished_before_stop/superseded等原因。

现send_control成功仅证明写pipe，kill tree仅证明发起尝试，进程退出或PAUSED也不证明续传点已经持久。现done(stopped=True)没有逐命令request_id/why，最小方案可诚实声明ack_scope=attempt并分别记录请求原因与最终原因；如要逐命令确认，需明确扩wire协议再验收。自然DONE抢先结束时保留原requested事实，同时说明实际完成，不称暂停成功。

每项锁内验证身份/episode/epoch/intent/状态并预约；原生控制、配置刷新、日志和callbacks在锁外。不能GUI先检查后调用旧pause/resume/retry冒充原子控制。重试/继续准备期间保持原暂停或终态，后台准备副本，复核后一次提交。停止剩余只阻止未提交项，已受理部分不回滚，重复操作token不重复发停止。

旧retry_selected作用域精确保留FAILED/NEED_LOGIN/NEED_VERIFY/CANCELED/PAUSED/DONE；retry_failed保FAILED/NEED_LOGIN/NEED_VERIFY及TD.retry_skip/everything分支。不能用一套过窄终态规则替换，也不把retry(PAUSED)无声改成resume。全局pause、验证、冷却、本机等待保留。

## 批次平台与长重试

候选独立submit_control、stop_retry_remaining、operation_snapshot入口，保旧action/release_rows/resume_held签名与默认效果。intent固定batch/platform/action、operation_id、session epoch、store generation；view revision只管展示，切批不改目标。

用户继续不能复用_lift：其会删除全部hold/streak；只解除reason=user并据剩余原因重算，保breaker、账号、global、冷却、root与user_removed。平台hold只阻止后续QUEUED派发，RUNNING继续，文案必须说明。

整批retry有旧bulk_ops断点，平台限定retry当前marked=False且不写bulk_ops；停止不能一律要求mark存在。平台操作核当前运行期token/store generation，整批另核旧mark身份；同事务暂停并有则清mark，提交后才清queued_retries/反馈applied。平台retry跨重启累计进度目前没有，不能新文案伪称恢复。不扩DDL或暗塞新持久op值。

## 待实施验收

- 真实窗口→scheduler→loopback worker：已经写part且服务端阻塞时请求暂停，先requested，真实退出后才停稳；fake-BT延迟确认/保存失败另验，不用全fake状态代替协议。
- 准备屏障期间筛选变化、同ID替换、移除恢复、新attempt、完成/取消、停止剩余；新对象及文件不变，scope不扩大。
- A/P、A/X、B/P、普通P四域并存且跨页；只暂停A/P后续派发，继续只去user hold，既有保护不清。
- retry首chunk已提交后停止、锁库回滚、最后chunk完成竞争、旧token/换store/关窗重开；A卡进度不能覆盖B。
- 本轮问题入口绑定本轮实际对象；长总结尾部与动作在1000×480、明暗、DPR1/1.5可读可达。此项由root实施，不能用0.19左边距截图代替。

以上全部是规划验收，不是已取得的新通过证据。
