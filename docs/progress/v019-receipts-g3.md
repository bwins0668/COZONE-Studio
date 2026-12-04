# v0.19 流程二：来源、接收回执与修正（G3）

状态：已实装并完成定向GUI/SQLite/真实loopback worker闭环，待root统一完整门禁；各节保留历次证据与明确边界，不以局部通过宣称发布通过。0.18已交付基线15e686d，文档HEAD f3482e5；仅临时合成数据，不真实账号/平台、不安装包。G3独占bulk_queue/mw_bulk/bulk_dialog及新receipt模块；G1拥有输入模型与编辑器，root拥有主窗/快捷键，G2路径与等待。旧input-2文件/drop证据单列；input-3/4/8/10/11由G1实际复放，不重复写其文件。

## 第一步：接入契约与格式声明（先于实现）

G1已确认：`_bulk_add_text(...,start_when_ready=False,intent_id=None)`及BulkDialog.import_text/import_file同名kwargs。文件接收默认暂停；显式Start才True，且不绕过既有批准/保护。回执dict含receipt_id=batch_id、intent_id、state、accepted/duplicates/rejected/invalid_records/warnings/undecided、committed_record_seq、detail_state、start_requested，由调用侧转换G1 frozen AdmissionReceipt；SourceRef物理行闭区间1-based，record_index1-based。不把逻辑cursor当物理行/字节offset。

新增三辅助表，原bulk列/索引、tasks/waits/subscriptions和manifest v1九键不改。仅新receipt路径创建表，旧版按名字读原表并忽略新表；回退期间没有新增问题详情保证，升级后仍可读已有详情。DDL如下（实现若改变必须更新本节并向root声明）：

```sql
CREATE TABLE IF NOT EXISTS bulk_receipts (
 batch_id TEXT PRIMARY KEY REFERENCES bulk_batches(id) ON DELETE CASCADE,
 source_generation TEXT NOT NULL, source_sha256 TEXT NOT NULL,
 parser_version INTEGER NOT NULL DEFAULT 1,
 detail_state TEXT NOT NULL DEFAULT 'importing',
 committed_record_seq INTEGER NOT NULL DEFAULT 0,
 accepted_urls INTEGER NOT NULL DEFAULT 0, duplicate_urls INTEGER NOT NULL DEFAULT 0,
 rejected_urls INTEGER NOT NULL DEFAULT 0, invalid_records INTEGER NOT NULL DEFAULT 0,
 warning_records INTEGER NOT NULL DEFAULT 0, problem_count INTEGER NOT NULL DEFAULT 0,
 sample_bytes INTEGER NOT NULL DEFAULT 0, metadata_bytes INTEGER NOT NULL DEFAULT 0,
 intent_id TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS bulk_receipt_problems (
 id INTEGER PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES bulk_receipts(batch_id) ON DELETE CASCADE,
 record_seq INTEGER NOT NULL, physical_start INTEGER NOT NULL, physical_end INTEGER NOT NULL,
 byte_start INTEGER NOT NULL, byte_end INTEGER NOT NULL, raw_sha256 TEXT NOT NULL,
 token_ordinal INTEGER NOT NULL, disposition TEXT NOT NULL, reason_code TEXT NOT NULL,
 reason TEXT NOT NULL, token TEXT NOT NULL DEFAULT '', sample TEXT NOT NULL DEFAULT '',
 truncated INTEGER NOT NULL DEFAULT 0, siblings TEXT NOT NULL DEFAULT '[]',
 UNIQUE(batch_id,record_seq,token_ordinal,reason_code)
);
CREATE INDEX IF NOT EXISTS bulk_receipt_problem_page ON bulk_receipt_problems(batch_id,id);
CREATE TABLE IF NOT EXISTS bulk_receipt_submissions (
 operation_id TEXT PRIMARY KEY,
 parent_batch_id TEXT REFERENCES bulk_receipts(batch_id) ON DELETE CASCADE,
 payload_hash TEXT NOT NULL,
 new_batch_id TEXT UNIQUE REFERENCES bulk_batches(id) ON DELETE SET NULL,
 state TEXT NOT NULL, created_at REAL NOT NULL
);
```

辅助problem只持久问题/警告/重复及其混合记录兄弟结果，不给百万正常项无谓复制原文。范围对应完整原始记录，token_ordinal指该记录提取顺序，不假造CSV解引号后的token字节offset。样本最多2KiB UTF8/项、总8MiB；metadata按实际UTF8 payload计最多64MiB，问题≤100000，分页≤100。兄弟结果有界，截断须明示。预算在同chunk事务内先检查，超过则回滚整个未提交chunk，暂停并标budget_full/partial，保留前一已提交cursor及原来源，不静默丢尾。

源身份以真实字节SHA256及generation为准，精确物理/字节范围来自二进制分帧，不用TextIO opaque cookie或重编码字符长度猜测。先用黄金语料证明新记录text逐项等于0.18 `_records`，含CSV坏引号原恢复顺序；旧方法先不删，作为独立比较锚。

