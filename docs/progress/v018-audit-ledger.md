# v0.18 原 78 项审计逐项对账

本账对照 `reference/audit017_confirmed.json` 的 **78 个原始 id**，不把旧报告或整轮通过等同于全部旧问题关闭。较早冻结快照的标准完整轮次D/B、E/C均成功，每轮6334项＝6265 passed＋63 skipped＋6原strict KNOWN xfail；四阶段558源文件、17项依赖及HEAD一致，见`evidence/v018-two-rounds-summary.json`。随后输入复杂度窄修及独立声明反证改变源码／测试，详见`v018-input-cost-fix.md`；后续版本另行完整重验，不继承旧快照的同源结论。

**当前最终来源**：session71172的G/E与H/F两轮已实际完成并exit0，root执行最终stdlib原始证据校验器亦exit0；见`evidence/v018-two-current-rounds-summary.json`。每轮6368项＝6299 passed＋63 skipped＋6原known xfail，功能6230＋串行138互补、全部有teardown；四阶段及collector前后十份存档的559文件、17项锁定依赖、HEAD一致，compact映射`852e7f80ee1bf10faffa05854e753df5e70a1ab67c2abcdd339c91768e03bf4c`，HEAD仍`a1f89784f86aab6a3675fb69f6bad96ea1e85bfd`。下方558文件的旧轮次表保留历史来源，不能冒充当前两轮。本次仅对齐来源，**78项状态／两严重度字段、10项待验证和既有限制均不变**；当前两轮不代表GUI严格预算、HTTP／BT吞吐、浸泡、构建／安装或发布验收通过。

GUI严格预算02的四组合均真实budget_missed／exit1，原始首次／长尾保留；百万容量与迁移后的200驻留bench分别通过，不能写“全部性能通过”。下列结论仅覆盖离线源码、合成文件、真实Qt或loopback，不包含真实平台／账号实验。独立收尾建议与预算解释见`v018-final-audit-closeout-prep.md`、`v018-performance-budget-review.md`。

**最终交付补充**：源commit/tag为`15e686d`/`v0.18.0`，产品117文件与上述两轮/soak相同；其后仅PS5构建入口及2专门测试（完整模块13P）和9字节测试EOF清理，精确范围见`evidence/v018-final-source-provenance.json`。候选及干净归档正式两版均通过native/GUI与16P1网络skip的frozen，952源映射和full/lite ZIP逐成员核验完成，已交付新目录/新lnk且未启动真实profile，见`evidence/v018-release-manifest.json`。03已修复200链接预览，七列first/max和原HTTP/BT吞吐仍未达；百轮资源规则下通过的raw/折扣结果均保留。全部78项主表及两严重度字段保持原计数，新增发布证据不自动关闭10项待验证。

状态定义：**闭环**＝本轮有具体失败反证、对应修复及修后验证；**实现已验**＝有对应源码与专用通过证据，但本轮未保留原问题修前失败，不冒称独立复现关闭；**未复现**＝原场景当前回归不再出现，不能说本轮修复了它；**待验证**＝源码线索/既有实现不足以判断当前问题；**处理中**＝已实测失败、尚未完成修后证据。部分闭环保留明确限制。

评级口径：原JSON `severity` 为4 high／22 medium／52 low，复核后的 `verified_severity` 为1 high／18 medium／59 low；两者是不同字段，不把原字段概要说成算错。本账风险优先级沿用后者；本次每行增列两个原字段，逐值保持，不重评级。原14待证据项中的lifecycle-8／gates-2／gates-4现有两轮直接证据，gates-1仅发布受控策略已验、原重派／上游问题未修；另外10个精确证据缺口仍为low待验证。

证据索引：G1=`v018-g1.md`；G2=`v018-security-g2.md`；G4R=`v018-review-g1-g4.md`；安全R=`v018-review-g2-safety.md`；批量R=`v018-review-bulk.md`；集成=`v018-integration.md`；生命周期=`v018-lifecycle.md`；登录检查=`v018-login-check.md`；门禁=`v018-gates.md`；升级=`v018-upgrade.md`。各文档记录原始通过数与限制，下面不把重叠测试数累加。

## 当前状态计数与完整轮次收证

本次原78主表计数：**闭环34、实现已验30、未复现3、部分闭环1、待验证10**。保留闭环严格标准，未因全绿新增伪造的红→绿。30项实现已验中包含gates-1受控发布策略；其原崩溃重派／上游派发问题仍未修，不能把10项low待验证解读为所有其它限制已消除。data-5仍为部分闭环。

相对原账34／27／2／1／14，仅四项有自然状态迁移：lifecycle-8从仅源码变两完整轮执行已验；gates-2变原精确E2E两轮未复现；gates-4变两完整同源轮已验；gates-1变受控策略已验并明确重派未修。剩余十个精确证据缺口没有被关闭。

| 完整轮次 | functional | timing | 共同来源与退出 |
| --- | --- | --- | --- |
| D/B | 6128P／62skip／6xf，294.02s | 137P／1skip，425.44s | 每轮6334，功能6196＋串行138；交集0遗漏0，selected全有teardown，exit0／无timeout |
| E/C | 同项数，395.31s | 同项数，426.56s | 四阶段558文件、17项依赖、HEAD逐项相同；raw日志SHA与汇总匹配 |

