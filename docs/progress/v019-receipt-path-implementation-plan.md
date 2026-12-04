# v0.19 文件接收、问题定位与保存位置：技术切分计划

状态：**只读规划，未实现、未运行测试**。functional-A期间产品、测试、工具保持冻结；本轮只写本文。依据 `v019-brief.md` 的四个流程，不以旧缺陷修复充当新流程，也不在v0.18发布验收前开始实现。

## 1. 分工与共享接缝

| 简报流程 | 本计划负责 | 留给G1／root的共享边界 |
| --- | --- | --- |
| 一：文案／链接理解后开始 | 问题来源和接收回执DTO，供输入详情复用 | 本地识别／页面身份／显式短链解析由共享输入模型负责；本模块不重新classify、不加载内核、不读Cookie |
| 二：TXT／CSV／种子接收与修复 | 有界来源记录、问题清单、导出、修正项单独接收和重启恢复 | CSV列选择、BT须知／文件选择继续现有入口；不直接调用BT下载或另写一套导入界面 |
| 三：目录与本机等待 | 纯路径描述、受限后台元数据检查、等待快照投影与准确动作范围 | 改设置走主窗统一保存hook；scheduler仍唯一决定启动，不能因预览结果解除暂停／冷却／验证保持 |
| 四：首次使用到结果 | 首次开始与普通开始使用同一回执、路径结果和等待原因 | 首次空态、焦点／键盘与帮助由root连线；损坏默认值／待确认备份不能据此变成新安装 |

建议新增独立模块：

- `core/source_records.py`：有界结构化来源记录；只处理用户显式提交的内容，不做网络／Cookie／引擎判定。
- `core/receipt_types.py`：只含不可变DTO与枚举，不导入Qt、sqlite、router或引擎；与G1共享模型对齐后再定字段名。
- `core/receipt_store.py`：辅助结构的DDL、分页、chunk事务、导出；连接由既有BulkQueue事务传入，模块不另开重叠写事务。
- `core/receipt_import.py`：问题选择、修正文案预检、幂等接收意图；通过既有导入／审批路径创建任务，不写调度状态。
- `core/path_preview.py`、`core/path_preview_worker.py`：前者纯路径政策与结果DTO，后者受限独立进程元数据检查；不导入GUI／引擎／登录配置。
- `gui/receipt_controller.py`、`gui/receipt_details.py`、`gui/path_preview_controller.py`：后台任务世代、分页和可取消详情；不在widget槽里读库、读源文件或检查路径。
- `core/local_wait_view.py`：纯函数将已存在的调度快照投影为原因＋影响范围，不探测网络、不改gate。

需协调的最小旧文件接缝：G3的 `core/bulk_queue.py` 结构化记录适配与同事务hook；`gui/bulk_dialog.py` 交接一份结果／页码给新controller；`gui/mw_bulk.py` 接收结果信号。root只需在主窗绑定controller、统一设置hook及提供纯内存等待快照；G1只需交付共享识别结果。避免多人同时编辑 `mw_input.py`、`main_window.py`、scheduler或router。

## 2. 现有持久数据究竟能说明什么

以下为当前源码事实，不能把“有源文件”夸成“已有逐行回执”。

| 当前字段／接口 | 能定位／解释 | 不能推断 |
| --- | --- | --- |
| bulk_batches 的 source_kind/path/size/mtime_ns/encoding、created_at | 原来源及当前元数据是否与导入时相同；TXT/CSV/粘贴来源编码 | 内容哈希、原始片段、逐行结果；同size/mtime不能证明字节相同 |
| cursor | `_records()` 已提交的**逻辑产出序号**；重启可重放到该位置 | 物理行号、CSV起止行、字节偏移；不能显示“第cursor行坏了” |
| scanned | 非空来源记录数 | 链接数；一条记录可含多个URL，空行不计scanned |
| accepted/duplicates/invalid | 已接收URL、插入时冲突数量、无法识别计数 | invalid并非纯坏行数：无URL记录和记录内拒绝URL都会增加；不能直接把各数相加称总行数 |
| error | 批次错误或最终警告文本；CSV恢复警告最多10条，含当时物理行提示 | 全量问题列表、结构化原因码；不能可靠从中文文本反解析精确行索引 |
| invalid_reasons / undecided | Sites后判定原因**汇总**、待判定数量 | 原始坏行全量原因；invalid_reasons不是所有TXT/CSV失败的逐行账 |
| bulk_items id/task_id/url/platform/kind/key/status/error/snapshot/site | 已入库URL的任务状态、运行失败原因；page_items按id有界分页，可定位特定任务 | 源行／原始URL文案：URL可能已规范化或离线展开；id不等于源行，重复项和导入前拒绝项没有独立item |
| sources_manifest v1，9个现有键 | DB损坏后找来源并重新整批导入；变更来源需显式allow_changed | 逐行恢复或“只重导坏行”；当前reimport_source是整批来源重导，不是精确问题重导 |