operation_id全局主键，payload_hash包括parent generation、选择problem ids、edited text及必要本次选项。首次修正源先受管fsync，再以一个SQLite事务建立新paused批次+receipt+submission；同op同payload返回原子关联，异payload拒绝。parent删除可cascade删除submission，但绝不删除实际已接收子batch；子batch独立生命周期，删除后submission.new_batch_id置NULL，同op不能偷偷再建子批次。导出不含template/Cookie/代理配置。

## 验证进度

- 当前仅完成源阅读、API对齐和上述精确格式发布。尚未实施/运行黄金、旧input复放或GUI流程。
- 0.18已修startup通知幂等/专用.bak/durable只读保护均是基线，不计0.19成果。

## 第二步：二进制来源帧与冻结解析黄金

已新增core/source_records.py，保留0.18 BulkQueue._records作为独立黄金锚。UTF8/UTF8-BOM/UTF16/UTF16BE/GB18030，TXT与CSV各逐项比较，覆盖跨行字段、坏引号回放、CR/LF/CRLF、超长行后续好行；另独立核实际bytes切片hash、UTF16 BOM在首record字节范围、同大小源改写拒绝旧定位、40万字节超长行有界drain。首批13项定向通过（0.52秒），未跑全套/负载。

记录范围由实际扫描到的binary segments累计；多字节编码不通过TextIO.tell或重新encode文本猜偏移。超长行只保留受限样本并完整流式hash，CSV继续沿旧64物理行缓冲/坏引号回放次序。加入替换解码的独立warning标记，不改变旧extraction text。

## 第三步：事务回执、问题分页与显式修正

新增receipt_store/receipt_import，接收chunk内bulk_items、bulk cursor、问题明细、实际accepted/duplicate/rejected计数同一SQLite事务。重复依据INSERT真实结果，混合记录兄弟结果按token顺序保存，最多16项并明示余数。原批次已接收内容（包含已完成内容）不会在修正子批次重跑。稳定opid+完整payload hash在new batch/receipt/submission同一事务关联，异payload拒绝；父回执删除不删除真实子批次。模板/Cookie/代理配置不进入问题导出白名单。

补充submission.state的辅助语义（DDL无变化）：`files:importing/complete/partial/failed`为一次多文件接收组，parent/new_batch均NULL，不拥有真实批次；payload_hash覆盖来源顺序和设置。真实文件子op由group id+该digest+序号派生，每子op仍唯一拥有其真实batch。组最多100文件，超限整次拒绝；串行单worker，不因busy漏掉第二文件。每文件失败与未处理尾部诚实返回file_results，组不自动开始任何批次。该辅助状态旧版不读取，不改旧bulk_ops或manifest v1。

详情页每次最多100问题keyset分页，背景线程查DB、验证全源SHA256和记录范围hash、导出及修正；GUI不读取来源或等待OS I/O。原片段显示限8KiB并提示截断，问题样本每项2KiB；原件改变/不可读仍可读已保存样本、导出后修正。导出独占临时文件、flush/fsync/replace，失败/取消保留既有输出；受管来源、源原件、bulk数据库及wal/shm/journal/bak禁止覆盖。共享后台槽限制关闭后尚未返回的源读取，不以重复打开产生无限读线程。

BulkDialog新增receipt_ready、import_files、open_receipt(batch_id)/open_receipts(batch_ids)。多文件详情后台读真实来源名，下拉选文件查看问题，不显示内部UUID作为文件名。文件默认paused，收据完成与实际开始分开；显式Start才在当前intent检查后后台查批次，再走原media/BT授权和scheduler生产门禁。GUI不root_available探测。接收回调先通知G1保存当前真实accepted意图偏好，再清框；输入变更/ABA不清旧文本，不覆盖新内容。

## 第四步：正式失败/取消/恢复验证与原input缺陷区分

先13项来源黄金0.52秒；加入真实SQLite回执后18项0.96秒；真实Qt详情关闭、修正与导出及旧queue/dialog合计70项4.90秒。随后跨chunk预算、UTF16跨行CSV中断重启、取消、同大小源中途改写、manifest短写保原件、导出短写/临时文件占用、父子独立生命周期累计77项5.57秒。新发现并修复：manifest已在DB提交之后失败时，旧import_text错误清理会删除DB已引用的唯一粘贴源；现在只在可证实未被DB引用时清理，DB不可读亦不猜测可删。正式故障测试验证保源并可恢复整理。

加入多文件串行幂等/错误不丢尾/取消未读尾部/真实来源名切页及旧g3_gui后96项11.51秒通过。此前旧g3_gui首轮91P/2F已保留事实：一项固化默认自动ready（.19需求改为paused，新增无dispatcher任务断言）；另一项slow(*args)测试包装器不能转发新receipt_chunk，改为**kwargs并保持退出中断/恢复全部断言。shutdown已不在GUI wait，测试使用wait_orphans等待后台确认停止后再模拟重启，未改产品时限。

