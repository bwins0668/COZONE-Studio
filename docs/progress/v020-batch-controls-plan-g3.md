# 0.20 批次队列控制：G3 只读规划

状态：仅规划，未实施、未运行函数/Qt/测试/构建。依据0.19 functional-a运行时工作树静态阅读；以下静态分支推导不冒称实际复现。只新增本文，不改产品、测试、工具或DDL，不接真实平台。

与G1分工已对齐：G1负责普通队列的所选/可见/全局作用范围、异步暂停/重试受理及运行总结。本组仅规划批量队列的批次/平台子范围与长操作。0.19的文件接收默认暂停、来源问题详情/修正、batchIDs等待投影均为既有基线，不计0.20新增成果。

## 现有能力与真实边界

| 代码入口 | 当前范围/行为 | 规划必须保留的事实 |
| --- | --- | --- |
| `gui/bulk_dialog.py:_key/_filter_changed/_platform_changed` | 状态、平台、页码组成后台分页查询键 | 筛选改变视图；一页100条不代表操作全集 |
| `_action`（当前约664行） | 工具栏只发`batch_action(batch_id, action)`；暂停/继续/重试/取消作用整批 | 现有按钮已经写“这批”，不能宣称它错误实现了筛选范围 |
| `_platform_menu`（约611行）、`mw_bulk._bulk_platform_action`（约390行） | “暂停平台”走主窗全局平台暂停；重试/释放可携带本批平台参数 | 全局平台开关会影响其他批次和普通任务，不等于本批子范围 |
| `mw_bulk._bulk_action/_bulk_approval_ready`（约339/361行） | 继续/重试后台取batch，检查generation/退出/取消后批准；同批后续操作可取消迟到批准 | 不能回到GUI同步查DB，也不能让旧批准覆盖用户后续暂停/取消 |
| `bulk_dispatch.action/_apply_actions`（约257/470行） | 命令入队后执行，取消/重试/移除调用分块操作 | 入队/收到action事件不等于已执行成功或worker已停稳 |
| `_begin_op/_run_ops/_op_progress`（约524/556/592行） | 每批一个当前操作；平台重试可排队；分片进度有batch_id、op、done、total、finished | 当前进度没有request/operation id；同批相继操作不能只凭op名字识别 |
| `BulkDialog.show_operation`（约645行） | 只检查op类别/窗口关闭/导入占用，未按当前batch_id筛选，再写同一progress_label | 静态可推导：A批进度到达、用户已看B批时，B详情区域可显示无A来源标签的进度；未在本轮执行反例 |
| `bulk_queue.begin_op/step_op/unfinished_ops`（约1344/1396/1515行） | 已有事务、chunk cursor、原bulk_ops断点、恢复时remaining_only及批次版本保护 | 不换表，不把重启后的“剩余进度”伪装成跨进程累计完成数 |

另一个必须准确的细节：现有`hold(batch, platform)`在store写本批平台hold，调度器会退出该子范围尚未启动的queued驻留项；代码中RUNNING分支没有因此直接暂停。因此不能仅接上hold按钮就宣传“本批这个平台所有任务已暂停、续传已保存”。整批pause已有请求运行任务暂停的路径，保留其语义。

## 流程一：明确控制本批某平台，保留全局平台开关

### 具体缺口与用户结果

用户在批次A筛选Pinterest，想让A的Pinterest后续任务停下，同时让A的其他平台、批次B的Pinterest和普通Pinterest任务继续。当前可见的是整批暂停或全局平台暂停，没有一个同屏、明确只作用本批该平台的入口。类似地，用户在“Pinterest/失败”视图点击工具栏重试，现有操作仍是整批失败；平台限定重试藏在平台右键菜单。

最小0.20流程：在平台筛选栏显示独立操作区，标题例如“批次A · Pinterest · 以下操作覆盖该平台全部分页”。提供：

- “暂停本批 Pinterest 后续派发”：复用本批platform hold；明确正在运行的任务继续。需要停在途任务时用户仍可用已有整批暂停，不把两者叫同一个结果。
- “继续本批 Pinterest 后续派发”：只释放该batch/platform的用户hold；不解除全局平台暂停、scheduler cooldown/账号验证、磁盘/目录门禁。若已有验证/节奏保持，结果是“已允许本批继续排队，仍等待……”而非“已开始下载”。
- “重试本批 Pinterest 的失败项”：复用已有platform参数，只处理执行时仍符合该batch/platform/failed条件的记录；整批重试仍保留在原工具栏，名称带“整批”。