当前TXT/CSV仅保留外部路径，原件可被移走；粘贴文本会在受管sources目录保存UTF8原文。`_lines`对超长物理行有界drain后只向上游产出replacement哨兵，不能从哨兵重建原文。CSV读器会把多行字段合成记录、将cells拼成待提取文本，并在坏引号时恢复首物理行／重放其余行；这些来源关系目前不随字符串产出。

**旧批次降级**：显示“该批次未记录问题行来源”，保留任务失败分页和原manifest入口；若用户显式重查仍存在的原文件，生成**新的检查回执**，注明基于当前内容／规则。不得伪造旧行号或把新检查结果说成当时拒绝集合。

## 3. 结构化来源与回执接口草案

接口均为拟定，先与共享识别DTO定稿，不作为已冻结API：

```text
iter_source_records(reader, encoding, cancel) -> Iterator[SourceRecord]
SourceRecord = {record_seq, physical_start, physical_end, byte_start, byte_end,
                raw_sha256, extraction_text, parse_state, sample, truncated}

ReceiptSummary = {receipt_id, generation, batch_id, source_display_name, encoding,
                  committed_record_seq, accepted_urls, duplicate_urls, rejected_urls,
                  invalid_records, warning_records, undecided_urls, detail_state}

ProblemLocator = {problem_id, record_seq, physical_start, physical_end,
                  byte_start, byte_end, raw_sha256, token_ordinal, reason_code,
                  disposition, item_id?, sample, truncated, reimportable}

page_problems(receipt_id, after_id, limit<=100) -> {rows, next_id, total, detail_state}
read_problem(locator, source_generation, cancel) -> VerifiedFragment | SourceUnavailable
prepare_corrections(selection_ids, edited_text, shared_input_result) -> CorrectionPlan
submit_corrections(plan, operation_id, cancel) -> ReceiptSummary
```

关键规则：

1. SourceRecord的seq必须保持v0.18 `_records` 的顺序／resume语义，不能改CSV恢复算法后继续用旧cursor。拟先把旧 `_records` 变为结构化迭代器的text薄适配；用原始正常／坏CSV／多行字段黄金语料证明逐项一致后再接receipt，不能同时维护两套会漂移的解析器。
2. 字节范围来自读取时的原始流位置；UTF16/GB18030和CRLF不能用Python字符数猜byte offset，也不能把TextIOWrapper.tell的opaque cookie当通用字节偏移。若当前适配拿不到可靠范围，只记录已证明的逻辑／物理范围并标range_unknown；精确重读前须补完二进制framer＋增量解码的专用证明。
3. 记录原始range哈希与parser版本；正常导入流读到EOF时可顺便算全源hash，避免额外整文件载入。打开问题片段时检查来源身份及该range字节hash；路径、mtime未变但range变了也拒绝旧定位。源变更时不拿旧行号续读／重导。
4. `warning`、`rejected`、`accepted_with_warning`分别计：CSV坏引号但已恢复接收的URL不是“未接收”；同一来源记录可能同时有已接收和拒绝URL。问题选择以来源世代＋记录＋token ordinal定位，不能把整行所有URL再发一次。
5. 不把Route.key当来源位置或页面身份。回执的occurrence身份独立；G1共享输入模型给出页面身份，本模块不改变冻结Route.key或现有运行中账号互斥。

## 4. 持久结构：先声明差距，再作兼容选择

**推荐方案是同一bulk SQLite增加独立辅助表**，而非每个问题写独立JSON文件或给百万item附原文。理由是问题定位、accepted rows与cursor需要同一chunk提交；分离sidecar DB无法天然与主DB原子一致，崩溃后很容易出现cursor已越过但回执丢失。此为v0.19待声明的格式变化，**本轮未添加任何表／列**。

拟分三类辅助表：