上述默认暂停为.19新接收语义；0.18 startup通知/专用.bak不是本版成果。原input-2文件/drop当前发现mw_input仍小文件GUI同步读/计行/直贴，已向G1发确切接缝，由其拥有文件统一改为后台receipt；尚未用该段源码声称问题已闭合。G1输入3/4/8/10/11另负责，不混计本组修复。

已跑本组Ruff首轮通过；最终完成前仍需主窗文件/大输入接缝、分页与附加异常定向，不宣称完整功能仅以DAO通过交付。全部用合成文件、隔离profile，无真实账号或外网。

## 第五步：真实主窗接缝、失败反证与收尾

真实主窗显式大输入三分支已覆盖：正常接收complete后保存当次偏好一次、清框、batch实际ready；ABA（改文再改回同字）及选项改变则保原文、不保存、不批准，batch仍paused。接收前按G1 editor intent判断；接收后自己的clear不使已接收的Start失效，后台批准按batch generation/退出/后续用户pause-cancel判断。文件意图ID与editor intent分离，文件结果不保存输入偏好。G1桥首次真实2文件反证只有首batch_id，修后又因过宽late guard挡住file operation，两次实际红证均已送G1并保留正式test；最终真实完整ID/逐源事实通过。

原input-2文件部分正式复放：实际Qt拖CSV（120 URL+表头/姓名）和TXT（150 URL+100备注）一次drop得到两个真实回执，accepted120/150、invalid_records1/100，输入原文不动，两批paused；重复同文件drop accepted0/0、duplicates120/150，重复问题持久且原批次pending120/150不变。保留既有bulk_active_key对pending/claimed全局唯一规则；此前我仅看到batch内unique而推测跨batch无去重不完整，已在实际反证后明确纠正，未据错误推测新增source SHA复用。终态独立再导入仍为旧合同，correction另排除parent终态。普通300行文本drop由G1输入流程负责，本组不据文件复放冒称覆盖其文本分支。

文件先接收时没有根probe；用户明确Start之后，实际scheduler在根不可用时留下QUEUED/root等待，所有probe均后台、无下载worker/proc启动，peek_wait_snapshot/project真实显示root。root批准的小接口BulkDispatcher.task_ids_for_batches(batch_ids)与原_ids/_keys在同ids_lock发布不可变batch映射，只读内存，不查DB、不读resident；原调度不变。root首用判断所需_bulk_initial_summary_received仅运行期flag：初始化False、实际summary抵达后True，不新增持久字段。

本组新模块收尾自审先红后修两处实际缺陷（均是本组新代码，不能算旧缺陷或需求变更）：

- 详情页保留旧选择、父批次被删、新问题复用SQLite INTEGER id时，原查询误读另一batch原文。正式Qt反例1F0.79秒；read_problem新增batch_id范围、GUI捕获该范围后通过，DDL不变。
- 被2KiB样本预算截断的问题token曾自动预填成较短URL。正式Qt反例1F0.79秒；截断记录不自动预填，要求手填完整修正链接，原字节定位/hash/样本仍保留。不是关闭URL解析或放宽截断。

修正记录的parent重复与新accepted同处一行时，兄弟结果漏记parent duplicate，正式同记录反证1F0.51秒后补齐；保留实际ordinal源序，避免把真实INSERT duplicate重复计入兄弟列表。最初增强断言误把两个逻辑记录当成同一兄弟范围，已先纠正测试为同一记录再复证，并未据该错误断言改产品。

补齐并发同intent双提交只生一个batch/一个受管源、receipt创建短失败整事务回滚并保外部来源、UTF16/GB18030/混合损坏字节/坏CSV/超长物理行后续好URL、keyset100/100/5翻页。已创建批次若由不写receipt的旧冻结parser继续整理，bulk cursor与辅助checkpoint不一致时仅投影legacy_modified/partial，明确‘详情只覆盖此前已保存部分，不能推断其余无问题’，不改旧parser/旧表。普通save/旧版往返不伪造缺失物理/字节位置。

本组新来源/核心/Qt三模块现47项通过（4.30秒，4条旧QDrag构造器弃用提醒）。最终与旧queue/dialog/g3GUI及G1 input_flow合并7模块134 passed / 18.17秒，raw日志：`C:/Users/lvgua/AppData/Local/Temp/og/v019-g3-final/raw.log`；同目录snapshot.json保存完整命令、退出0及12个本组source/tests运行前后SHA一致。此前包含root input_experience的一轮139P/1F19.37秒：唯一失败为其首summary一秒等待未到；单项复验通过不当作根因修复，已交root继续事件/触发调查，未调整本组时限或隐去该失败。上述最终7模块没有将仍由root修改中的experience纳入稳定声明。