状态筛选在这一版继续只影响查看；不偷偷把“失败视图”理解为暂停/取消成员集。没有“只操作本页100条”的暗示。Sites筛选若只有`sites`汇总，就只承诺汇总平台范围，不能伪称支持任意站点域名子范围。

### 最小接口与令牌

与G1尚未实施的ActionScope/ActionResult方向对齐，共用“捕获作用范围、报告真实受理结果”约定；具体DTO应到0.20开工时集中冻结，不在0.19共享文件预先写入。

建议批量适配层输入：`BatchActionIntent(operation_id, session_epoch, store_generation, batch_id, action, platform=None, view_revision, options_revision)`。其中`kind=batch`并带明确platform限制；不能把它与`kind=platform`的全队列平台开关混为一谈。

后台`inspect_batch_action(intent)`返回可执行性、范围名称、当前符合条件数量/单位及影响说明；`submit_batch_action(intent)`返回受理或拒绝，而不是一个无意义的成功bool。可复用`platform_counts/platform_holds/get_batch`，全部在唯一有界后台查询任务中读取。继续/重试需要的媒体选项在点击时捕获，不能完成旧批准时改拿新输入框选项。

本批用户hold的继续不能直接套用现有dispatcher `_lift`：它会清该范围全部platform holds、streak及item holds。最小新增运行期分支应只调用既有`release_platform(batch, platform, reason='user')`，再按该范围剩余holds更新内存held-pair；其他breaker原因、失败计数和用户移出主列表的item hold保持。原整批/现有“继续这些”保留旧语义，不静默改其合同。无需新表或新持久reason。

点击即捕获A批/平台，不在异步回调中重新读当前筛选去操作B。用户随后切到B，不自动改变已经提交的A操作；A结果显示为带A名称的后台操作，而不是改写B的明细。`view_revision`只守护结果的显示位置；真正执行守护用session/store generation、批次存在性、操作token与授权选项revision。预览尚未确认时条件改变可标stale要求重确认；已经提交的固定scope不能变成“当前所有”。

继续保留`batch_action`、`platform_action`及dispatcher旧`action`入口，未来由适配器包装；不改Route.key、bulk/tasks/waits/subs/manifest-v1或0.19三辅助表。新意图/结果是运行期契约，不持久Cookie、代理或任务template。

### 完整验收

1. 合成A批X失败5项、Pinterest失败4项/待处理若干，B批及普通队列也有Pinterest。A筛选Pinterest/失败后重试，实际仅A的4项进入pending；X、B、普通队列不变。结果计实际重排数，去重冲突仍failed并有原因，不把尝试数当成功数。
2. A平台范围跨至少三页，分页100的UI规模固定；操作覆盖明确的整个平台范围，不能只改当前页，也不能扩大至其他平台。
3. 暂停A的Pinterest后续派发，已运行任务按明确文案继续，后续queued不再启动；B与普通Pinterest照常。继续A时全局暂停、cooldown、账号hold均保持。保存/重启沿用原platform holds恢复，不新增持久结构。
4. A后台审批期间切到B，最终只可能影响A或得到A的stale结果；B不发生状态变化。A被移除、队列损坏换代、退出、授权选项改变时，不可让迟到批准执行；返回明确reason，输入/源文件不动。
5. DB被占用/只读或范围已无可操作项：显示未执行、已变化或实际0项原因，不乐观提示“已暂停/已重试”；释放后只能显式重试相同捕获范围或创建新意图。

## 流程二：长操作有独立进度，能停止剩余重试并暂停本批

### 具体缺口与用户结果

现有取消/移除/重试已分chunk并有恢复断点；这不是待开发的新能力。缺的是用户能辨识、控制的一次后台操作：当前toolbar没有重试整理的停止入口；进度只有无来源标签的一行；入队后的action事件也未区分拒绝、处理、部分完成。用户切到另一批、关窗重开或连续点两次时，难以知道哪一次请求仍在工作。

最小0.20界面为当前批次增加运行期操作卡：“批次A · 重试Pinterest失败项；已实际重排N；剩余数量已知/待核对”。其他批次的操作在后台列表中带名称，不盖当前批次反馈。关闭批量窗口仍继续后台操作；重新打开从内存快照恢复卡片，不把关闭当撤销。完成提示区分完成、部分停止、没有符合项、暂时失败/可重试。

第一版只给**重试整理**提供“停止剩余重试并暂停本批”。点击后立即显示“停止请求已提交”；当前事务完成后不再处理下一chunk，已提交的pending保持保留，本批转paused，在途任务沿已有整批pause请求保存状态。只有真实状态确认后才显示停稳；不能承诺瞬间停下或反向恢复已下载文件。

