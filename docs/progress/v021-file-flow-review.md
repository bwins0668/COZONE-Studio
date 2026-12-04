# 0.21 文件与本机等待候选流程

状态：只读规划，未实施或运行反例。来自G1/G2对当前代码和原known-model轨迹的评估；0.19验收与0.20完成后开工时重新冻结接口与归属。

1. 下载后找实际结果。scheduler对ok/skip发实际路径，0.19输入receipt仅记当前最后ok路径；普通任务打开仍可能按folder/当前settings回退，通用_open_folder还会mkdir。新增有界、按任务owner+attempt绑定的结果清单，区分新保存/已存在/失败/无输出与多个位置。打开实际记录文件前后台检查，缺失/不可访问准确说明并可复制路径/显式重查，不静默建目录、开替代根或把事件当存在证明。loopback两文件、多作者目录、修改设置后仍找旧真实文件、删第二文件/假根断开验证。

2. 已确认改名后继续定位。relocate已有同盘rename、busy/冲突/长路径/备份/回滚；根迁移当前只修已手动搬过去的索引，不移动媒体，finished TaskState.folder不重写。只将已确认提交的old→new映射接回结果定位，或按库file/item ID读真实新路径，保持收藏标签与ID。不按同名猜外部搬迁、不全盘扫、不复活删除项。下载→收藏标签→应用内改作者名→原任务找到新位置，以及冲突/运行中/写失败不改变原目标的真实链验收。

3. 保存结果解释。base.file_exists将非空已存在和skip_deleted都合成True，统一提示“已存在”；低层最终os.replace按目标路径，但各平台模板普遍已有作品ID，不能据此声称所有平台都存在标题碰撞漏洞。先找实际引擎入口做不同URL同候选名的真实字节反例，再定稳定不覆盖策略；若实际命名均已避开，交付现有/删除记忆/未知冲突的准确解释，不伪称修过碰撞。不改删除保护，不拿文件数猜作品完整度。

4. 路径改变后的旧磁盘等待退场。原strict xfail三STALE轨迹位于test_disk_model的idle-drop及pause-and-back-mix2，要求旧shortage episode无有效等待者时通知/“仍然继续”动作退出。静态候选根因：_drop_unused_gates删hold/announced未对等清episode关联的disk_waited/disk_hit；_disk_waiters只看root字符串及QUEUED/RUNNING，回到同root可把旧标记当新等待。修复须按root+episode绑定并清退旧记忆，保另一盘仍在等、hourly探测进行中与无重复气泡。原三条断言、双盘并存、pause/remove/retry/换根/restart、UI通知与纯内存等待一起验证，不能仅GUI藏通知。实际未运行，实施时先做红反例。

另有LOWER-reserve-off-during-an-hourly-wait：降低/关闭保留空间且文件确已能放下时不该继续按小时等待。最晚0.25实修，若0.21同本机设置链可完整接上则提前；不粗清平台not_before/验证/用户暂停，unknown free/ENOSPC/根离线仍保护。根因当前为静态推断，实施前打点。

共同约束：不碰真实旧下载目录、不自动跨盘搬媒体、不读账号、不新增依赖。不是重复0.19开始前预览/输入Undo；0.23保留大资料库管理范围。所有候选和反证仍待实施，原known xfail不得仅为绿色移除。

## 0.20第二门禁等待期间的只读核对

本节仅保存下一轮证据与实施边界，未写产品代码、未运行0.21实验，不代表任何流程完成。