root后续授权的旧test_v017_input仅两函数范围已与G1确认迁移：dropped_files viewport/window改等真实后台receipt，保留torrent、GBK/BOM、500CSV、7000备注、重复源原件、两个list与docx反馈；busy断言多文件入口拒读且源/当前输入不变。3 passed / 2.40秒。其余旧预览/Short/Sites/磁力/fixture由G1负责，本组未改。

### 明确未持久边界与不扩项决定

来源完全打不开、在_create之前就不存在/权限拒绝时，本次file_results显示真实源名/错误，group保存files:*状态，外部原件不动；尚未持久保存这类前置失败的逐源路径/原因，重启后的精确定位承诺仅覆盖已经创建的batch。root已明确本轮如此披露，不额外增加result_json字段/DDL或假造未知hash/byte范围。关闭或取消无法让操作系统尚未返回的读调用立即返回；GUI从不join该读线程，同BulkQueue后台槽未释放前拒绝新来源读，避免无限叠加。预算满按完整chunk回滚，尾部未接收，必须拆分来源，不声称百万行均被完整接收。

### 本组文件清单与当前状态

产品：core/bulk_queue.py、core/bulk_dispatch.py（仅内存映射API）、core/source_records.py、core/receipt_store.py、core/receipt_import.py；gui/mw_bulk.py、gui/bulk_dialog.py、gui/receipt_details.py。新定向测试：test_v019_source_records.py、test_v019_receipts.py、test_v019_receipt_gui.py；旧测试窄迁移test_v016_g3_gui.py两处语义/包装器及test_v017_input.py两个function。本文为完整接入/DDL/证据交接；无新依赖、无真实用户profile/账号/平台请求、无全套/构建/重负载。当前产品停止扩项，等待root统一旧回归与全门禁；不能用本组target通过代替发布验收。

## 第六步：主代理追加的只读显示安全复核

root指出共享输入view的RLO/ZWSP显示问题后，本组在真实文件名、问题原因和原片段独立补正式反例，1 failed / 0.75秒，确认为本组receipt_details同类缺口。仅显示层复用现有bt_files_dialog.display_name：文件下拉Display/tooltip/accessible、表格Display/tooltip/accessible、只读原片段均标记方向/隐藏控制字符；只读片段显示保留换行结构，summary强制PlainText。原字符另存_original_raw，复制仍精确原字符（有界8KiB片段），修正editor不默改、来源bytes/hash/导出不改。正式测试验证三种隐藏字符全部不再裸露，clipboard/editor仍raw且原件bytes未变。对应正式反例与本组三模块合计48 passed / 4.37秒；保留134项前一稳定快照，明确该134日志早于此次显示补丁，不能冒称其包含新补丁。

该补丁为root明确追加安全复核范围；没有新功能、DDL或预算变化。最终本组Ruff与git diff --check通过后冻结，根目录全源/旧输入其余节点/整体发布门禁交root/G1协调，任何未覆盖不据本组定向通过而称已验收。

## 第七步：root要求补足真实worker文件验收（不改产品）

新增唯一代码文件tests/test_v019_receipt_e2e.py，仅复用test_v018_e2e.world这个fixture，不调用任何旧test函数。两条定向首轮2 passed / 9.64秒；去除局部lambda赋值风格后正式保存raw轮2 passed / 11.55秒（4个既有QDrag弃用提醒），Ruff通过。正式原始合并输出与9文件前后源SHA：`C:/Users/lvgua/AppData/Local/Temp/og/v019-g3-receipt-e2e/raw.log`、`snapshot.json`，退出0，全部所列源码/新测试字节前后一致。产品没有变动。

第一条从真实MW拖入UTF16 CSV开始：paused收据→打开源问题→关闭并重开详情，物理行/真实byte范围/record hash一致→先通过实际批量继续按钮/生产dispatcher/scheduler/真实Pinterest worker完成parent→parent终态后修正记录同时包含已接收旧Pin与新Pin，子批次只接新1项/重复1项→再次实际继续→子worker完成。核对两完整JPEG文件1538/2050字节精确相等，Pin API顺序仅123、124各一次，图片也各一次，原件字节不变。parent先终态再修正，故旧页不重跑不能仅归因于active-key索引。world父子进程都拒绝非loopback网络，非FakeEngine，不以文件存在或前缀代替完整字节核对。

第二条从只有batchIDs、没有taskIDs的真实文件收据开始，显式Start后真实root门禁排队；root主窗等待pane通过task_ids_for_batches取得该文件真实任务ID，显示‘等待保存位置’，peek/project同为root，无worker/proc及HTTP。随后真实‘检查本机’按钮仅做检查/缓存过期，保队列暂停、Pinterest冷却精确until及Instagram合成验证hold。两条在启动既有DB初始化结束后均包裹BulkQueue._connection spy，若任何接收/详情/等待UI在GUI线程查询SQLite即失败；测试自身核对batch通过一个独立有限线程池读，未用GUI查DB凑证据。