本代理直接读取`evidence/v018-two-rounds-summary.json`、四阶段summary、原nodeid的worker记录，并重算四个pytest.log SHA，对比八份source-before／after的files／dependencies／HEAD，不仅引用changed=[]。原U1在B/C为13.871／13.918s；BT stop五例均在两轮真正执行，详见对应行。

### 性能与容量结果独立保留

- GUI严格矩阵02：四组合都budget_missed／exit1。200 fresh预览light1.5有19.2191／19.6205ms两次>15；首次controlled queued整行四组1.42–1.48ms>1，暖后也有两次>1。原型均摊统计与新cold/max不同的解释见`v018-performance-budget-review.md`，不能以mean／p50把strict失败叫通过。
- 百万容量CLI已exit0／216.469s，TXT与CSV各1,000,000接受、重复TXT1,000,000去重、100k粘贴导入均有真实报告，见`Temp/og/v018-perf-final/capacity`。它不等同整行绘制或带宽通过。
- 200驻留旧bench先因单平台配额仅4而失败；G3独立精确诊断后仅迁移CLI fixture的平台配额，真实暂停／不start，不改产品或正式pytest／门槛。新完整bench exit0／11.567s、resident_max200、暂停恢复／重启身份／interrupted均true，100k Qt输入0.153s，见`v018-dispatch-bench-migration.md`。旧失败保留。
- 此bench工具在两完整轮次之后单列迁移；两轮558文件相同的证明限于当时运行，不能说随后工具字节也完全没变。产品和正式pytest未因迁移改动。
- 本账没有据此宣布带宽／BT吞吐／浸泡／包安装都通过；原opt-in吞吐skip不是已执行的性能证据。当前尚未发布。

## Instagram：7 项

| id | 原问题摘要 | 当前状态 | 本轮直接证据／不足 | 下一步 | severity | verified_severity |
| --- | --- | --- | --- | --- | --- | --- |
| ig-1 | Cookie 失败后假匿名重试并丢保护分类 | 实现已验 | G2 真实 gallery-dl 假 API 401/429/checkpoint 仅一次 POST；安全R 又测无 Cookie fallback、部分成功、LOCAL 并发；113/120 项相关矩阵通过。未把夹具缺失造成的初始失败当产品反证。 | 维持当前内核锁定回归；真实平台验证仍需用户另行授权。 | high | high |
| ig-2 | 固定 3 秒覆盖原生 6–12 秒间隔 | 实现已验 | `test_v018_g2_instagram_safety` 检查真实内核配置为6–12、更高24–48；G2 文档记录明确行为改变。 | 保持注册表说明与实际登录下限一致。 | medium | medium |
| ig-3 | gallery-dl 429 等待行无法解析 | 实现已验 | G3 wait_lines 覆盖1h 0min、5h 12min、1.5 hours；旧 ig_429 pin 通过；新 API 拒绝直接停止。 | 全套保持旧 IG 协议不回退；不要将 Tumblr 24h 上限误套 IG。 | low | low |
| ig-4 | 目录不可用先排本机等待，验证保持遗漏 | 闭环 | 安全R 独立失败：runner wait 先抛磁盘错、worker 强改 LOCAL；另核对 scheduler root 等待分支。修后真实假 API＋root_ok=False 回归、72项组合通过。 | 保持保护事件与本机故障同时保留。 | low | low |
| ig-5 | 暂停/保持遮住实际冷却，重试错误放行 | 闭环 | G4R 明确 IG paused/held 两例，改用 export_waits 实际冷却；3项与data-6联合、后续104项组合通过。早先错误X替身不计证据。 | 全套确认重新排队仍不越过冷却。 | low | low |
| ig-6 | 外站 HTTP 跳到 IG CDN 绕过子链接护栏 | 闭环 | G4R 真实 loopback 三例先3 failed；G1逐跳请求前保护后13例通过，集成复验目标主机0请求。 | 持续覆盖 requests/urllib/外部下载器与作用域退出。 | low | low |
| ig-7 | 其他内置 CDN 和末尾点可绕过 | 实现已验 | G1 `sites_network` 主机解码/IDNA/末尾点规范化，13例含等价主机；禁用目标0请求。当前有对应保护，未单列此旧用例修前复放。 | 旧host pin保持严格，新增CDN需补归属夹具。 | low | low |

## 批量队列：8 项

