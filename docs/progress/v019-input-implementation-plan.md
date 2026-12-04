# v0.19 输入流程技术切分（只读实施计划）

状态：未实施、未运行测试、未验收。仅在 v0.18 发布验收完成后启动。本文依据 `v019-brief.md` 及当前源码阅读；不把 0.18 的自动短链预览当作旧缺陷。functional-A 冻结期间只新增本文。

## 1. 当前代码接缝

| 当前位置 | 已有能力 | 0.19 需要收敛的接缝 |
| --- | --- | --- |
| `gui/bulk_input.py::LinkInput.place_links` | 有界粘贴、MIME 入口、一次撤销、保留账号子页的 `paste_key` | `PasteResult` 只有总 links/dup，尚不区分框内已有与本次重复；编辑器已去掉的重复无法仅靠当前文本重建来源 |
| `gui/mw_input.py::_preview_links/_link_label/_count_preview` | 150ms 防抖、逐项标签、后台 Sites 离线判定 | 计数、拒绝及任务接收有不同判断路径；`_count_preview` 仍用运行身份 `link_key`，不能作为子页分析身份的统一依据 |
| `mw_input.py::_short_timer_obj/_resolve_preview_shorts` | 600ms 后 FnWorker 解析短链、会话缓存、显式安全 resolver | 是 0.18 的自动预览触发；0.19 应移到显式意图，不能继续由文字变化启动 |
| `mw_input.py::_input_route/_add_tasks` | 从缓存选择真实目标，最终目标平台的 spec/config；拒绝页先于判重；DONE 同 URL 重试 | 开始时重读输入/控件，循环中逐项加入，最后清框；不适合直接接异步回调，否则会清掉新输入或使用新旧混合选项 |
| `mw_input.py::_judge_sites` | 后台载入内核作离线 match，GUI 只读缓存 | 可以保留自动离线分析，但结果需带来源/代次；未就绪不能误报不支持或可下载 |
| `core/router.py::unwrap_share_url/is_short_url/resolve_short/_follow_until` | 无请求 wrapper 解包、明确短链主机、最多八跳、目标内容页前停止、关闭 response | 复用其安全规则；修改触发者与取消接缝，不重写 Route 身份/平台规则 |
| `gui/mw_bulk.py::_bulk_add_text/_bulk_import_finished` | 导入 worker 持有不可变文本，拒绝/忙时保留输入；完成后自动 resume | 文件“读入”和“开始/继续”目前连在一起，必须有显式输入意图区分，不能由任意后台完成信号自动开始 |
| `core/bulk_queue.py` | 管理源副本、导入计数/警告、TXT/CSV 有界恢复、source manifest | `_records` 对外只 yield 文本，CSV 物理行范围被丢弃；`BulkItem` 没有来源位置，manifest v1 只有路径/大小/mtime/编码等，没有完整行映射或内容摘要 |

保留 `Route.key/legacy_key`、任务运行身份、旧平台规则、八跳网络边界、Sites 匿名/重定向护栏、worker 错平台身份拒绝。`paste_key` 是输入子页身份，不用它替换调度器账号互斥身份。

## 2. 一份本地分析模型，四处展示同一结果

建议新增 `core/input_analysis.py`，只放不可变 dataclass、枚举和纯函数；不导入 Qt、requests、Cookie 实现、文件探测或下载内核。`mw_input.py` 提供内存快照，不能把整个 MainWindow/Settings/Scheduler 传给分析器。

建议接口（字段名可在实施首步定稿，职责固定）：

- `SourceRef(source_id, kind, revision, record_index, physical_lines, text_range, excerpt)`：文本位置和文件记录来源。文本范围可空；无法精确反推规范化前 URL 时只定位整行，不伪造字符偏移。CSV 明确 record 序号及物理起止行；未知时显式为空。
- `InputCandidate(id, source, raw_url, normalized_url, route, editor_key, runtime_key)`：每次出现一条，保留顺序和原文；离线 wrapper 解包记录 source/target 两个 URL。`id` 在本次 revision 内稳定，不能仅等于 URL（同 URL 可多次出现）。
- `InputRow(candidate, decision, reason_code, action_codes, duplicate_of, target_url, target_state)`：decision 使用互斥值 `ready / needs_resolution / needs_judgement / needs_options / refused / duplicate_input / duplicate_editor / queued_same / queued_other_page`。`target_state` 区分未解析、正在解析、已解析、失败；“未解析”不等于“不支持”。
- `InputAnalysis(revision, source_token, rows, options_view, destination_view, counts)`：识别行、详情、按钮和接收前列表只消费它，文案从 reason/action 映射生成；不自行重新 classify/重新数链接。counts 必须由 rows 得到。
- `analyse_input(candidates, queue_view, site_verdicts, resolved_targets, options_view, destination_view) -> InputAnalysis`：仅使用传入值；`queue_view` 是主队列/批量内存摘要与 DONE 索引，Sites 只接缓存 verdict。
- `AdmissionReceipt(intent_id, items, task_ids, batch_ids)`：每个候选最终结果为 `added / requeued / already_queued / busy_other_page / refused / unresolved / cancelled`，附实际任务 ID 和当前等待理由。识别数不冒充接收数，接收数不冒充已保存文件数。