- `bulk_receipts`：receipt/batch/source_generation/parser_version、可验证来源元数据、commit seq、各单位明确的统计、detail_state；batch FK级联。
- `bulk_receipt_problems`：递增problem id、receipt FK、来源范围／hash、token ordinal、reason code、disposition、受限sample／truncated、可选item_id；唯一键覆盖receipt＋record＋token＋reason，重复恢复不能重复累计。索引仅receipt/id及receipt/reason/id，按keyset分页，不扫描OFFSET百万行。
- `bulk_receipt_submissions`：operation_id、receipt/generation、selection/edited-text digest、预分配new_batch_id、state及结果引用，用于重复点击／崩溃后识别同一次修正意图。

实施前需root格式负责人给出精确DDL／默认值／索引／外键及旧版忽略声明，再新增严格契约断言。原bulk表含义、tasks.json、waits、订阅JSON和manifest v1九键不默认改；辅助表不得作为旧版执行任务的新必要字段。旧版忽略它们只意味着没有问题详情，**不承诺旧版遵守v0.19来源交互或提交幂等**。

若不接受新增辅助结构，则降级交付只能是当前会话的受限样本＋显式重新检查，不能声称完成简报要求的“重启后精确定位与只重导修正项”。不以隐藏sidecar格式绕过声明。

### 同事务与资源上限

- 在现有 `_flush` 事务中插入问题元数据、更新receipt commit seq和批次cursor；新 `receipt_store.append_chunk(conn, chunk)`不另开连接／线程事务。数据库写失败时整chunk回滚，上一chunk仍可信。
- 新增原文sample建议每问题最多2KiB，总sample预算8MiB；分页100项。range/hash元数据另有固定payload预算（建议64MiB）和固定问题条数上限（建议100,000，均需容量验证后定），字段自身也有限长；按真实UTF8 bytes计数。逻辑payload预算不等于SQLite物理文件大小，页／索引／日志开销需另测，不能宣传“整库最多64MiB”。
- 超过详情预算时**不能静默截断后仍说已完整记录**。优先在当前记录提交前停为“问题详情容量已满，未继续接收”，保留上一commit和原来源；可复用既有interrupted状态＋receipt的budget_full原因，不能让后台已结束而UI永远显示importing。允许用户导出已有问题／拆文件后显式处理剩余部分。若产品选择继续整理，则detail_state必须明确incomplete，未保留尾部不得提供“全部精确重导”。两种策略需启动前决定，不能在实现中随机选择。
- 一条合法来源记录当前上限1MiB，CSV缓冲最多64物理行；保持这些界限。过长行只存范围、hash与受限样本，不复制无限原文，也不把截断URL视为可运行修正项。读源／导出／分页都在后台。
- DB损坏沿用G3既有close所有连接／generation失效／原库另存与manifest恢复；新controller收到旧generation结果必须丢弃。修复库后旧locator不能自动绑定到恰好相同的item id。

## 5. 导出与“只重导修正项”必须形成一次完整提交

导出默认是用户选定问题的UTF8 JSONL／纯文本，不自动写到源文件旁。结构化导出含原因、可读来源名、真实记录／物理范围、原样可恢复片段及truncated/reimportable；不要导出batch.template里的Cookie配置、代理配置或整份设置。二进制损坏样本可使用明确标记的base64；仅供看问题的截断样本必须标不可直接重导。

导出动作显式选择目标后才能写；禁止目标等于来源原件、bulk DB、manifest或它们的备份。使用同目录临时文件、flush/fsync、成功后replace；失败／取消保留原件，不能先删旧导出。外部导入的“回执文件”只当数据，不自动读取其source_path或执行它提供的路径／模板；本机来源回读仅经受管receipt id查库。

精确修正流程：选问题id→仅展示该问题token／无URL原记录→用户编辑→共享输入模型重新纯本地识别→区分本批已接收页面、原拒绝项和新修正项→显式提交。已接收同一页面不自动再跑；若用户要重试本批已失败任务，走现有retry动作，而非再建一批。混合行中的已接收兄弟URL默认不进入修正文本。

提交须有稳定operation_id；同一id与相同selection／内容返回同一new_batch_id，内容不同则拒绝复用。建议先受管落盘修正源并fsync，再在单一DB事务中建立paused批次行＋submission关联；不要先调用现有import_text随机建批，事后才记幂等日志。manifest失败时保持paused、submission标需要恢复，原文仍在，不能自动开始。之后复用原 `_import`、平台审批与worker护栏；成功回执才能清“本次待修”输入。