| id | 原问题摘要 | 当前状态 | 本轮直接证据／不足 | 下一步 | severity | verified_severity |
| --- | --- | --- | --- | --- | --- | --- |
| bulk-1 | 两次重试覆盖state或误删另一个mark | 闭环 | 批量R 首12失败包含full→platform、platform→另一平台和unmarked误删；串行/marked修复后156项通过。 | 平台重试未完成部分跨进程仍需用户重新发起，明确原限制。 | medium | low |
| bulk-2 | 一条坏 CSV 使整批失败且无行号 | 闭环 | 两种坏引号独立失败后修复；严格解析、首物理行恢复、其余行重放及最多10条中文行号警告；50项最终矩阵通过。 | 0.19做坏行可定位查看与单独重新导入。 | medium | medium |
| bulk-3 | 杂字节把整份 UTF-8 误认GB18030 | 闭环 | UTF8+FF、CP932、主代理ASCII前81吞h反例均先失败；有界检测和replacement后保持全部URL，旧BOM/UTF16/GB18030通过。 | 导入确认展示检测编码与警告样本。 | medium | medium |
| bulk-4 | 大输入的其他网站被静默丢掉 | 实现已验 | SITES_IMPORT=True、G1两种开关大输入保留分支、G3延后识别导入回归及真实集成E3；当前有实际接收能力。 | 继续保持关闭能力时原输入不丢。 | medium | medium |
| bulk-5 | complete遗留retry绕过启动暂停 | 闭环 | 批量R complete+retry先失败；启动也暂停该批、计后续待重试行、恢复完刷新真实等待；独立与旧矩阵通过。 | 旧GUI往返仅暂停数据，不承诺旧版自动继续安全。 | low | low |
| bulk-6 | 未知平台首轮绕过resident cap | 闭环（当前版） | 独立future-platform在普通/公平claim均先被领取，修后保持pending；已知平台无quota仍按旧行为。 | 不可修改已发布旧版行为；回退说明明确旧版会把新平台行标失败，升级后手动重试。 | low | low |
| bulk-7 | 单记录>1000链接或超长物理行使全批失败 | 闭环 | 1500URL JSON先失败；新增超长行+一条好URL也先失败。现一条记录事务游标一致；超长行有界drain、计1invalid，其他行继续；主窗致命失败还原原文。 | 对被跳过长行给可执行的拆分/重导入口。 | low | low |
| bulk-8 | 恢复操作、启动通知、取消中pending计数不实 | 闭环 | 初始取消中summary仍6与恢复计数反证失败；现只统计有效批次pending，恢复进度标“剩余”，startup_held后续刷新；156项通过。 timing-G3另有完整快照幂等12例及bulk6P/upgrade5P，D/B和E/C均通过；空→新/单批resume/真实count1重读有明确反证。 | 维持原计数真实含义；resume后旧异步快照迟到仅为未复现补充边界（关联R2），0.20/0.25可定向覆盖，不升级新漏洞。 | low | low |

## 主窗口与通知：12 项

| id | 原问题摘要 | 当前状态 | 本轮直接证据／不足 | 下一步 | severity | verified_severity |
| --- | --- | --- | --- | --- | --- | --- |
| main-1 | 归档失败仍删唯一任务记录 | 闭环 | G4R 两个失败反证；JSONL短写9字节/序列化失败回滚，清除和自动归档失败保留tasks快照；相关组合通过。 | 总体验证删除/归档同tick与写盘重试。 | medium | medium |
| main-2 | 已继续队列仍重现旧暂停提示 | 未复现 | `test_v018_g4_review::test_resumed_queue_cannot_resurrect_old_restore_pause_notice`当前通过；G4R未冒认本轮产品修复。 | 留原场景回归，观察任务恢复门禁。 | low | low |
| main-3 | 清除/移除后运行总结变0 | 闭环 | 纯核心先失败、真实主窗同tick完成删除反证；tracker.remember保存离表最终结果，12项总结组合通过。 | 完整退出/清除完成/取消竞态验收。 | low | low |
| main-4 | overflow的+N数量被查询副作用污染 | 实现已验 | G4 `_plan`纯计算，新overview测试查询无副作用且选中项可达；未保留原+12/仅4隐藏的修前实窗复放。 | 如需关闭原视觉项，补真实宽度下隐藏集合与+N逐项一致。 | low | low |
| main-5 | 长状态原因撑大窗口 | 未复现（相邻缺陷已修） | G4R当前800px未复现原撑宽，实测硬截断无省略后修；真实QLabel全文tooltip/accessibility与截图通过。 | 1.5x原853→931宽度条件仍需精确复放，不用相邻修复冒充。 | low | low |
| main-6 | 不明permanent都被说成已删除 | 闭环 | G4R/summary_review纯核心先失败；改manual/需手动处理，保留重试跳过规则；12项组合通过。 | 错误原因扩充时继续独立分类。 | low | low |
| main-7 | 成功总结气泡打开空“需要处理”并保存过滤 | 闭环 | G4R实际needs=0仍attention先失败；父代理route=None后核心/主窗回归通过。 | 观察有需要处理项时仍正确跳转。 | low | low |
| main-8 | 工具栏扩展符仍是Qt » | 待验证 | G4菜单图标/右键/徽标通过是筛选菜单，不等于toolbar扩展icon像素；本账未见指定700px、两主题pixmap相等专用证据。 | G2/主代理补真实扩展按钮主题切换检查。 | low | low |
| main-9 | 非计数通知重启后显示×N | 实现已验 | G4导入旁支修复，当前flush把counted=False按count1落盘，保持冻结通知格式；原通知回归通过。 timing-G3新增真实NoticeBar.flush重读count1且无新增counted键；两个完整轮次亦通过。 | 维持实现已验，不补造原修前失败；run:summary和合法状态更新均不得在重启后刷误导×N。 | low | low |
| main-10 | 退出BT保存提示次启动变未读 | 实现已验（独立运行） | 集成生命周期真实MainWindow._save_long_tasks只状态栏显示，flush后新NoticeBar unread0、无退出提示；5项20.08s；最终最新输入源码hash前后不变的E2E+生命周期13 passed33.08s。 | 保留退出专项，不把假BT验证说成真实用户种子实验。 | low | low |
| main-11 | 无未读通知仍非灰色 | 闭环 | G4R浅色实际palette先复现；unread属性QSS/repolish，浅深实际ButtonText muted通过。 | 新主题保持空态与有未读主文字区分。 | low | low |
| main-12 | 状态栏贴边、总结行动尾部被截 | 待验证 | 设置/订阅截图与状态原因省略不覆盖原1000–1280宽主窗总结尾部、1/1.5x首文本像素距边8px。 | 0.19完整总结流程前先补两主题主窗指定尺寸截图。 | low | low |