两层 identity 同时保留：输入重复使用 `paste_key` 语义；同账号其他页互斥使用旧 runtime key，再比较 editor key，显示 `queued_other_page`。拒绝页先判 refusal 再判重复，防止 X likes、IG tagged 吞掉真正主页；YT videos/shorts、IG reels/主页仍保留独立输入意图。

`LinkInput` 的编辑与粘贴仍由原类处理。可以给 `PasteResult` 追加带默认值的 `occurrences / duplicate_input / duplicate_editor` 明细，不改原四个字段及 `found` 含义。`pasted` 明细合入当前来源模型；后续手工编辑、Undo/Redo 以 document revision 失效旧明细，不能继续累加历史重复数。大量文本仍走有界摘要/后台导入，不能为统一模型在 GUI 对 32MiB/百万行建全量 rows。

## 3. 无交互预览：0 请求、0 Cookie 读取

预览入口仅做：有界文本读取 → 本地提取/离线 wrapper 解包 → 纯分析 → 渲染；已有的 Sites match 仍可在后台离线运行。预览不得调用 `_resolve_preview_shorts`、`resolve_short`、`Settings.cookie_spec`、Cookie 解析/有效性检查、浏览器 Cookie 发现、worker 启动或登录检查。所有预览和来源对象都不持有 Cookie 值、Cookie 文件内容或 secrets。

短链显示“短链接，目标尚未解析”；会话中由用户主动解析得到的有效缓存可用于显示目标，但本次预览本身仍无请求。区分“缓存中已知目标”和“已授权开始”：缓存不能授权建任务。无缓存的未知目标不命名为 Instagram，也不显示“解析中”。

`_preview_links` 不再启动 `_short_timer_obj`；保留 150ms 文字防抖和完成粘贴立即本地刷新。`_input_route` 拆为纯的候选/缓存投影，避免 renderer 间接触发解析。`_judge_sites` 仅产出离线 verdict；失败继续 `needs_judgement`，不得调用 Cookie 或外网补判定。清洁进程验证 GUI 线程不导入 gdl/yt-dlp，离线线程允许已有内核导入。

保存位置预览只消费传入的内存路径规则；不在本地分析器中 `stat/mkdir/open`。后台只读目录检查是流程三的单独能力，结果可以未知；不得从“存在”推断可写，也不得把远程路径预览变成账号/凭据探测。

## 4. 显式开始与异步短链解析

建议新增 `gui/input_controller.py` 处理一个当前输入意图，复用 `FnWorker` 和 qthreads 释放约定；不是新增常驻调度器。

拟定方法：`analyse(snapshot)`、`begin_start(snapshot)`、`resolve_selected(candidate_ids, snapshot)`、`cancel_pending(reason)`、`apply_resolution(result)`、`commit(intent)`。`begin_start` 是开始按钮/Ctrl+Enter 的唯一入口；“解析此链接”使用 `purpose='resolve_only'`，只更新缓存/详情，永不建立任务。

`StartIntent` 至少固定：`id`、文本 revision+完整文本 token、相关设置 revision、源版本、候选 ID 集、非秘密本次选项副本、保存根目录、目的、取消 event、状态。异步 worker 只拿不可变 URL/代理及 token；不拿 QWidget、`self.s`、Cookie 或可变 TaskOptions。

小输入采用接收前的准备屏障：先后台解析本次待解析短链/必要离线 verdict，再一次回到 GUI 校验意图并接收可加入部分。期间不先悄悄把普通链接加进队列，这样取消准备阶段确实能保持输入、选项及既有队列不变。解析失败不阻止其他已就绪链接；失败项进入 receipt 并保留。无短链/未决项时直接走同一 commit，不给普通单链接加等待或确认页。