已经进行的取消/移除清理不提供虚假的“撤销”按钮。它们会永久改变行或删除受管粘贴源，应按现有安全收尾/恢复断点完成，显示其真实进度。0.19的“取消来源整理”仍是另一动作，不能复用来声称取消数据库重试/移除。

### 最小接口、原子停止与兼容

在dispatcher入口新增未来适配：`submit_control(intent)`、`stop_retry_remaining(operation_id, session_epoch)`，以及纯内存`operation_snapshot(batch_ids=None)`。新ActionResult按G1方向至少含固定scope、operation_id、state和actual outcomes；`requested/applied/skipped/stale/failed`分开。保留旧`event['op']`字段，未来新操作事件用单独、明确声明的运行期载荷，不悄悄给冻结持久JSON改键。

操作token归本次process epoch、store generation和dispatcher当前operation。停止命令只作用该token，不能仅凭batch_id/op名停止后来另一轮retry。停止在dispatcher自己的动作队列中串行处理，并在SQLite同一事务内：核对原bulk_ops的op/started/cursor/batch_updated及当前运行期token→暂停本批→移除这个已核实操作的剩余断点；清掉该操作关联的排队平台重试。已提交chunk不回滚，未处理failed仍failed；不能留下旧mark在下次启动自动继续已经确认停止的重试。

若DB忙/提交失败，上述状态一起回滚，结果仍为“停止尚未生效”，旧mark可恢复；不能先把内存卡片标成功、再发现磁盘没有提交。若停止与最后chunk完成竞争，按真实先后返回“已完成，无剩余可停止”，不得把后来新retry取消。旧提供者不支持可中断chunk时，显式报告不支持并不展示该停止动作，不以no-op假装成功。

不新增DDL、持久operation_id或新滚动日志。原bulk_ops op/cursor/started/batch_updated、原暂停/hold与事务仍为落盘依据。崩溃后由现有unfinished_ops恢复，给它新的运行期token并明确“继续剩余处理”；不承诺跨重启精确恢复原UI累计N或最近操作历史。内存命令/结果需有界，同token重复点击合并；审批繁忙明确拒绝，不无限创建线程或重复堆命令。

### 完整验收

1. 合成超过多个chunk的失败批次，经真实UI开始重试，首chunk提交后请求停止。确认后batch paused，已重排数量准确、未处理仍failed，零新增派发；在途任务先显示暂停请求，实际停止后才显示停稳，文件/续传点保留。
2. 停止与chunk commit边界用Event/fake clock确定顺序，不靠sleep挑绿。停止事务失败时DB与内存都不能标“已停止”；解除占用后显式再试，未丢记录。
3. 停止与最终完成、重复Start/Stop、A停止后立即新建同batch retry竞争：旧token只返回already-finished/stale，不影响新操作；全部结果计实际受理。
4. A长操作时切到B、关闭再开管理器、同时进行来源整理：A进度与来源进度各归其scope，不盖B的确认/错误，不把后台失败藏成完成。仅可见有界卡片，GUI线程禁止SQLite/source读取。
5. 已确认停止后重启，旧retry mark不再自动运行；在停止事务前崩溃则按原断点、原startup hold继续剩余处理，明确这两个边界，不伪造累计成功数。0.18/0.19旧版本往返只依赖现有表；不新增旧版不理解的op值或格式。
6. 取消/移除整批仍保持原文件保护、无覆盖来源、无真实平台请求；scope不同批次及账号hold/cooldown不因UI停止整理而解除。普通队列G1的所选暂停/重试不在本组重复验证替代。

## 技术切分与开工顺序

1. 先和G1/root冻结共享ActionScope/ActionResult的运行期字段及“受理/实际完成”词义；用纯Python合成scope/结果测试，无Qt/平台内核依赖。
2. G3在独立`core/batch_controls.py`与`gui/batch_controls_controller.py`实现意图/投影/后台令牌，尽量不让共享mw_input或普通队列控制耦合。`bulk_dialog`只负责捕获选择与渲染；`mw_bulk`作原批准/dispatcher接线。文件名仅建议，未创建。
3. `bulk_dispatch`新增操作快照与token适配，`bulk_queue`仅给原操作提供受事务保护的停止；先独立红反例，再接UI。不得在规划阶段改0.19产品以试跑。
4. root协调普通队列、批量与控制事件的集成，以及必要串行真实worker/取消验收；本组不自行启动全套、负载或真实平台。原接收/修正/等待回归只防退化，不包装成0.20新增成果。

本规划的两条流程都尚未实施/执行验收；当前0.19 functional-a冻结保持，不以静态阅读代替测试结论。