## 输入：11 项（沿用原 id 顺序）

| id | 原问题摘要 | 当前状态 | 本轮直接证据／不足 | 下一步 | severity | verified_severity |
| --- | --- | --- | --- | --- | --- | --- |
| input-1 | 子页去重吞真正主页或其他频道页 | 闭环 | 正式paste_identity_review先4个编辑器失败、再2个MainWindow失败、再2个DONE子页误重试失败；paste_key、拒绝页提前判断及完成缓存修复后，新旧5文件66 passed11.22s。 | Route.key/_url_key未变；相同URL重贴仍复用原行，不同子页忙时保留原文。精确差异已发G1窄pin。 | medium | medium |
| input-2 | 多注释/CSV/大drop按原文行数而非链接 | 待验证（有旧模式线索） | `_link_file`仍用无keep的paste_at_end，>=200物理行可能走as-is；本轮常规文件测试通过不足以覆盖150链接+100注释。 | 专门复放注释多于链接、第二次drop与300行5链接。 | medium | low |
| input-7 | 订阅UTF16读0、GBK姓名被replacement破坏 | 闭环 | G4R UTF16/GB18030两例实际失败后，严格BOM/编码解析、不可解码明确拒绝；名字和长度检查回归通过。 | 保持订阅名称严格解码与bulk坏字节容错分开。 | medium | low |
| input-3 | drop重复提示错误、text+urls算假重复 | 待验证（部分实现） | 当前drop合并已过滤text内相同urls；末尾0 added仍可能覆盖dup提示。尚未完整复放三种真实QMimeData。 | G2/父代理按新/重复窗口drop逐条检查history，不能只看输入内容。 | low | low |
| input-4 | 预览/开始以不同字符数判bulk | 待验证 | `goes_to_bulk`仍len(Python文本)，预览有document/首块分支；新big_box测大输入路径，但未见65536边界+emoji UTF16完整三例。 | 补边界两侧与emoji，统一测量口径。 | low | low |
| input-5 | CJK/标点粘连错误进入用户名 | 实现已验 | G1 36链接×分隔符25200段、link_ends和旧语料，窄边界声明通过；原所有具体尾巴不一概视为同一规则。 | 保留板名日文与内嵌URL不被误剪的反例。 | low | low |
| input-6 | 订阅重复粘贴没有反馈 | 闭环（同dialogs-8根因） | G2正式test_dialogs8_duplicate_paste_has_visible_feedback先失败：相同URL二次paste dup=1但无状态；连接pasted后断言中文“重复”且只保留1行。7新例与旧矩阵101 passed108.03s。 | 此为dialogs-8共享反证，不重复计独立修复数；键盘/菜单均走同粘贴通道。 | low | low |
| input-9 | 200网站链接走bulk丢弃 | 实现已验 | 与bulk-4/platforms-4同根，SITES_IMPORT和G1开/关大框测试已接通，未知URL在bulk持久待判定。 | 原3个id共享根因，勿虚增为三次独立复现。 | low | low |
| input-10 | bulk分支不保存本次输入选项 | 待验证（旧模式线索） | `_add_tasks`bulk分支return仍在普通路径设置字段/save之前；本账尚未运行“200链接+关视频+max7→新Settings”反证。 | 补完整设置重读；区分给batch的本次快照与跨重启默认保存。 | low | low |
| input-11 | 一次拖多个torrent需多次undo | 待验证（旧模式线索） | `_import_torrents`仍逐项_append_input；G1多.url一次undo证据不是多torrent证据。 | 用两份合成torrent及torrent+URL实测一次Ctrl+Z。 | low | low |
| input-8 | 清空后再复制同链接，clipboard watch忽略 | 待验证（旧模式线索） | `_on_clipboard`仍同_last_clip直接return；未见清空时重置。旧“监听去重”测试不能证明清空后应重收。 | 合成剪贴板事件复放clear与开始下载两分支。 | low | low |

## 文件与持久状态：8 项