本轮只追加测试与本段记录，不扩产品/表结构；新模块需由root纳串行验证阶段名单，避免今后与重负载门禁并发。本组重新冻结，等待root统一验收。

## functional-a期间两条旧合同的只读迁移预案（尚未授权实施）

本段只读源码准备，functional-a仍运行；不改产品/测试/tools、不运行pytest。只针对root指定的test_contracts_v017_gui两个正式失败，实施必须等root明确解除冻结。不能把这些旧预期失配当新的已修产品缺陷。

### test_stub_dropped_files_imports_torrents_and_refuses_the_rest

保留`InputMixin._dropped_files(self, paths)`精确入口约束。保留TORRENT大小写扩展名走_import_torrents、种子反馈、目录/未知类FILE_KINDS_ONLY、空paths不调用torrent等原边界。TXT和300条CSV不再期待即时填editor或旧“约N行”文字：接真实后台file receipt，等待本次receipt到达且import worker结束，分别精确核accepted2/300、真实batch paused、无dispatcher驻留、源bytes不变、editor原文不变。不是mock一个True然后直接声称已接收；启动意图反馈和真正完成分开。此节点不重复DAO问题分页测试。

旧节点只mock大文件_bulk_import_file，现在生产_dropped_files统一走_bulk_import_files；迁移该处不能保留失效spy以为覆盖了真实入口。需要spy时只记录并转调真实多文件入口，不绕过结果。

### test_bulk_hooks及唯一Fake辅助

严格保留并扩展signature约束：参数顺序必须精确为`self,text,force,start_when_ready,intent_id`；self/text为原POSITIONAL_OR_KEYWORD且无默认；后三者均KEYWORD_ONLY，默认依次False/False/None。不能删除signature约束、改成子集检查或接受任意**kwargs。`_bulk_import_file`仍精确`self,path`，原path位置调用不变。

显式验证原调用`w._bulk_add_text(few)`、`w._bulk_add_text(few,force=True)`、`w._bulk_add_text(many)`及`w._bulk_import_file(path)`继续可用；inspect.bind也可精确证明旧self/text位置绑定仍成立，同时第三个位置实参（原本就不是合法force传法）仍拒绝。追加一次显式start_when_ready=True/稳定intent_id调用，断言两个值被原样传给dialog，不能只查默认签名而不查实际转发。

唯一_FakeBulkDialog.import_text应显式增加同名kw-only参数并记录两值，不使用通吃**kwargs；其import_file(path)保留原协议。少量非force仍返回False且不调用dialog；force路径bool仍表示接管请求；fake接受但尚未发完成receipt时输入应保留，不能继续固化“请求刚交出就清框”。fake拒绝/无队列、large旧调用、file成功/忙/无队列等原布尔边界全部保持。若本节点验证清框，只能显式送complete且accepted>0的同intent回执后检查；不能让fake接受本身冒充durable完成。真实当前/ABA/偏好/Start已由新正式Qt与worker用例独立覆盖，不在此用stub替代其证据。

### fixture退出的静态发现

该文件make_window当前只`hide()`、`sched.shutdown()`与`indexer.stop()`，未统一走_shutdown。新controller/path服务、应用级shortcut filter、bulk dispatcher和timer的关闭在生产`_shutdown→_close_input_experience/_stop_bulk/...`链，不在上述旧fixture三步里。建议root轮次退出授权后，将这个fixture逐窗调用完整_shutdown并hide，保留异常清理路径，不在GUI上新增无限等待，不改既有测试时限。需确认InputController.closed、PathPreviewController.statistics()['closed']及bulk线程停止等与已有生命周期证据一致；本轮只静态指出，未运行或宣称已复现资源泄漏。

## functional-a退出后的精确迁移与额外私有接缝授权

root确认functional-A实际exit1/499.094秒，36失败并因Qt主题卡住/source变化中止，该轮仅作诊断，不能计完整通过。解除冻结后，本组只认领contracts_v017_gui两个节点及统一_shutdown fixture、bulk_input_integration两项、review_bulk_gui失败原文一项、timing_g3_review两项。原始正式失败以`Temp/og/v019-functional-a/diagnostic-summary.json`为据，不把静态预案当修复证据。

第一批精确迁移19 passed / 2.21秒：

- dropped_files保精确(self,paths)及torrent大小写/反馈、目录拒绝、空输入边界；TXT2条与CSV300条分别等本次真实receipt/worker结束，核实际accepted、paused、源bytes/editor不变、无dispatcher驻留。没有mock True冒充完成。
- preview_source原1000条约35KiB仍属可精确读取的≤64KiB路径，count=0是‘不使用大文本物理行估算’；测试保该事实，再用6000条实际大文档，禁toPlainText整文读取并核6个sample blocks/6000物理行，未放松有界预览。
- 真实大输入显式Start提交后先保原文，等待真正receipt完成并已claim再核清框；总pending+claimed=205、主列表窗口上限/paused backlog不算active、tasks.json不混入bulk记录等原断言不变。
- 源失败不再先清框再等返回，而是在后台前后都精确保原文；仍必须等后台失败真正发生，核batch.failed/精确error及受管源全文，不能用本来就没变的文本predicate让测试提前结束。
- hold两处stub增加明确的store generation和真实batch字典，等待FnWorker实际批准完成；原剩余数量、通知只有一次、清除后可重新出现、counted=False无误导×N全部保留，未改文案期望或加时限。
- contracts的make_window teardown改完整_shutdown再hide，让controller/path/应用事件过滤器、bulk dispatcher及timer走生产清理；不再只关scheduler/indexer。