取消发生在提交前：无新批次。发生在chunk接收后：清楚展示已保存／未接收部分，原批次不变、修正批次不开始。若“撤销加入”时某任务已开始，返回实际不可撤销项，动作改为取消任务且保留已保存文件，不能把全批谎称已撤销。

## 6. 路径预览：只读不等于不会联网

不能把 `Path.exists/stat/resolve`、`os.access`、`shutil.disk_usage` 放进GUI槽；更不能认为移到线程就不会触发SMB连接、凭据、云文件召回或设备等待。当前 `task_state.root_available` 会exists盘符／共享，`free_space`会逐父exists再disk_usage；这是生产检查，**不能直接用于新预览**。`ProbeCache.get(wait=None)`同步执行，wait非零也会阻塞调用方；GUI只可用已缓存结果的peek，不能顺手调用get。`net_reachable`涉及DNS／代理连接，预览禁用。

建议三层：

1. **纯描述** `describe_path(raw, platform_rule, known_folder?) -> PathDescription`：只做词法分类、显示根目录与平台／作者占位规则；用PurePath等纯操作，不调用resolve、exists、expanduser或打开文件。已知真实folder来自已有任务结果，不从候选名字猜。
2. **保守本地政策** `classify_probe_target(raw, os_mapping_snapshot) -> ProbePlan`：UNC、设备／扩展UNC、映射远程盘、未知映射、相对路径无法锚定时直接unknown/unprobed。路径含本地盘符不证明所有后续分量都本地：junction／symlink／cloud reparse可转远程；在平台后端不能证明“不跟随这些边界”之前，只检查已证明本地的卷根元数据／空间，不对任意子目录stat，更不报“目录可写”。
3. **独立进程检查** `PathProbeRequest{id, generation, lexical_path, allowed_scope, deadline}`→`PathProbeResult{state, checked_at, directory_state, free?, total?, limitation}`。仅可读元数据，不mkdir、写测试文件、枚举目录、DNS、shell、凭据或Cookie读取；禁止自动fallback到网络API。目录权限只能报“尚未验证写入权限”，exists成功不等于可写。

严格“不触发网络凭据”的保证来自**调用前拒绝不安全目标＋后端不跟随重解析边界的能力证明**，不是超时或把弹窗隐藏。若只用标准库无法证明任意目录探测安全，先诚实显示“目录尚未检查”，仍可展示纯规则和可信本地卷空间；不可为了填绿勾偷偷调用stat。受控本地路径元数据后端需独立Windows专项审查后才扩大目录检查范围。

后台检查必须有真正取消界限：FnWorker(abandon=True)只抛弃结果，不能中断OS调用，连续编辑会留下多个daemon线程，不适合作为无限路径探测池。建议一个后台service管理最多1个运行子进程＋1个待处理请求，变更合并到最新世代；子进程有短deadline（例如1秒，待专项测量定），超时终止自己拥有的进程并报unknown，不创建无限新进程。GUI只收排队signal，不wait、join或communicate；窗口关闭取消订阅／请求，迟到结果按generation丢弃。

子进程无窗口，只导入stdlib和path_preview政策，stdin/stdout JSON均有长度界限；不启动完整应用／QApplication。设置错误模式只能辅助避免设备提示，不能替代前述拒绝网络／重解析路径政策。实际首次写入仍在用户明确开始后交生产worker验证，预览unknown不假报永久不支持。

## 7. 本机等待只能读快照，动作回到既有主窗流程

回执区显示“已加入，等待本机条件”，原因可以同时有本机等待、用户暂停、平台冷却、验证保持；不能只留最后一条文案。新 `local_wait_view.project(snapshot, receipt_task_ids)`按任务／目录／平台给影响范围。

现有 `TaskState.local_wait`、GUI已有wait文本、scheduler `_root_holds/_disk_holds/_net_holds`是来源；`_local_gate_parts`明确无I/O。不要把整个`gate_text()`称纯快照：它调用held_platforms，后者可重读login_guard文件。root可提供一个在调度线程生成、只复制内存的 `peek_wait_snapshot(ids)`或桥接快照；未知guard状态保持unknown，不为了UI新开保护文件。

“重新检查”只发给本地probe service或既有调度的显式重查入口；不直接调用net_reachable，不访问账号平台。“修改保存位置”调用 `mw_dialogs._open_settings_tab`，只在保存成功走原_refresh_queued_specs／资料库路径处理；运行中任务路径保持生产既定规则，不在controller遍历改spec。不要调用go_on_disk冒充普通重查，也不调用release_verify或清pause/cooldown。