| id | 原问题摘要 | 当前状态 | 本轮直接证据／不足 | 下一步 | severity | verified_severity |
| --- | --- | --- | --- | --- | --- | --- |
| data-1 | 首次占用guard丢备份保持、IG可启动 | 闭环 | 主代理guard_locked＋安全R首5失败含stat拒绝被误当missing；临时IG与真实bak保持只内存保护、不可读但可replace也不覆盖，48/72项通过。 | 保持临时保护不落盘、解锁后台接手边界。 | high | medium |
| data-2 | 占用订阅被当损坏并覆盖 | 闭环 | durable订阅占用/损坏/另存失败真实文件矩阵、CreateFileW集成E5；新增backend read_only内存不变pin揭露并已修。 | readonly控件、晚到任务结果与所有后端入口一起保留。 | high | medium |
| data-3 | waits不区分占用损坏、冷却丢失/文件覆盖 | 实现已验 | G3 durable读、IG保守30min、3次后台重读和父代理_save_waits暂缓；真实E6独占锁零写、按钮解除，E3重启域名冷却。 | 检查后台重试穷尽后退出仍不覆盖原件。 | medium | low |
| data-4 | 默认恢复仅本次暂停，下次自动跑默认目录 | 闭环 | settings_reset＋安全R首次保存前退出/写失败/原件无法另存反证；marker和.bad孤儿识别跨子进程保持，显式保存成功才确认。 | 升级说明保留settings_reset_pending，不把自动保存当确认。 | medium | medium |
| data-5 | 损坏确认解除真实保持、独有键丢失 | 部分闭环 | 本轮4失败→锁内release_damage全快照条件、独有可识别键RECOVERED_REASON、只给added按钮、无二次release；72/14项通过。 | 完全抹除且备份无痕的原平台键无法推断，文档已撤销绝对“never fewer”；不声称恢复不可恢复内容。 | medium | low |
| data-6 | tasks备份恢复下次启动未经确认继续 | 闭环 | G4R两个重启/标记写失败/删除失败先反证再修，sidecar不改tasks列表；3项联合与104项组合通过。 | 配置搬迁/回退必须保留sidecar；旧版不承诺遵守它。 | low | low |
| data-7 | 回退后旧bulk retry不经用户又重排 | 闭环 | 批量R raw旧SQL改动先失败；batch_updated同事务维护，仅有效版本恢复；无stamp旧retry保留失败行而不自动重放。 | 三个真实旧GUI暂停往返已通过；持续严格检查新增列。 | low | low |
| data-8 | 通知flush失败提前清dirty，退出不再保存 | 闭环 | G2正式反证flush失败后dirty丢失；成功后才清dirty并timer重试。新增真实Windows独占锁释放后自动写盘、无手动二次flush，7新例与旧通知/订阅/登录矩阵101 passed108.03s。 | timer遵守写入间隔；退出仍报告真实失败，不能保证进程终止后恢复尚未落盘内容。 | low | low |

## 其他网站：8 项

| id | 原问题摘要 | 当前状态 | 本轮直接证据／不足 | 下一步 | severity | verified_severity |
| --- | --- | --- | --- | --- | --- | --- |
| platforms-1 | 两个不同URL同文件名被当已存在 | 实现已验 | G1 SitesEngine直链身份与新flags/旧Sites组合通过；本账需用专用同名不同URL回归定位，不把所有flags统称此项反证。 | 汇入明确同名不同URL文件字节测试后再按本轮复现关闭。 | medium | medium |
| platforms-2 | Sites网络门空目标耗尽重试 | 实现已验 | G3 `_net_target`实际hostname，网站冷却/网络回归；当前Sites不再空探测目标。原完整离线假网断→恢复两轮轨迹未单列。 | 给实际失败后QUEUE/local_wait/net的恢复测试明确归档。 | medium | medium |
| platforms-3 | Sites gdl忽略日期范围 | 实现已验 | G1传date_field/guard，sites_engine_flags与真实假提取器测试通过；未看到修前原日期范围失败重放。 | 在相同列表上固定范围外文件0请求的证据。 | medium | medium |
| platforms-4 | 大批其他网站丢弃 | 实现已验 | 同bulk-4/input-9，当前导入待判定与SITES_IMPORT已开且有专门回归。 | 与共享根因一起维护，当前非开放产品缺口。 | medium | medium |
| platforms-5 | gdl错误status位误分删除/挑战 | 实现已验 | G1真实异常report驱动NotFound永久/Challenge限流/Auth永久，59项Sites/children/e2e；去掉status8推断。 | 精确异常类别与未知fallback一起锁定。 | medium | medium |
| platforms-6 | 字符串author落“其他” | 实现已验 | G1 Sites作者模板/资料库显示实现，相关Sites与库回归通过；本账未见单独Reddit字符串author修前失败。 | 汇入专用字符串/对象作者两形状文件夹断言。 | low | low |
| platforms-7 | bilibili.tv被建议错误地用bilibili.com | 待验证 | 描述符归属/host pin经过G1，但当前直接提示的中文文本未单列原服务区别反证。 | 查看实际拒绝原因，保持不同服务身份，不盲目推荐换站。 | low | low |
| platforms-8 | matcher退化预览永远“判断中” | 实现已验 | G1退化/强制指纹/unsupported判定及新unknown_pages，后台预览不载内核；具体内核类名移动后的最终文案需单列。 | 注入matcher API缺失，检查预览终态与worker一致，不长期spinner。 | low | low |

## 对话框：11 项