G1随后指出另一实际产品回归：≤64KiB的大输入、accepts_sites=False时，原应只交内置URL而把unknown留原框；新统一全文bulk路径丢了这一分支。root明确批准最小私有接缝再加两个kw-only参数，故此前预案的精确5参由授权精确变为7参：

`_bulk_add_text(self,text,*,force=False,start_when_ready=False,intent_id=None,source_text=None,remaining_text='')`

没有持久格式/DDL变化。text仍是真正后台接收内容；source_text只作为原编辑器全文守卫，None时与旧默认行为完全一致；remaining_text只在真实complete且accepted>0、原intent/current与源全文仍匹配时替换，不能提前清框/吞unknown/晚到覆盖。失败恢复针对source全文而非筛过的backend。source_text不冒充后台源文件的字节hash；持久定位/hash仍只对应真正交给后台的来源，unknown留在原编辑器。

G3新消费者反例先因新kw未实现2F0.97秒；最小实现后2P1.12秒，并追加后台失败分支后三项3P1.50秒：205条backend真实接受、current只留unknown、ABA仍保完整原文、失败0接收保原文，且接收默认paused不派发。这里是消费者接缝验证，StartIntent为合成捕获意图，不能冒称已独立覆盖G1真实_add_tasks分流。G1另报告实际_add_tasks两个参数case已用SQLite核248内置/250总量及两个unknown的原分隔符精确保留；其原21项19P2F仍如实记录，两项别的输入文案/类型由G1修，不包装成全绿。

contracts test_bulk_hooks严格约束有序7参，self/text的原位置参数及无默认、五个kw-only的精确默认和类型均核验；第三位置force仍拒绝。唯一Fake仅显式接dialog实际拥有的start_when_ready/intent_id，不通吃kwargs；旧text位置调用、旧file(path)、few非force/busy/无队列均保。fake受理不再断言立即清框；另显式complete回执后才核消费，并核新两个私有源守卫参数不误传给backend dialog。

指定5模块含完整contracts/g3通知回归及新receipt GUI已62 passed / 14.01秒（随后另添的失败消费者分支为上面3项结果）；本组Ruff通过。此处统计按每轮真实输出，不拼接为全套通过；最终稳定快照/日志将在小集成后另报，整体functional/timing门禁仍归root。

最终本轮指定5模块63 passed / 14.05秒，4条旧QDrag构造器弃用提醒未隐藏。原始合并日志：`C:/Users/lvgua/AppData/Local/Temp/og/v019-g3-functional-a-fixes/raw.log`；`snapshot.json`存完整命令/exit0/13个本组产品与测试文件前后SHA一致。Ruff、git diff --check均通过。G1报告实际caller参数化节点为`test_v018_big_box::test_sites_links_are_kept_only_when_bulk_does_not_accept_them[False/True]`；不重复其正在进行的旧输入矩阵或把我三个消费者测试冒充他的完整caller复验。此次变动清单：产品仅gui/mw_bulk.py授权7参/源守卫；tests/test_contracts_v017_gui.py（两节点/Fake/完整退出fixture）、test_bulk_input_integration.py、test_v018_review_bulk_gui.py、test_v018_timing_g3_review.py精确迁移；test_v019_receipt_gui.py追加三分支。本文更新后本组再次冻结，无测试/构建/基准进程继续运行。

## root格式兼容组合的独立只读审查

范围：读取v019_settings_rules、v019_settings_format、v016/v018 pins与v017/v018 formats窄投影，及root的v014 fakeBridge/后台_refresh helper、library_relocate fakehook、v017 retry签名迁移。未修改root源码、未import产品/Qt、未跑pytest/全套；只用标准库AST、git show和纯规则helper小反证。root提供的9模块363P58.12秒为父代理运行证据，不冒称本代理重跑。

投影确认：legacy_document只在onboarding_state存在、类型精确str、值精确等于期望（空/pending/done）后移除这一键，其他未知键、runtime键、旧字段/嵌套值全部保留；legacy_fields只去末尾唯一该字段，再由不变SETTINGS_FIELDS_V016精确比较。registry投影deepcopy且不改其他registry值；v016 registry原突变路径确实同样先legacy_registry，再交原registry_problems，原规则有实际差异才判杀，不会仅因为存在onboarding额外字段而假阳性。v018旧RULES函数没有放宽，writer投影后仍交原设置平台扩展规则，旧reader对新增平台表的原errors断言还在。