安全与响应要求：

1. 用户点击开始后只允许 resolver 请求既有短链/同平台跳转主机；目标内容页前停止。t.cn→IG 时只解析 t.cn，解析阶段不请求 IG，也不读取源/目标 Cookie。若先到其他平台的短链，仍按旧护栏停止，交用户重新显式处理，不放开跨平台端点链。
2. 解析控制器限制并发和本次逻辑时限，显示进度及直接取消动作；沿用既有网络超时，不增加用户配置项。取消立刻使意图失效，不能阻塞 GUI 等待 socket。若需调整 router，兼容地追加 keyword-only `stop`/`deadline`，只在每跳前及耗时计算处检查，response 仍 finally close；超时/取消不宣称能强杀正在进行的 OS 请求。
3. 得到目标后重新纯分析 refusal、Sites、输入重复和现有队列；不能先构造源平台 short spec 再在 worker 中悄悄变成目标平台。
4. commit 前检查 token 和相关配置版本，重查 active/DONE/bulk 冲突。此时才为最终目标平台调用 `cookie_spec(p)/proxy_for(p)`，生成正确 `TaskSpec`，沿用真实 scheduler `try_add/retry`。源平台配置不会带到目标。
5. 未知/损坏目标保留原短链，给明确原因、重试或直接粘贴完整 URL。错误文本不含 Cookie、token 或完整敏感配置。
6. 接收只在 GUI 一次串行提交，不通过每个 worker 回调逐条清框。单项提交失败也写入 receipt，不能称全成功。按 source ref 移除实际接收项；只有 revision 完全一致才允许修改该份文本，保留失败/拒绝项及问题详情。

本次偏好在成功接收时沿用显式开始的保存时机；取消准备、取消 CSV 列选择、resolve_only 都不调用 `_save_input_choices`。为避免异步中选项混用，编辑文本、修改本次下载选项/保存根目录或相关账号/代理配置时使尚未提交的意图失效，显示“输入或选项已改变，请再次开始”；不自动重新开始。纯队列运行状态变化不作配置编辑，但 commit 必须重查冲突/等待。

## 5. 编辑、取消、关闭和晚到结果

每个回调同时携带 `intent_id + source revision + candidate_id + 原始URL`。`apply_resolution` 首先检查窗口仍活着、意图未取消、目的和 ID 匹配、source token 未改变，随后才允许更新当前分析/commit。不能仅按 URL 相等认领结果，因为用户可删除后重新粘贴同一 URL（ABA）。

失效顺序固定：先增加意图代次/标记取消 → 再请求 worker stop → 再更新 UI。晚到结果最多更新有边界的 URL 缓存（只收有效解析结果，失败不得永久负缓存），不能建立任务、保存设置、清空/追加当前输入、重新启动 timer 或移动焦点。取消后再点开始是新 ID；旧工作完成不能结束新任务的 busy 状态。

`Esc`：有准备中的本次解析则取消它；否则收起详情并还原焦点，不取消其他已运行任务。退出先失效 controller 再释放 worker。沿用 FnWorker 的 parentless/abandon 生命周期，不依赖 disconnect 作为唯一防线，也不在 GUI 等待超时网络线程。

准备阶段不存在新任务，所以“取消解析”不需要撤销 scheduler。commit 后 receipt 持有实际 IDs：“撤销加入”只能对仍未开始且仍归本次意图的任务原子移除；若已开始则动作转为取消本次任务，保留已保存文件。任何按钮都不能用一份过期任务快照批量删除别人的任务。

## 6. 四流程接入与文件所有权

| 工作流/负责人建议 | 独占文件与责任 | 交给输入控制器的最小接口 |
| --- | --- | --- |
| 输入/解析组 | 新 `core/input_analysis.py`、`gui/input_controller.py`；`gui/mw_input.py`、`gui/bulk_input.py`；仅必要处 `core/router.py` | 本地 analysis、intent、receipt；不拥有 scheduler 门禁/格式 |
| 文件接收组 | `core/bulk_queue.py`、`gui/mw_bulk.py`、`gui/bulk_dialog.py` | `ImportIntent`、来源记录流、真实接收计数、问题页/定位/修正项重导；不要再改 mw_input，用统一 controller 接口 |
| 本机等待组 | scheduler 的只读等待投影及现有恢复动作、主窗设置保存后路径更新接缝；具体函数先由 root 锁定 | `destination_snapshot`、`wait_snapshot(task_ids)`、`recheck_local(scope)`；不允许输入组新造另一套门禁 |
| 详情/首次使用组 | 新输入详情 widget、既有空态/布局/快捷键；主窗构建文件由 root 集成 | 消费同一 analysis/receipt，触发 candidate action；不 classify、不读 Cookie、不直接 sched.add |
| root 集成 | `main_window.py` 的共享组装/关闭、公共 bridge/快捷键冲突、设置统一保存入口、格式及 pin 汇总 | 冻结接口后按文件单写者合并，禁止四组同时改主窗/输入文件 |