| id | 原问题摘要 | 当前状态 | 本轮直接证据／不足 | 下一步 | severity | verified_severity |
| --- | --- | --- | --- | --- | --- | --- |
| dialogs-1 | 退出登录解除保持但仍携file/browser | 闭环 | G4R有效来源六组合、export删失败/选择保存失败，保留file/browser且只有确实无来源才解除；相关真实登录窗口回归通过。 | 新登录来源模式仍遵守有效来源而非按钮标签。 | high | medium |
| dialogs-2 | 更新窗口恢复内置版本一直灰 | 实现已验 | G4导入审计修复_on_finished先清worker后_busy/_show_active；25项旁支回归及更新窗口截图。 | 补无消息框/有消息框两种apply结束精确启用断言。 | medium | medium |
| dialogs-3 | IG检查登录带Cookie试列、忽略保持/冷却 | 闭环 | 父代理4 failed→纯本地IG检查、保护快照、冷却不创建worker；新旧登录窗口18 passed46.08s。 | 显式其他平台检查仍保留，未知保护状态不作为许可。 | medium | low |
| dialogs-4 | 设置小屏保存按钮屏外 | 闭环 | G4R 600px frame688先复现，再480/600真实frame和保存中心可达；滚动页面、固定底部、小屏最终截图与104项通过。 | 新设置页继续检查480px，不以默认大屏截图代替。 | low | low |
| dialogs-5 | 订阅保存失败仍说成功并清输入 | 闭环（已验分支） | G4R _write PermissionError先失败，修后明确未落盘、保留输入、权限恢复再保存；67/53项相关组合通过。 | 已验添加/输入保留与durable写入；失败undo等其它编辑反馈仅为原ID相邻补充边界R1，未经真实GUI复现不升级漏洞，也不宣称所有修改分支全覆盖。0.19/0.22承接。 | medium | low |
| dialogs-6 | 设置保存失败不撤首次登录暂停 | 闭环 | G4R收集before_first_login返回undo，失败逆序回滚；新反证与旧first_login/设置83项通过。 | 后续设置联动都需成功后提交或失败undo。 | low | low |
| dialogs-7 | 更新后关闭一直灰 | 实现已验 | 与dialogs-2同根_on_finished修复，旁支25项通过；没有单列本轮修前失败。 | 同dialogs-2两种更新完成分支逐条验收。 | low | low |
| dialogs-8 | 订阅输入错误导入提示/重复无反馈/重复drop | 闭环 | G2三正式反证包含于先5 failed4.12s→5 passed7.21s：超限指向现有“导入 / 导出”、重复paste显示中文、第二次导入拒绝行文本不增长；最终101 passed108.03s。 | 与input-6同根，不重复计独立修复；保留原始拒绝行供用户处理。 | low | low |
| dialogs-9 | Sites先弹改名再拒绝 | 实现已验 | G3允许sites/domain/author同父改名并保护上层，sites_rename与G1库路径/收藏标签回归；当前已实际支持此操作。 | 冲突/失败回滚与真实文件字节保持。 | low | low |
| dialogs-10 | BT筛选非空按Esc直接关闭 | 实现已验 | G4旁支_ReturnToTree修复、25项回归；设置/订阅截图不能代替BT键盘证据。 | 精确首次Esc清空不关、第二次Esc关闭的正式断言保留。 | low | low |
| dialogs-11 | 精简登录页开设置绕过主窗保存联动 | 闭环 | G2真实MainWindow queued spec反证先失败，Manual改走主窗hook后设置720同步queued spec；另断言取消不关Manual、不改spec。7新例及旧矩阵101 passed108.03s。 | 保持accepted才刷新，避免只验证Settings字段已变化。 | low | low |

## 生命周期：7 项（原清单没有 lifecycle-7）

| id | 原问题摘要 | 当前状态 | 本轮直接证据／不足 | 下一步 | severity | verified_severity |
| --- | --- | --- | --- | --- | --- | --- |
| lifecycle-1 | 并发启动两个实例写同profile | 实现已验 | 主代理两轮4真实进程仅1 owner，独立子进程只持lease无pipe仍不能抢，owner终止后可获；40/5项通过。生命周期文档明确未全量回放旧版失败。 | 包含busy/linger及跨Windows会话边界；不冒称已测真实用户实例。 | medium | medium |
| lifecycle-2 | 从未显示的tray窗收不到系统结束保存 | 实现已验（真实消息链） | 集成独立Windows子进程隐藏run_gui/native HWND收WM_QUERYENDSESSION，生产_session_end保存任务和冷却、exit0。 | 真实系统注销未执行；证据只向测试自己HWND发消息。 | low | low |
| lifecycle-3 | 重复未捕获异常刷爆日志 | 实现已验 | 同签名101次仅1traceback+重复100摘要；独立24真实线程、61s摘要和不同异常继续上报，5项20.08s。 | 保持字典512上限与线程锁，关注新签名风暴容量。 | low | low |
| lifecycle-4 | crash.log不诊断、不轮转 | 实现已验 | diagnostics包含crash.log*且scrub；独占.1真实轮转失败不丢原件，解锁重装hooks后恢复；新日志<1KiB。 | 崩溃日志容量与隐私仍走既有上限，真实native崩溃不在用户机器诱发。 | low | low |
| lifecycle-5 | busy实例建议不可行，quit误称不存在 | 实现已验 | send_status分delivered/busy/none，--quit码0/2/1；接管失败提示任务管理器与进度影响，已有单实例组合通过。 | 维持完整发送才成功，busy真实进程专项由主代理门禁。 | low | low |
| lifecycle-6 | 开机自启忽略Windows Startup-apps关闭 | 待验证（明确源码差距） | 当前仅HKCU CurrentVersion/Run读写；无StartupApproved读取。原审计未操作真实注册表，本账也未读/写用户注册表，不能说已在真实Windows复现。 | FakeWinreg分离Run/StartupApproved：03/07禁用、02/缺失允许、错误unknown；UI仅说明并链接系统设置，永不改StartupApproved。 | low | low |
| lifecycle-8 | BT超时E2E未入xdist timing组 | 实现已验（两完整轮执行） | 原BT/_stop已归独立串行timing；6334=6196+138交集0遗漏0。timing-B/C原stop5节点均passed，含暂停恢复、正常退出续传、杀worker重试三个t3；四阶段source/依赖/HEAD同源。 | 当前发布按串行timing执行，不宣称并行时间测试／replacement支持；0.29继续保留真实BT时序门禁。 | low | low |

## 门禁：6 项