独立与固定15e686d比AST，确认v014/v016/v018 MUTANTS、SETTINGS_FIELDS_V016、behaviour_diff三个旧REF以及contracts_v012.GOLDEN结构未变；v018_pin_rules.py与15e686d字节完全相同。证据文件：Temp/og/v019-settings-independent-review.json及v019-settings-independent-review-after.json。这里确认的是所列锚，不声称对所有历史JSON语料逐blob重验或独立重跑了所有源码mutant。

具体发现并已交root修：新complete write原先就通过declares_help_only的type递归严格比较；但双reader保存段原先两行仍普通==，会让旧字段False→0、嵌套1→True漂移被误认为相同。纯标准库合成反证实际exit1：原两reader断言样式均接受坏结果，严格声明拒绝。该证据已保留，未覆盖成绿。root把_same公开为same_value并用于双reader两行，补正式bool/int reader negative；本代理随后纯helper复验：新旧reader路径都拒绝该漂移，正确原对象两条路径仍接受，exit0，另存after文件。root另报该格式模块10P1.05秒。这里纠正的是新pin读段校验能力，不是宣称Settings.load/save产品当时实际发生类型损坏；本代理未额外制作/运行真实读取源码mutant。

其余组合未见具体弱化：v014 indexer fake仅补真实bridge.input_file_saved.emit并精确断言BT/YouTube两事件，原BT不入indexer断言不变；_refresh helper在受限后台线程真调生产刷新，异常回抛、5秒未返回即失败，没有返回假spec蒙混旧断言。library fake新增_input_settings_committed且核一次，原移动/拒绝/路径/行数断言保持。v017 retry shape只增精确kw-only intent_id=None，原位置hold/full_scan/options/priority与原原子性/选项复制测试保持；未改成宽kwargs。

未覆盖边界：未复跑父代理363项、真实旧读写子进程或全mutant工程；审查依据源码/差异及所列小规则反证，不能把纯predicate反证说成实际读盘产品反例。旧规则中原有普通等价比较的普遍能力不因本次投影自动变成全域类型证明；新严格承诺限固定15e complete对象与所测双reader样本，未穷举任意配置。原refs/GOLDEN/MUTANTS/RULES未更动的结论不替代整体功能/时序/性能发布门禁。

## ReceiptDetails键盘闭环的最后窄修

root追加brief已有键盘要求的实际反例：1000×480真实离屏dialog，选问题并读取原片段，逐控件核visibleRegion非空且boundingRect等于完整rect；从表格发真实Tab，焦点仍留在QTableWidget，正式1 failed / 0.77秒。不是仅查控件属性或模拟focusNextChild。

产品仅三行：table.setTabKeyNavigation(False)、原片段与修正QPlainTextEdit.setTabChangesFocus(True)，不改bulk主窗旧表、原文/复制/导出/hash或自动提交行为。修后正式单项1 passed / 0.68秒，Tab依次到查看/复制/导出/原片段/修正/提交/取消/关闭，ShiftTab按相反顺序完整返回表格；修正原文包含既有literal TAB，前后精确不变，没有提交回执、没有新batch/派发。1000×480下九个目标控件实际完整可见。只覆盖当前离屏会话主题，不冒称双主题视觉验收；G2已确认没有并发拍该dialog。

最后整test_v019_receipt_gui模块17 passed / 3.45秒，4条旧QDrag弃用提醒；Ruff与diffcheck通过。最终SHA：receipt_details.py b55acaef4692cae61c8f054d053db5972909bac6137495042da93bfc60e21e7a；test_v019_receipt_gui.py 6148b643e2e432597bd354d666bab10dca494e08546d41f7eb291f7081dd6054。本组产品/测试/tools重新冻结，未留测试进程，下一统一functional-B由root组织。

## serial A后v016完整场景助手的窄迁移（仅已写，尚未执行）

root确认serial A正常结束193P/11F/1skip、635秒，source差异空、依赖一致。此前只读master失败记录：M1在大粘贴后即时清框断言0.168秒失败；M2等IG启动60.24秒失败；M3只有manual/sub四行、没有bulk驻留，60.25秒失败；M4第二批接收后已paused，旧pause_btn启用断言0.315秒失败。源码链显示旧import_batch只调用默认start_when_ready=False的dlg.import_text，原自动resume通知路径已在.19改为接收通知，首summary标记仅首用帮助所用，不负责调度放行。本组未读取失败profile数据库或在冻结时导入/执行产品，不能把源码推导冒称额外运行的产品反例。

root解除范围只限tests/test_v016_e2e_bulk.py、tests/test_v016_e2e_upgrade.py及本文，并明确先写、不运行Qt/pytest。本组已按此完成：

