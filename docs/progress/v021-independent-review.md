# v0.21 独立只读复核

架构代理在 `cfafea465fa0f553168803d9c2d09c971c54a9f0` 完成独立源码复核，无修改、测试、Qt、构建或平台请求。此前另两代理额度错误保持；本代理从 pending_init 成功启动，不代表其他代理恢复。

1. **确认 P2：改名结果未触发周期保存。** ResultRelocation 只替换历史，Scheduler 不发 on_change，GUI 保存签名也不包含历史；已空闲并保存的队列改名后可能一直不写 tasks.json，强退恢复旧位置。正常退出 force 保存会掩盖。根线程新增实际资料库改名后非 force 保存/重载测试，原样失败；修复为实际变更后锁外发 on_change，保存签名包含不可变有界历史。重复提交不再创建无变化历史或发事件。
2. **候选后实证 P2：Windows UTF-16 路径长度。** 原助手按 Python 字符数判断长路径，非 BMP 字符的 UTF-16 码元可能已越界。根线程实际 gallery/CLI 下载 emoji 目录中的完整字节，确认普通字符数小于 260、UTF-16 码元不小于 260，而主动检查未确认存在；修复按 UTF-16 码元判断，仅转换助手内部 stat 路径，原记录和复制文本不变。

其他已审读范围未发现可证实的新问题：结果快照和响应 generation/path/kind/request_id 绑定、失败/回滚改名边界、不同盘等待退场、降低 reserve 的逐文件释放条件、helper 单活动/最新 pending 上限和按原句柄回收。以上属于静态结论，不等于这些场景均由代理执行过。

根线程的红绿证据见 `evidence/v021-independent-review-repairs.json`；两个原始反例 2F，第一修复组 113P/1原skip，扩大到旧引擎/事件协议与兼容契约 314P。原功能 A 的 3 个旧消息兼容失败另保完整审计；旧断言和测试文件未改。0.21 仍需新的冻结完整双阶段及构建验收，不能以这些定向结果称整版通过。

## 整任务 dry-run 与最终小批复核

架构代理进一步确认整任务 dry_run 的 existing/删除记录/大小上限 skip 原事件不带事件级标记，新历史只检查事件标记会漏掉整次模式。root 实际反例为4F/1P，修为最终出站 Spec/options 副本和一次性 attempt_dry_run，file/folder 均受约束；发送后改变 live options 的反例也通过。正常任务的显式事件 dry_run 排除保持，旧 on_file 未改。

完整功能B为6499P/3F/62skip/2xf；三失败来自普通已存在的冗余可选字段破旧字节pins，以及新保存签名插入后破BT末元素合同。原测试不改，已存在不发冗余字段，history放xfer之前；43项扩大组覆盖原完整v018字节对照、v016 X/TikTok对照与BT保存断言。

代理再次只读复核最终工作树，未发现该小批修复的可证实新缺陷；确认原owner/控制记录/BT stdin顺序未改、锁外通知与订阅去重保持。无测试/Qt/构建执行，不能替代新的完整冻结门禁。根线程实际原件见evidence/v021-dry-mode-and-byte-compatibility.json。

## 既有问题详情线程收尾竞态

完整C为6501P/1F/62skip/2xf。失败原件确为旧truncated_problem_token case的summary停留“正在处理”，与静态链一致；receipt_details原文件SHA与v0.20交付源相同。真实FnWorker在done后阻塞返回、或finished先到而结果迟投时，旧代码两种槽状态均可不一致：屏障轮2F/2P。

根修复为每worker状态聚合received/finished；开放窗口两个信号均到才处理原callback，finally再同时清self/shared槽并回收一次。关闭标abandoned且断done，非阻塞回收，保共享槽到线程结束。代理只读核对四种生产callback不立即重入同窗口_job，任意信号次序、关闭无done、callback中关闭/错误的路径未见新回归；没有自行运行。根随后实际加测callback内部关闭/ValueError及后续重试，最终47P，含原GUI/E2E/core。限制为本窗口握手，非全部线程生命周期修复。

下一版独立只读准备保存v022-readonly-preparation.md，冷sites成员/回执/保存失败等均为待实证候选，未提前修改订阅源码。