首次使用同样消费这些结果；settings_reset_pending、tasks恢复sidecar、guard只读／损坏确认仍有更高优先级。空态不应以“没有任务”推断新安装，亦不发布自动覆盖恢复动作的新提示。

## 8. 可测fake与完整离线验收切分（均未执行）

| 独立目标 | 可控fake／输入 | 必须观察的结果 |
| --- | --- | --- |
| 来源帧与兼容 | bytes reader：UTF8/UTF16/GB18030、CRLF、CSV跨行、坏引号恢复、1MiB边界、300行5URL、150URL加注释 | seq与旧产出逐项一致；物理／byte范围和raw hash确切；bounded read无整文件read；警告不当拒绝 |
| 原子回执 | 临时真实SQLite＋chunk写后故障／disk-full／锁；取消在事务前后 | cursor、items、problem元数据同提交或同回滚；重启不重数；receipt_state准确；原源字节不变 |
| 问题回读 | FakeSourceProvider先同size/mtime改选中range，再删除／占用／换代 | 不能凭旧offset拿错行；明确source_changed/unavailable，仍可导出已存片段，无猜测行号 |
| 容量与导出 | 每chunk大量问题、sample预算耗尽、超长行、export writer短写／replace拒绝／取消 | 内存和落盘预算固定；截断不可重导；导出原件不变；无预算尾部不谎报完整详情 |
| 精确重导 | 一行含好URL与坏token、已完成好页面、两次点击同op、提交后崩溃再启 | 只接修正项；已接收兄弟不再跑；稳定batch关联；源／原批次不变；busy保留修正文案 |
| 路径无副作用 | FakePathBackend记录每次metadata／禁止写API；UNC/映射盘/reparse/cloud/相对/断盘；卡死小helper | 自动预览不调用不安全路径API、不写文件、不DNS/连接/读Cookie；超时unknown，进程数有界，GUI心跳继续 |
| 路径晚到与设置 | fake clock/process完成世代A晚于B；关闭窗口；设置取消／save失败 | A不覆盖B；无孤儿GUI线程；取消不改路径；保存失败不刷新有效spec；queued/running各按原规则 |
| 等待与保护共存 | 真实scheduler假root低空间，同时IG held＋cooldown＋用户pause | 回执显示多原因；修本机后保护仍在，目标平台请求仍0；未获许可的任务不启动 |
| 四流程接通 | 可见Qt→真实receipt／SQLite→真实scheduler／worker→loopback fake；重启一次 | 来源问题可定位且只重导修正项；接收不冒充开始／文件已保存；键盘可达、两主题100/150%及480px主要动作可达 |

现阶段不创建这些测试，不改v0.18参数或门禁。启动0.19时先对简报列出的旧input/main低项做正式复验；确认旧缺陷要单独记收尾，不把修复数量混入新功能完成度。

## 9. 建议实施包顺序

**包A**：共享DTO接缝定稿＋source_records与旧输出兼容证明；**包B**：辅助DDL精确声明＋同事务receipt／容量预算；**包C**：新详情controller＋导出／修正幂等接收；**包D**：保守路径政策＋受限独立probe＋等待快照投影；最后由root把四流程、首次空态、设置统一hook与键盘截图连起来。

每包尽量只改新增模块和明确一个旧接缝。必须先解决的决策是：辅助表格式、详情预算耗尽策略、目录元数据后端的本地／不跟随重解析保证、共享页面身份与接收结果字段。未完成这些不能以“已加几条提示”宣布v0.19完成。

## 以最终.18为基线的调整

仅规划，未实施。0.18已修startup通知幂等、订阅专用.bak、durable/只读保护，均属基线，不计0.19成果。

1. 来源/取消组复用BulkQueue.import_file、resume_import的cancel/progress/halt，以及get_batch/page_items。cursor仍是逻辑序号，invalid_reasons仅汇总，manifest v1九键缺物理行/字节范围、片段hash及token对应；新增问题账须声明DDL。保留cancel不分发、halt可恢复，reimport_source仍是整批重导。
2. 路径组复用TaskState.local_wait、Scheduler._local_gate_parts、ProbeCache；缺按回执任务分组的纯内存等待DTO及安全目录后端。root_available有I/O，不能在GUI预览调用；UNC/映射盘/reparse未证明安全则报未检查，后台检查有界只读，不创建文件或触发网络凭据，不解除平台保护。