流程一先闭环：混合输入→本地问题定位→修正→显式准备→receipt→实际等待。只显示一个可展开详情区，问题旁直接编辑、移除、复制、解析；不新加确认弹窗。原 BT 须知/文件选择、账号确认等真正边界保留。

流程二沿用同一 SourceRef/receipt：读文件与开始是不同意图；拖放先读入/展示，不由后台 finished 无条件 resume。CSV 列选择是必要选择，可沿用；普通 TXT、分享文本不再叠确认。一轮多文件拖放有同一个 operation ID，撤销仅作用于尚未接收的本轮输入。

来源持久化缺口必须由文件接收组先解决：现有 `_records` 内部已经知道 CSV `start/line_no`，但对外丢失；应新增带来源的记录迭代器，旧 `_records` 可保留文本适配，不把记录号伪装成物理行。先证明托管源副本可在重启后稳定重读，再按需重建问题位置，避免为百万行常驻大内存或全面存映射。仅 size/mtime 不能证明内容完全未变；若需要内容摘要，单独声明 manifest 可选摘要/版本兼容或辅助结构，保留旧 manifest v1 读取。不能偷偷扩展 `SOURCES_MANIFEST_KEYS` 后让旧格式 pins 笼统通过。格式决定是流程二的实施前依赖，不能用“暂不支持重启定位”缩掉 brief 验收。

流程三从 receipt 的真实 task IDs 读取本机等待和平台保持，可同时存在两类理由；重新检查本机只调用现有门禁路径，不能 resume 平台、释放验证或清用户暂停。当前 `_add_tasks` 在 GUI 直接 `root_available` 并弹修改目录询问，需要移出同步 GUI 路径：后台/调度准备检查，实际不可用项按已接收但等待解释；设置保存后排队/已运行任务沿原统一路径更新，不在输入组手工改 spec。只读检查有时限、未知状态和时间；远程盘不能引出凭据弹窗。

流程四复用本地选项、路径和 receipt，真正新安装空态仅给输入/保存位置/开始三个动作；恢复损坏、备份待确认、只读状态由现有保护信号识别，不能以“tasks 为空”判断首次使用。完成后仅对真实保存路径提供打开动作；0 文件时显示已存在/筛选/等待，不伪造结果入口。恢复通知优先，不叠新向导。

## 7. 独立行为声明及 pin 迁移

先保存通过发布验收的 v0.18 源 SHA 与原 E1/输入 probe 原始输出，作为新参考；不移动 v14/v16 参考、不改旧 MUTANTS、不通过新大白名单豁免路由/worker 差异。

建议拆成三个可验证声明，文件接收格式另列，不混进短链时机：

1. `v019-preview-local-only`：固定相同输入、配置与 queue 快照，差异只允许自动预览请求序列变为空、Cookie 读取为空、短链状态由自动解析中/目标标签变为未解析（或显式操作产生的缓存标签）。提取顺序、完整原链接、拒绝页、editor/runtime 身份均不变；不能豁免最终平台、安全图或任务数。
2. `v019-explicit-input-intent`：点击开始/解析才允许出现既有 resolver 允许的请求图；resolve_only 的 scheduler/spec/Cookie/设置写入恒为空；start 的最终平台 spec/目标平台配置与旧手动解析后开始的结果一致。额外请求内容页、Cookie 串站、worker 仍持错误身份均不允许。
3. `v019-input-receipt`：只允许原短通知/弹框转为可定位同屏结果，以及在失效意图上“不再建任务/清输入/保存选项”。逐行 admission 与真实 scheduler/bulk IDs 一一对应；不得仅比较文案总数。若本机不可用从直接拒绝改为接收等待，单列该精确分支，保留全部平台保护状态。