- `Scheduler._run`只对绝对路径、非dry_run的ok/skip调用旧`on_file(st,status,path)`，fail与BT transfer没有同一组逐文件钩子。新结果清单不能把总数、BT transfer folder或dry-run路径当成已存在文件；需要独立按实际attempt绑定事件。旧hook只带可变TaskState，晚回调不能简单读取新epoch后冒充当前attempt。
- `TaskState.saved_folders`是用于cut-short标记的运行期数据，并在settled后移除，不是结果目录历史；`TaskState.folder`只保最后路径。0.19输入结果也只保最后ok，不能据此宣称多文件结果完整。新清单需说明覆盖上限、当前运行期与重启后的证据来源，并将未记录/未检查显示为未知。
- `Library.folders_of_src`查询的是`new_src`，它属于自动订阅的新增来源；`_on_file_saved`对普通手动下载只调用`indexer.push(path)`。不能把这个方法当成任意TaskSpec.url的可靠反查。可采用实际file/item ID与已确认路径映射；索引尚未完成或文件不在库内时保留明确的事件记录，不编造关联。
- `LibraryDialog.rename_author`在真实rename和库事务均成功后才调用follow；根目录重定位只改已经搬好的索引路径。新增结果映射只能接这个成功边界，不能在计划、确认窗口或失败回滚时改路径。不同库/代次、目录名相同、目标冲突都不能串接。
- 普通任务当前`_open_task_folder`会在旧folder缺失时回退到当前settings.out_dir；通用`_open_folder`会mkdir。新“查看实际结果”应使用独立的只读路径检查与明确打开，不拿旧入口的方便回退冒充找到结果。它不应修改工具栏原“打开下载目录”的约定，也不自动查找外部移动的文件。
- `base.file_exists`将非空现存文件与删除记忆合为True，这是去重约定。0.21应保留布尔默认语义，若增加解释性接口需有旧新pin；不清删除记忆，不将skip都解释为现存。实际引擎命名含作品ID，标题冲突仍须先做真实生产反例，不能凭`os.replace`单点推定所有平台有漏洞。
- 0.20首轮门禁已证明永久增加操作区会损失旧14/13/8行，后来改成lazy非模态面板。0.21新结果入口也应优先复用明确按钮/面板，在默认主窗保留行数；背景文件检查、切换任务、关闭再开后的晚结果不得覆盖新范围。

实施建议先固定“实际事件→身份绑定清单→主动检查→准确打开/解释缺失”完整链，再接已确认改名映射与保存/跳过解释，最后处理三条STALE磁盘episode及可一起解决的LOWER。每条都保原断言与红证据；完整双阶段、归档与包验收仍需逐轮完成。

## 第四候选门禁期间的接口与验收边界核对

仍是只读规划；0.20源码与HEAD冻结时未修改任何产品、测试或验证工具。

- `TaskState.to_dict/from_dict`显式挑选字段，当前并不保存`disk_waited/disk_hit/saved_folders`或控制身份。新增结果记录若要重启可见，必须明确新增的有界、可校验可恢复格式；仅挂私有属性不会获得持久性。若先提供当前会话范围，入口和空态必须明确这个覆盖边界，不能用旧`folder`补成全部历史。旧JSON无新字段、损坏/过长记录、保存失败及新attempt追加都需要真实往返证据。
- `_run`的文件分支目前会对绝对路径的失败事件也设置`st.folder`，随后仅对ok/skip调用`on_file`。因此旧folder连“最后成功位置”也不能保证。新结果状态应从原事件保留ok/skip/fail及dry-run边界，先记录事件事实，再由主动文件检查报告当前是否存在，不能把“skip”直接显示为“现在有文件”。
- 新异步事件需要在原attempt开始前固定owner、membership、epoch和Spec/State引用；保留旧`on_file`签名可避免破坏索引和自动订阅。不可在GUI收到信号时从可变state重新推算身份。检查结果还需固定选中项/窗口代次，用户切换任务后晚回调只能更新原记录，不覆盖新详情。
- 真实改名成功的边界是`LibraryDialog.rename_folder_of`中`relocate.rename_folder`返回ok之后；账号标记或订阅follow失败不改变文件已搬的事实。路径跟随与这个边界关联，不能把“所有附属工作都成功”当成映射条件，也不能把回滚失败后的未知状态直接当成成功；需分别检查relocate的返回契约及实际磁盘/库结果。
- 三条STALE轨迹及LOWER现在均位于`test_disk_model.KNOWN`，有`strict=True`，断言仍是执行轨迹后`v is None`。修复后应先看到原case XPASS(strict)和实际反例消失，再将原label/config/actions逐字迁移到REGRESSIONS；不改动作、断言或profile来绕过。收集身份会由`test_known_limits[...]`变为`test_regression_examples[...]`，必须保存精确一对一迁移证明，完整收集器/联合审计器也只认可这几条已证明的迁移，而非删节点或放宽全部旧skip/xfail比较。两个TAIL问题若本轮未修继续保留。
- 静态上`_drop_unused_gates`会删不再使用根的hold/announcement，而`_shortage_over`才负责清所有行的`disk_waited/disk_hit`；两者不一致符合旧轨迹的候选根因。实施前仍须真实打点验证；优先判断在“该根无有效等待者”边界清退是否足够，只有跨等待期仍可能串接时才引入额外episode标识，避免为规划强加状态复杂度。

上述记录用于下一轮设计和验收，不表示保存格式、结果面板、改名跟随或四条模型问题已经实施/修好。