- bulk.paste增加测试私有expected_bulk参数，仅M1明确3000、M5明确610。小manual/sub调用保持原setPlainText→_add_tasks同步路径。大输入捕获本次intent_id/实际AdmissionReceipt，等待同intent complete、worker结束，精确accepted、duplicates/rejected/invalid=0，核唯一新batch与receipt.batch_ids一致、实际accepted及批准完成/ready，之后才原清框断言。不能只等空输入或延迟几个事件来假绿；所有原cap/pacing/任务/通知精确断言保留。
- bulk.import_batch的四处调用明确期望80、6、10、3。助手先默认False真实接收，必须只有一个完整回执，start_requested精确False，receipt.batch_state与实际DB状态都paused、accepted=pending精确期望、claimed0、新batch无驻留；再select_batch，等实际后台查询结束及resume_btn启用，真实点击继续走生产批准/dispatcher，等实际ready后返回。不直接store.resume，不改产品默认值。导入→继续共享原60秒deadline（前置wait_idle10秒保留），未新增无限或加长等待。
- upgrade.Flow.bulk_import同链，canonical fixture数量为len(lines)，精确新ID/名称/回执与入库一致，再点继续。保原60秒接收与30秒post-import readiness预算，UI查询与批准共享后一30秒，保原ready/complete合法终态。
- upgrade仅三处设置投影：U1 after-start与after-edit用legacy_document(expected='')；U2完整before==v文档仍原样精确，只有当前v设置与旧s15比较前投影这一已声明键，V016_KEYS原集合、未知零新增、全部旧值原断言不变。没有扩V016_KEYS/未知许可，也没有改旧版child或整个settings pin。

仅静态AST与限定两文件git diff --check通过，未执行任何Qt/pytest/基准/构建、未改产品/HEAD。当前SHA：test_v016_e2e_bulk.py cd06aec75beeb0adccac196742aac060a2f81e1c46681c2e4427ebe0ba436f8a；test_v016_e2e_upgrade.py 97b3681f448bd8579cea436aedff6b51fc95224b7a2749435977838911bcfc61。当前为待运行补丁，不宣称场景已绿。

待root安排单独负载时段，先串行完整bulk模块，退出后再完整upgrade模块（其共享Flow五项必须整体运行，避免级联状态只挑U2）：

```powershell
& 'C:/Users/lvgua/AppData/Local/Temp/og/venv-test/Scripts/python.exe' -X utf8 -m pytest tests/test_v016_e2e_bulk.py -q -p no:cacheprovider -n 0 --max-worker-restart=0
& 'C:/Users/lvgua/AppData/Local/Temp/og/venv-test/Scripts/python.exe' -X utf8 -m pytest tests/test_v016_e2e_upgrade.py -q -p no:cacheprovider -n 0 --max-worker-restart=0
```

第一模块有失败应保存完整证据后停止串行链，不能边跑边改；实际日志/源快照由root统一外层保存。上述命令仅供安排，尚未执行。

## v016两个完整模块的获准独占串行验证结果

root授予独占Qt/pytest时段后，先完整bulk模块、成功后再完整upgrade模块，未挑节点/未改执行中文件。两条命令均启用--capture=sys、-n0、no:cacheprovider、--max-worker-restart=0、各自独立--og-evidence-dir及--og-case-timeout=180，未加sleep/放宽原场景预算。

- tests/test_v016_e2e_bulk.py：6 passed / 66.25秒，pytest退出0；外层66.656秒。M1–M6原驻留上限/平台暂停/删除撤销/重启保持/熔断/完整性断言全部执行通过。
- tests/test_v016_e2e_upgrade.py：5 passed / 37.19秒，pytest退出0；外层37.609秒。共享真实v015→current→v015→current Flow完整执行，U1/U2/U3原字段/旧值/backup/文件/hold断言与精确帮助键投影均通过。

完整证据根`C:/Users/lvgua/AppData/Local/Temp/og/v019-g3-v016-recheck-1/`，两模块各自目录保留raw.log、evidence（case原始记录/trace）、source-before.json、source-after.json、result.json。before/after由tools.validation_snapshot完整采集其覆盖的源文件与锁定依赖版本，不只本组两文件SHA。bulk阶段changed仅tests/test_v019_input_flow.py（G1获准新增且本轮未执行的测试），product_changed=[]，HEAD/依赖及本组scope一致；upgrade阶段changed=[]，同样product/HEAD/依赖/scope一致。不能把首轮允许的测试写入差异隐去为全局零delta。

两文件每轮前后SHA保持cd06aec75beeb0adccac196742aac060a2f81e1c46681c2e4427ebe0ba436f8a、97b3681f448bd8579cea436aedff6b51fc95224b7a2749435977838911bcfc61。两模块目标迁移因此有实际完整验证；此前serial A的193P/11F/1skip诊断历史保留，不能改写为整轮通过，也不据本次11项代替完整发布门禁。两进程及外层串行链均已正常退出，本组已向root明确释放独占时段，后续不再运行Qt/pytest，等待下一指令。