具体迁移点：

- `tests/test_v018_e2e.py::E1` 拆成 idle preview、explicit resolve_only、explicit start、wrong-identity worker 四段。预览用请求 spy + Cookie spec/read spy 均硬失败；显式解析只 t.cn 等允许主机，目标 IG 仍 0 请求；点击开始后真正 IG spec/自身 Cookie 与节奏/验证继续成立；错误 Weibo 身份 worker 原拒绝断言不改。
- `tests/test_subscriptions.py::test_input_preview_names_the_target_of_a_short_link` 只迁移输入预览场景：未显式操作保持未解析，主动解析后正确标签与重复身份；订阅窗口/右键“加入订阅”的显式解析场景保持原合同，不能借本轮禁掉订阅功能。
- 原 router `v018-short-hops`、worker `v018-short-guard`、Sites 每跳护栏、archive wrapper、`v018_paste_identity_review`、DONE 同 URL 重试和跨页不吞断言原样保留。router 的可选取消参数增加独立测试，不改旧字面跳转图 oracle。
- 新本地模型 pin 比较结构化 rows/SourceRef/counts，UI pin 核对同一份模型被识别行/详情/按钮/receipt 使用；不能只用快照截图证明一致。
- 增加真正 Qt→控制器→真实调度/worker→loopback E2E，覆盖四流程各一次；pure model/GUI/解析不属于 disk/marker/finish 驱动，单独 pin 覆盖，不宣称旧 299460 模型已验证新交互。
- 关键反证：短链解析后编辑成别的链接、删除后重新贴同 URL、取消后再次开始、旧 worker 晚于新 worker 完成、关闭窗口、修改选项/目录/账号后回调、双击开始、目标重复/拒绝页、Sites 未就绪/异常。失效时断言任务新增=0、当前文本不变、偏好保存=0，而非只等通知消失。

## 8. 实施顺序与完成门槛

1. v0.18 验收后先定 dataclass/reason/action/来源和意图接口；用同一组混合输入样例冻结计数与 identity。不先做新弹窗、引擎或平台。
2. 输入组完成流程一和取消/编辑反证；同时文件组补来源迭代/重启定位的格式差距决定，本机组提供只读投影接口，UI 组做详情和键盘壳。冻结共享文件单写者后并行。
3. 接流程二真实导入计数、问题重导与取消；流程三真实本机门禁/设置保存；流程四空态到实际保存/等待。以四条完整可走通路径验收，不能把“有几个新标签”计作完成。
4. 定向安全/生命周期/旧 pin 后再做整体功能及串行时限验收；保留两主题、100%/150%、窄宽及 480px 高度截图，人工检查长原因、数量、可复制路径和主要动作。只读/写失败/源变更/重启各有反证。

本轮完成范围仅为以上技术计划；没有提前实现、运行测试或更改 functional-A 源/测试/工具快照。

## 以最终.18为基线的调整

.18 已修复 `_split_glued` 空白边界的增长前缀扫描；03 矩阵 fresh200/199 预览中位约 1.7/7.5ms，不能再列为 .19 成果。既有诊断实测每候选仍有 11 次 classify；.19 的新增工作是共享本地分析结果、消除重复分类，并兑现无交互预览零网络请求、零 Cookie 读取，显式开始才异步解析短链。

实际接缝仍是 `_schedule_preview→_preview_links`、`_input_route`、`_count_preview`、`_add_tasks`；短链现由 `_short_timer_obj/_resolve_preview_shorts` 自动触发，经 `_on_preview_shorts` 回流，Sites 经 `_judge_sites/_on_sites_judged` 回流。拟议 `analyse_input/begin_start/cancel_pending/apply_resolution/commit` 尚不存在，实施时再落地。router 已有 `unwrap_share_url/is_short_url/resolve_short/_follow_until`；后两者尚无取消或 deadline 参数，沿用原八跳和请求前护栏。

两个代次边界必须补实：其一，编辑文本、删除后重贴同 URL 或改变选项/目录/账号，立即失效旧 source revision 与 intent；短链及 Sites 晚到结果不得建任务、改新文本或保存偏好。其二，取消、再次开始或关闭时先递增 generation/撤销意图，再请求 worker stop；旧回调不能提交、清除新意图的 busy 或恢复预览网络 timer。仅按 URL 相等或 disconnect 不足以防 ABA；缓存更新也不能授权开始。此处仅校准计划，.18 交付前不实施。