| id | 原问题摘要 | 当前状态 | 本轮直接证据／不足 | 下一步 | severity | verified_severity |
| --- | --- | --- | --- | --- | --- | --- |
| gates-1 | xdist spin/替代worker不再分派 | 实现已验（受控策略；重派未修） | 新增真实两worker合成崩溃回归：max-worker-restart=0时明确exit1、无replacement、未执行项不算passed；有逐phase180s dump/退出与外层1800s。D/B及E/C均自然exit0、无timeout/空trace。 | 仅证明当前fail-fast发布策略有界且可审计；原replacement不分派链／上游根因未修、未承诺支持。若0.29/0.30新增重派支持，须真实自定义scheduler微型崩溃后余项执行反证。 | medium | medium |
| gates-2 | run summary竞争盖掉更新提示导致旧E2E失败 | 未复现（两完整轮原E2E） | 原test_v014_e2e_upgrade::test_u1_upgrade_from_real_v013_data在timing-B/C实际passed13.871/13.918s；G1完整4P旁证。没有把新hint或订阅summary修复冒充原场景修前反证。 | 保留原精确E2E和更新badge/history业务结果；0.20再审同tick总结与更新通知优先级，不要求current永远不被其它消息替换。 | low | low |
| gates-3 | breaker计数包含仍运行的第6行 | 闭环 | 批量R移除异步精确数字，固定“这批…后续链接已暂停”；G3 GUI与父代理旧upgrade:887精确迁移，不把最终状态反推触发时数量。 | 保留真实holds/任务状态断言，不仅断言通知句子。 | low | low |
| gates-4 | 负载时间测试单过但整套无法连绿 | 实现已验（两完整同源轮） | D/B=6128P62skip6xf294.02s＋137P1skip425.44s；E/C=同项数395.31s＋426.56s。每轮6334收集无重叠遗漏，所有selected有teardown，全部exit0，四阶段558文件/17依赖/HEAD相同；raw log SHA已独立复核。 | 正式功能＋串行timing两轮要求已满足；63skip/6xf按原清单保留。GUI严格预算02仍四组失败，吞吐/浸泡/包安装另验，不扩大为全部发布门禁通过。 | low | low |
| gates-5 | 截图成功打印后ExitProcess native崩溃 | 闭环 | G4R先捕获fatal栈在os._exit，再统一end_process/TerminateProcess；100%/150%两主题各60PNG/0finding/exit0，failure码7也保留。 后续新全景100%136PNG/150%138PNG均0finding/exit0，源码变更后的hint补图另列来源。 | 发布验收同时看退出码和fatal日志，不只SCREENSHOTS OK。 | low | low |
| gates-6 | archive拆出live IG/X任务 | 闭环 | G1独立bare archive两例先失败；仅精确外层scheme/整体包装修复，44项后75项旧文本与库组合通过，窄pin不能丢其他链接。 | Route.key冻结；多片段archive哨兵继续抓误拆。 | low | low |

## v0.19 完整用户流程建议（规划，未实现）

1. **多来源输入到真实接收结果**：粘贴/拖放TXT、CSV、torrent及分享文案 → 显示实际链接数、子页身份、重复/坏行/编码样本 → 查看本次选项与目录 → 显式开始，正常单链接不增加必过确认。取消/失败原文可取回；重启仍能从源清单定位第N行；一次拖放对应一次撤销。验收包含当前input-1/2/3/4/10/11，不能只改一处文案。
2. **订阅导入到首次更新**：在添加框重复粘贴/导入列表 → 明确重复、不可订阅、只读和未落盘状态 → 预览新增/已有/修改 → 保存成功才清原输入 → 显式首次更新。失败可以导出未保存修改、释放占用后重试；保持姓名编码和用户选择。验收覆盖dialogs-5/8、input-6/7与后台晚到结果。
3. **等待/失败到精确恢复**：从任务或运行总结进入“为什么没继续” → 按账号验证、平台冷却、磁盘/网络、用户暂停分组 → 显示可执行动作和实际影响范围 → 显式恢复 → 验证保持、冷却与本机故障不会互相覆盖。通知history可重读，写失败不丢；成功summary不跳空视图，窄屏行动尾部可达。
4. **开机启动与异常退出自助检查**：开启开机自启 → 区分应用已注册Run与Windows系统Startup-apps允许 → 关闭系统开关时给准确路径、仅读不擅改 → 下次托盘启动/系统结束可保存 → 再启需要确认的数据不自动跑。用FakeWinreg与测试自己HWND验证；不读取/改动用户当前启动项做实验。
5. **发布/回退与故障证据完整流程**：发布前冻结源码与数据格式清单 → 行为pins、完整并行＋timing串行、截图、旧GUI暂停往返 → 有界挂起dump与worker重派 → 用户导出脱敏诊断/恢复预览 → 明确旧版不认识新平台与sidecar的限制。通过标准是完整流程和两轮可追溯结果，不以版本号增长替代完成。

## 剩余10项的0.19–0.30承接（仅规划）

原`v018-pending-repro-plans.md`仍保存十项所需的精确样例。此处安排完整流程和验收，不把它们说成已实现；若实测确定是现有缺陷，先协调当期维护修复，不为凑后续版本而保留。

- **input-2，0.19文件→回执→定位重导**：120URL表头／姓名CSV、150URL＋100注释TXT各首次／二次导入，300行仅5URL窗口drop；按链接计数、去向准确、取消不丢原文，Sites保留。
- **input-3，0.19浏览器拖入→新增／重复反馈**：真实QMimeData的text+urls、urls-only和已在框URL；新链接只报新增1，不产生假重复，重复不被末尾无支持文案覆盖，核对history/current。
- **input-4，0.19预览→开始一致分流**：65536／65537 ASCII及Python长度未超、UTF16超的emoji，预览和开始同口径；样例只有一URL，避免200链接阈值掩盖字符边界。
- **input-8，0.19用户已开启监控→接收→清空→同链接再复制**：fake clipboard验证clear／开始清空后可重收、未清空仍去重；关闭监控／自身复制不收，不读真实剪贴板。
- **input-10，0.19本次选项→成功接收→下次偏好**：200合成URL，关视频／切文案／max7，重新Settings.load核对盘面；取消／忙拒绝的保存规则先写明。0.22再保持订阅偏好与本次选项区分。
- **input-11，0.19多文件drop→部分取消→一次撤销**：两不同有效torrent、torrent＋URL同一drop，一次Ctrl+Z恢复原输入；不删除已有任务／落盘数据，坏项不吞好项。
- **platforms-7，0.19支持原因→正确修复；0.24能力声明复核**：bilibili.tv／biliintl.com不误荐直接改bilibili.com，与真实可映射镜像对照；不改变账号归属或Route.key。
- **main-12，0.19等待／回执→动作、0.20总结→继续平台、0.26像素复核**：1000／1280逻辑宽、DPR1／1.5、浅深首文本像素≥8px，长原因可访问且主要修复动作可执行。原样图可读不代替8px测量。
- **main-8，0.26窄窗工具栏→溢出→执行同一动作**：700×600扩展按钮真实可见，浅深切换icon pixmap与当前more一致，键盘能打开执行；现半屏截图只证明入口可见。
- **lifecycle-6，0.27开机未启动自助→0.29重启链**：FakeWinreg区分Run与StartupApproved，03／07禁用、02／missing允许、异常unknown，UI说明系统路径且不写StartupApproved；不拿用户注册表做实验。

其余已验行为仍随路线维护：0.21保存位置／0.23资料库保持真实文件与元数据；0.25再审未完成重试意图持久化和R2快照时序；0.28搬迁恢复保留确认sidecar与不可恢复信息说明；0.29若要支持replacement，必须新增真实自定义调度器崩溃后续执行证明；0.30分别收完整门禁、性能／容量／带宽／浸泡、双包／安装／回退交付。没有给任何后续版本提前记完成。

### 补充边界和原ID的关系

- **R1失败undo可见反馈**与dialogs-5相邻。正式核心反证证明bak字节安全、主写失败有save_failed；未证明GUI撤销／移除等每种修改都显示未保存。原ID按已验添加／原文保留与durable分支闭环，补充反馈待0.19／0.22真实窗口反证；不凭未执行推断升级漏洞。
- **R2旧startup快照在resume后迟到**与bulk-8同链，但未复现。完整签名、partial resume、empty→新已有正式／E2E通过，不因缺一个人为乱序例就改成已确认绕过保护；0.20／0.25可补准确时序覆盖。
- 新平台hint抢恢复动作、NoticeBar销毁后迟到布局回调、viewer测试捕获HANDLE污染临时库分别有独立红→绿／原始证据，见各专项；不是原78新增ID。timing的专用移除前bak轮转／同保持双发也保留具体失败轨迹，不按相似主题重复宣传修复数。

10项待验证之外仍保留data-5不可推断彻底抹除键、bulk-1后续平台重试意图跨重启需重发、旧版不识别新平台／确认sidecar、data-8未落盘时强杀无法保证恢复、真实平台／OS注销／实机读屏未授权等边界。实现已验不等于覆盖这些未承诺场景。

## 更新规则

本账已收录专项与两个完整同源轮次；本次独立只读更新仅自然归入lifecycle-8／gates-1／gates-2／gates-4及相关证据，不用全绿吞掉10个精确证据缺口或固有限制。新增失败先报告父代理；本账不自行重跑大型模型或全套。用脚本核对78个id无重复、无遗漏，状态计数只用于工作分配，不把多个同根id重复宣传为独立修复数量。

## 历史阶段记录（保留，不代表当前门禁仍失败）

整体首轮功能快照由主代理执行（session30699，10 workers，源清单 `evidence/v018-functional-before.json`），已结束并暴露32个失败。此前冻结期间本组只读产品/测试，新增 `v018-pending-repro-plans.md` 与 `v019-user-flow-spec.md`；这些是反证方案与规划，不是已运行结果或已交付功能。G2当时E2E+生命周期13 passed33.08s，已确认input-1产品hash未变。

首轮功能后本组经再次授权修复自动订阅总结被迟到登录提示覆盖的真实接缝，并精确迁移6个旧语义/夹具断言；1200children在真实无Qt正常GC子进程中保留原300句柄阈值，新增真实pool关闭及socket有界验证；定向117 passed27.57s。此通知竞争与gates-2同类但并非原v014 upgrade u1，不据此关闭原gates-2。后续全套结果仍由主代理统一收证。

真正0.18身份下第3轮功能为13F6070P62skip6xfail420.62s，12项同根新平台hint覆盖动作/提示、另1viewer问题。新提示正式6例先红，最小修后新9例＋G4 controls＋12原节点共28 passed9.59s；特别保留曾误开设置模态并超时/AV的backup_tasks[visible]原动作。详见 `v018-new-platform-hint.md`，不把本次定向写成全套通过。
