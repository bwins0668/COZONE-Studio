# v0.19 流程一：G1 实施记录

基线：已交付 v0.18.0 / 15e686db364319b1b6383dc3fe6941a7288007e0；旧 v14/v16/v17 引用和 MUTANTS 不移动。只用临时 profile、合成账号与 loopback，不安装依赖、不接真实平台。

## 1. 共享合同

已建立纯 `core/input_analysis.py` 的 frozen DTO：SourceRef、InputCandidate、InputRow、InputAnalysis、AdmissionItem、AdmissionReceipt。行号/记录号 1-based，文本区间 Python 字符 0-based 半开；无法精确定位时用整行范围，不伪造 URL 字符偏移。SourceRef 支持 JSON 往返，所有 DTO 支持 to_dict；普通 counts 从 rows/items 派生，文件汇总用明确 totals，百万行不在 GUI 展开为完整 rows。

合同已发 root 与 G3：controller 信号 analysis_changed(object)、receipt_ready(object)、pending_changed(bool,str)；UI 获取 `_input_controller_obj()` 并消费同一份 analysis/receipt。G3 显式文本开始接口 `_bulk_add_text(...,start_when_ready=True,intent_id=...)`，文件预览默认 False。G2 提供纯路径说明与内存等待投影，输入不得同步探测根目录或清平台保护。

该步骤仅合同落地，不宣称流程实现或测试通过。接下来先补 brief 点名的旧 input 低项实证，再分开记录旧修复与新的本地分析/显式异步开始行为；main-12 主窗像素证据由 root 负责。


## 2. 先补旧问题的独立红绿（不算 .19 新功能）

`tests/test_v019_input_old_review.py`共11项，先7F4P/3.43s；最小修复后11P/3.48s。原始日志保留在 `C:/Users/lvgua/AppData/Local/Temp/og/v019-input-old-review-{red,green}.log`，不回写成v0.18当时已经修复。

| 原ID | 精确红证据 | 窄修 |
|---|---|---|
| input-3 | 三种真实QMimeData中新text+urls和urls-only通过，重复drop的末尾“没有支持链接”覆盖实际重复提示失败 | 外层drop消费实际PasteResult，零新增且dup>0保留重复反馈 |
| input-4 | 65536/65537 ASCII通过；250空行+33000emoji的Python长度未超但UTF16超过，预览bulk/开始normal失败 | preview_source只在可能小的≤2×SMALL_CHARS+1 UTF16区间读完整文本，按相同Python字符/链接阈值分流；更大输入仍只读样本 |
| input-8 | fake剪贴板clear/start消耗后再复制同URL两项失败 | 空文档重置_last_clip；未清空重复仍去重，自身复制/关闭监控边界不变 |
| input-10 | 显式200URL成功接收后重新Settings.load仍videos=True/max0，未保存本次False/max7 | 旧分支先补成功接收保存；.19整合后进一步只在实际complete receipt且当前intent时保存，不将异步True当接收成功 |
| input-11 | 两个合成torrent及torrent+URL真实drop，一次undo只撤掉最后一次插入，两项失败 | 一次drop外层edit block+多torrent导入组块，原输入一次undo精确恢复，不删除已存torrent或任务 |

input-2文件计数/后台receipt由G3提供独立证据；main-12由root的主窗/状态栏指定像素矩阵覆盖。未以普通同名旧测试冒充这些针对性证据。

## 3. 本地模型与显式意图第一闭环

已实现共享候选/来源/判定：拒绝页先于去重；editor_key保留子页、runtime_key沿用旧身份；普通计数从rows派生，bulk未知链接数为None。内存队列快照区分同URL与同账号其他页；SiteMatch未就绪保持needs_judgement，不伪报不支持/可下载。renderer、详情信号和GUI接收使用同一模型，不再各自重复计数。界面动作固定edit/remove/copy/resolve。SourceRef按实际原文定位，Qt选区显式转换Python字符到UTF16位置。

预览不启动短链timer、不调用cookie_spec；自动Sites只离线后台match，最多一个matcher，失败不会自动无限重试。显式start/resolve_only才创建准备意图；短链job只持不可变URL/代理与stop/deadline，不持Qt/Settings/Cookie。router仅追加兼容keyword-only stop/deadline，每跳请求前检查取消并限制剩余timeout，原八跳/跨平台端点/close护栏保留。

实际阻塞解析全局上限2：被取消的daemon直到真正返回仍占slot，新意图用GUI timer排队，不无限生成等待线程。revision/source/options/settings四token防ABA；取消/编辑/关闭先失效，再取消worker。旧结果不提交、不清新文、不保存偏好、不结束新busy。帮助/onboarding偏好明确不在下载配置指纹。

start先准备，再GUI一次接收；普通目标此时才读取最终平台自身cookie_spec/proxy、构造TaskSpec。每项真实added/requeued/already_queued/问题写AdmissionReceipt；按SourceRef仅移除已实际处理URL，问题和原分享文本保留。DONE retry与try_add使用G2锁内intent_id，防同对象/同ID旧receipt误操作新意图。replace_receipt仅当前receipt.intent_id及原task/batch scope子集可替换。普通路径已移除GUI同步root_available，接收后只用G2内存wait snapshot/project，不清平台/网络/验证保持。

大文本只交G3 start_when_ready=True+intent_id，True仅importing；实际receipt先入_input_bulk_receipt、校验当前四token后保存偏好，G3随后才可清框/批准开始。TXT/CSV选择入口已交后台receipt，不再GUI同步读取/计行；多个文件的一次操作由G3新接口继续集成。

## 4. 首组定向结果与边界

新flow14项+旧review11项最终25P，raw `Temp/og/v019-input-flow-green.log`。首跑1F24P/7.96s保留：测试误把X/media当不同输入页；冻结路由把它视为同主页，改用真正不同的YT videos/shorts作为夹具，没有修改Route.key/paste身份去迎合测试。

覆盖被动短链延迟800ms仍0resolver/0Cookie、resolve_only无任务无保存、显式start最终IG Cookie来源、六种晚到(edit/ABA/options/settings/cancel/close)无任务/无保存/不清文本、混合拒绝+ready+重复的精确receipt/source、DONE同ID原子token、scope限制更新，以及取消/重启实际最多2解析调用。旧review整合后仍11P。

G2另外运行真实path E2E两项2P/3.75s，raw `Temp/og/v019-path-e2e-first.log`：真实MW接收/Token→本机root等待→recheck保持暂停/冷却/IG guard→Pinterest真实gallery worker经loopback写入精确图片；IG保持0请求。执行归属G2，不计为我重复运行。

本步骤尚未完成独立v019行为pin/E1窄迁移、完整旧输入回归、失败启动/资源反证及最终整合；不宣称.19整体完成。

## 5. 准备截止、文件桥与真实E1迁移

增加30秒逻辑deadline定时器：即使解析底层阻塞，GUI意图仍按时结束，保留原文并显示重试；实际阻塞函数仍占全局2槽直到返回，不用取消伪造资源已释放。Qt粗定时器提前唤醒会按剩余时间重新安排，不遗失截止。线程start失败同步释放该槽并保留输入，后续真实Start可以成功。短链展开到未知网站时在同次准备中先离线判定，再一次接收；判定失败保持needs_judgement，重试仍是离线判定，不误入短链网络解析。

多文件接缝使用G3的_bulk_import_files：GUI不read/count/isdir；AdmissionReceipt保留所有batch_ids、warnings数量以及有界中文来源结果details。文件operation_id与编辑器intent不同，不能挡掉文件回执，也不保存输入偏好；失效文本意图的晚回不覆盖较新receipt/Undo范围。G3独立实测多文件真实drop（CSV120URL+表头/姓名，TXT150URL+100注释）两批次及重放去重通过，执行归属G3。

新增flow边界后与旧11项合计31P/8.86s，原始 `Temp/og/v019-input-flow-step5.log`。新增覆盖：短链→Sites单次接收、解析deadline、线程启动失败再启动、帮助偏好不取消意图、emoji前缀的原文精确编辑/移除、晚文本回执不夺新scope/文件汇总保全部来源。随后另补离线判定失败重试案例，后续定向组结果另记。

`tests/test_v018_e2e.py` E1仅迁移主动解析触发：无交互800ms明确0HTTP/0cookie_spec/0task；主动resolve只t.cn且无Cookie/任务；Start才读取Instagram配置。原错误Weibo worker拒绝跨平台、IG冷却、源Cookie不串用断言全保留。E1-E8+独立生命周期原13例全部13P/20.13s，raw `Temp/og/v019-input-e2e-first.log`。这是现有loopback真实Qt/调度/worker检查，不是新性能基准或全套。

## 6. 独立三声明及反证（首有效组）

新增 `tests/test_v019_input_pins.py` 与独立probe/rules，只读取固定release **15e686db364319b1b6383dc3fe6941a7288007e0**，未改旧GOLDEN、MUTANTS、v14/v16/v17 reference或v018规则。两个独立-I子进程均三profile隔离、offscreen系统Fonts、socket/DNS禁止实际请求、真实scheduler暂停且max_tasks=0；resolver为纯假返回，cookie_spec仅记录平台，不读任何凭据。每个child保留完整stdout/stderr、结构化输出、命令/退出、probeSHA、被测产品源码前后清单。

- v019-preview-local-only：同输入/路由/RuntimeKey不变；仅旧自动解析调用由[SHORT]变[]，未解析标签按准确布尔值变化；Cookie/任务/偏好仍为空。观察1500ms覆盖旧150ms debounce+600ms短链timer+worker投递，不是放宽产品deadline/性能预算。
- v019-explicit-input-intent：old手动resolve与new主动resolve均无Cookie/任务/保存；Start后最终IG URL/platform/kind/max_items、Cookie站别、清框和保存次数严格相同。
- v019-input-receipt：混合拒绝/有效/重复，真实队列仍只有同一IG任务；原问题URL保留，新源码只额外保留原换行。新逐行URL/物理行/状态/计数和receipt IDs与真实scheduler IDs严格对应。另只声明旧Start直接建立source短链spec而新准备期间编辑使旧意图不提交、不保存、不清新输入这一确定分支。

首有效组13P/16.75s，raw `Temp/og/v019-input-pins-attempt3.log`；原始child证据同名目录。3条正pin、7类负例（改路由、resolve读取源Cookie、丢问题、假计数、假ID、晚加任务、晚保存）以及3个实际源码mutant（恢复自动resolve、准备时读源Cookie、receipt遗漏真实taskIDs）均执行。初始fixture scope错误13E/0.41s、第一次850ms观察旧timer未完成的1F/5.05s也分别保留first/attempt2日志，未当成产品失败。随后修改probe异常打印、mutant按各自对应声明必杀，最终组另记。

这些Qt/输入/来源路径不是disk/marker/finish随机驱动的范围；不借旧299460模型结果宣称新流程已验收。仍需定向旧输入组、root统一整体/视觉和四流程验收。

## 7. 旧输入回归、ABA与第四条BT声明

首个11模块旧输入/router组真实21F406P/52.42s，raw `Temp/og/v019-input-focused-first.log`。分类处理，没有以大白名单跳过失败：恢复YT watch带list的原提示（label使用原URL而非规范化后丢query的URL）、无效magnet标签、网站拒绝原因、单链接完整tooltip、按数量排序且保留页面类型的分组，以及Instagram主页节奏提示。后两者是旧信息保留，不算新版本功能。

另新增options ABA反证：解析阻塞中修改max再改回，真实1F/0.90s，raw `v019-options-aba-red.log`；修成控件每次信号增加单调generation并立即invalidate，不能仅比较当前值hash。后续完整flow已过。设置保存由root既有_input_settings_committed主动invalidate，帮助偏好仍不影响下载意图。resolver新增兼容stop/deadline已有直接请求反证：取消/过期首次0请求，剩余timeout精确收窄，response已close后下一跳取消0额外请求。

其余旧UI断言按三条声明逐项迁移为实际receipt：混合问题不弹warning，但精确问题URL/中文原因/原换行/真实taskIDs保持；Sites未就绪先完成离线准备，不再凭undecided建立可执行任务；显式resolve可处理所选链接，自动timer始终不启动。旧7条短链用例的替身增加兼容keyword参数并等待真实准备完成，明确验证7次主动调用，避免因替身TypeError造成假0调用通过。平台暂停从短通知动作改验真实receipt两条IG等待、X不受该平台暂停，以及现有继续入口确实解除平台标记。G3仅接管旧文件drop/busy两个函数的3项，使用真实后台接收/重放，未跨改其他段。

root另外授权单列 **v019-bt-local-wait**：BT与web一样不在GUI同步探目标根；保留BT须知、取消、文件选择、重复身份，实际scheduler继续根检查/空间/保护。_bt_links_ready删除root_available调用；_pick_bt_files显式free_space_fn返回None，显示空间未知。core.settings只refresh_bt_spec增加keyword-only probe_root=True及对应条件；False保守保留pinned root/selection。root拥有MainWindow._refresh_spec线程分流：GUI False，后台仍True。静态核对refresh_bt_spec的TM.load_state/受管torrent读取仍是本机profile IO；原TM.keeps_root会访问目标根，现在延后，未声称清掉所有GUI文件IO。bt_dir_problem与布局为词法检查。

第四条独立old/new pin精确记录旧缺盘GUI拒绝、无task/无须知，与新0GUI root probe、须知后同BT身份/无Cookie spec接收；增加4类负例和一个真实恢复GUI root probe的源码mutant。新pin模块现共19项（四正pin、11负例、4实际源码mutant）。没有将BT变化藏进原三条receipt声明。

真实旧BT缺盘用例保留完整前半段（BT忽略媒体选择、web保留、BT独立保存根），后半改为实际第3BT任务接收QUEUED→scheduler非GUI线程root等待，proc一直None，不启动外网BT。另真实saved state重贴GUI禁止TM.keeps_root，手动调用同一个MainWindow scheduler hook于后台线程时仍实际检查并切回当前根/保留files。picker适配明确传未知空间。root还修复新表格对RLO/零宽字符安全显示，复制/原文保留；旧安全测试迁为实际DisplayRole，仍精确要求dn=movie�4pm.exe且无RLO。

## 8. 定向收口与冻结范围

完整13个定向模块真实 **451P1F/95.88s**，exit1，raw `Temp/og/v019-input-final.log`；14个归属/跨授权文件前后SHA完全一致，`v019-input-final-{before,after}.json`。其中router/host契约/短链安全/whitespace复杂度、全部新flow/19pin、原E1–E8与生命周期13例均通过。唯一F为旧Sites matcher测试等待后台asked达到25后立即断言GUI busy清空；证据是25唯一URL已完成调用但最后4条done尚未投递。没有先判flaky或改产品：在原5秒内等待条件同时包含asked==25及not busy，保留25唯一URL、最终精确标签、无内核导入全部断言。

两完整旧UI模块随后 **54P/9.47s、exit0**，raw `Temp/og/v019-input-ui-final.log`，两测试文件前后SHA一致，`v019-input-ui-final-{before,after}.json`。其fixture改用既有生产_shutdown，停止新controller/path/receipt后台及原timers，避免旧仅scheduler.shutdown留下窗口跨下一临时profile活动。较早2F106P/56.43s原日志保留：是迁移夹具未计torrent输入原尾换行、误把resume_platform返回的手动PAUSED数量0当作该平台QUEUED数2；精确纠正后2P/1.02s，未改产品。

实际结果分开报告，不把451P1F写成单轮452P。最终54项覆盖唯一失败与两文件cleanup变化；其他398个定向节点沿用上一组实际通过证据。整个测试/产品的最终统一验收仍由root执行。所有G1相关文件Ruff通过，未跑全套、benchmark、装包或真实账号/外网平台。

冻结文件：core/input_analysis.py、core/router.py（只stop/deadline kwargs）、gui/input_controller.py、gui/mw_input.py、gui/bulk_input.py；跨授权仅core/settings.py的refresh_bt_spec函数。新增tests/test_v019_input_{old_review,flow,pins}.py及tests/tools/v019_input_pin_{probe,rules}.py；精确迁移tests/test_v018_e2e.py E1、test_gui_v014_input.py与test_v017_input.py（文件drop两函数归G3）。main_window/input_details/input_experience以及全局SERIAL分组归root，path/scheduler归G2，receipt/bulk实现归G3。后续不再改产品/测试/工具，等待root整合结论。

限制：独立GUI pin比较的是列出的URL/platform/kind/Cookie站别/max_items、原文、调用/保存次数与真实ID关系，不宣称它完整序列化所有TaskOptions；原完整引擎/BT参数及保护旧pins须由root整体保留执行。新GUI模型没有继承旧随机模型覆盖；性能未重新测量，不把旧.18 prefix优化再算.19成果。BT-only/pinned-root保存位置行是否给出实际根的视觉说明已提示root核对，G1没有擅自改其布局。

## 9. functional-A诊断轮后的输入legacy收尾

root授权在诊断轮实际停止后收尾；`Temp/og/v019-functional-a/diagnostic-summary.json`是原始失败和中断证据。本轮当时selected6417，存在原生主题卡住、未开始/未teardown节点，不能称完整通过。只认领以下输入失败，不改root负责的新settings格式pin、v014 bridge/scheduler线程fixture或主题问题。

| 原失败 | 处理及保持的语义 |
| --- | --- |
| test_gui_features首个profile提示 | 恢复原“右键主页任务可加入订阅”的一次性提示，仅实际接收profile、无问题/重复、当前无订阅时显示。没有将遗漏包装成新交互；原日期、文案持久化及TaskOptions断言全部保留。 |
| test_subscriptions短链预览 | 被动800ms仍0resolver/0task；显式resolve-only后才得到原目标及拒绝列表标签，缓存不重复请求。fake_resolve只补兼容stop/deadline的keyword签名；最终队列已存在仍是同ID/already_queued，改从真实receipt核对。 |
| test_integ_app短链退出 | hung替身补兼容keyword，主窗调用明确是主动resolve；原4个来源调用、至少3个阻塞worker、2.5s退出上限、最终无订阅/无弃置提示全部保留，没有调大deadline。 |
| test_v014_review_gui三项 | 同频道不同页仍只入首个、另一页保留原分隔符；坏magnet和拒绝torrent从弹框迁到真实receipt，精确状态/原因/原文、无task、已有ID对应均保留。 |
| test_v017_paste重复 | 保留旧PasteResult前4字段、全部文本/光标/undo步数；新增duplicate_input/duplicate_editor逐项精确断言，不用只比前4字段掩盖来源错误。 |
| test_contracts_v013拒绝list | 原4种拒绝平台/页面原样，两个Bili作品子页与主页按不同editor_key、相同runtime_key明确“同账号其他页稍后加入”，不是相同链接合并；没有改Route或RuntimeKey。 |
| test_v018_repaste三项 | 实产品恢复跨平台已解析短链来源箭头和DONE“以前下过”提示。前者仍只读取目标平台Cookie/proxy，后者仍复用同一TaskState/ID、手动优先级0、本次max7；未知目标用离线fake matcher给确定原因，完成后真实receipt留原source，不以旧warning当结果。 |
| test_v018_big_box两个参数 | 恢复accepts_sites=False原有≤64KiB分流：共享候选只把内置链接交后台，未知URL及原分享文字/分隔符留框。G3获批精确7参source_text/remaining_text，真实complete、当前四token和源全文一致后才改余文，失败/忙/ABA不提前清框。 |

判定大文本仍保留原>64KiB无GUI提取路径。新增all-unknown开关关闭反证：210条、原说明完整保留，0后台handoff/0task/0下载偏好保存。混合开关两case使用真实SQLite和原_add_tasks入口，而不是fake返回True即清框：False实际接248内置、留两个unknown和248个原分隔符；True实际接250；批次都暂停且0task/0worker。消费者的complete/ABA/后台失败三分支由G3独立运行3P/1.50s，本组不冒称独立重复该三分支。

另修一个真实接缝：主动resolve完成原来只发给新详情，简短预览不自动重绘。现在analysis_changed同时驱动纯renderer，直接消费同一份模型，不重新分析或启动网络；typing仍150ms，主动操作才解析。既有resolve-only案新增精确“微博短链接 → Instagram·主页”完成后断言。

首target **19P2F/7.84s**，raw `Temp/og/v019-input-legacy-a-first.log`。两个F并非调松夹具：坏BT的Route.tab误进通用主页指引，core/input_analysis只将既有无效BT判断前置；Kind.UNKNOWN+tab的直播/专辑误显示“未知”，mw_input恢复原类型标签。原两例修后 **2P/1.02s**，raw `v019-input-legacy-a-two-green.log`。

最终定向 **133P/54.57s、exit0**，raw `Temp/og/v019-input-legacy-final.log`。包含派来具体节点、repaste/big_box小模块、全部G1 flow/旧review/19独立pins（含4实际源码mutants）、旧v014/v017输入54项、GUI feature两个子进程以及E1单条真实loopback/错误worker身份/平台节奏检查。没有跑整个subscriptions/integ_app/contracts_v013，也没有跑全套、benchmark、构建或装包。Ruff全过。

13文件前后SHA完全一致，`v019-input-legacy-final-{before,after}.json`；其中包括未改动的GUI feature入口/脚本和G3 mw_bulk用于接缝来源对账，不算G1跨写。汇总 `v019-input-legacy-final-summary.json` SHA256 `2d3c1be478113b78d38d9f14449f10608c35ae9a74aaf1643c1d85c1897add0b`。最终本组产品SHA：

- gui/mw_input.py：`3f5b1936864eb403552ae470aa8b16f6f79a5208f507069522113b1fcfa14eea`
- core/input_analysis.py：`03ec8346253ea8ab2eb3e7251c6af48381fc2cd3babca207391edf1bbec5d79c`
- G3 gui/mw_bulk.py接缝：`f504e1168393ea3ccf1c113280d60617ceea1b13a5cec7ba4377cd4789358b6f`

至此本组再次冻结，等待root统一新源码整体/串行验收，不把133项定向称为全部0.19通过。

## 10. 完整serial-A后：全消费清框与纯队列重复提示

完整serial-A由root运行，193P11F1skip/635.296s正常exit1、sourcechanged空/deps相同；不是全部通过。其中原BT T1已真实创建任务且须知1次，原分享文案“【资源】 自取”残留；T2身份/文件选择/重复任务数都已通过，最后缺旧“跳过1个已在队列中的链接”提示。按root仅输入owner解冻，没有运行原长BT E2E、改其断言或放宽超时。

先仅新增两个真实MW反例，在原产品源码上 **2F/1.09s**，raw `Temp/og/v019-bt-input-two-red.log`、产品/test SHA在`v019-bt-input-red-before.json`。分别严格检查实际BT TaskState/receipt/原source span、重复同ID对象/旧intent stamp/须知0/Cookie0/偏好0。根因是总是只减URL spans，且通知只处理新增或问题数量非零。

仅mw_input窄修：仍在当前intent guard内，实际source=input候选非空、每项均在consumed且可定位，才清空全部已处理分享文案；任何未消费问题仍走原精确减spans。仅新增数和问题数都为0时，按already_queued数量恢复原完整skip提示；不改receipt/ID/Cookie/配置/BT须知行为。两例 **2P/1.00s**，raw `v019-bt-input-two-green.log`。

另外5个真实mixed case **5P/1.73s**，raw `v019-bt-input-mixed-five.log`：拒绝、短链未决、媒体未选、同账号其他页、取消文件选择，均只接收另一项，逐字保留问题URL、原前后文/分隔符；原receipt物理行/选区可验证，当前输入还能精确定位问题。没有把mixed分支改回旧的URL-only余文；bulk source_text/remaining_text路径不动。

获得与G3互斥的Qt时段后，相关定向 **135P/46.56s、exit0**，raw `Temp/og/v019-bt-input-green-focused.log`。包括完整G1 flow/旧review/19独立pins四实际mutants、旧v014/v017输入54、repaste/big_box、旧v018路由/paste/子页/worker guard/legacy references不漂移检查。原v019-input-receipt严格REJECTED+'\n\n'和ID关系仍过，所有旧rule/oracle均未修改。详细原始argv、范围前后SHA、日志SHA见`v019-bt-input-green-summary.json`，SHA256 `f427628836b64dca27456afa70c4e5415ea9ca3a0e1c3337f6a3974d2a2431ee`；6个范围文件前后完全一致。本步骤mw_input SHA `78c8542c2c004202b2f9bfedc0a81710cbf18bcfb75fe9b3223e9d30f5bcc6c9`；input_analysis仍`03ec8346253ea8ab2eb3e7251c6af48381fc2cd3babca207391edf1bbec5d79c`。

已明确释放Qt时段。root随后指出同一输入的并发接收回执缺winner ID：原try_add锁内发现已有对象但只返回None，GUI后续误当already_queued且task_id空；若winner实际是另一页还会误消费。本步骤没有顺手改它。现按root授权只写两个真实MW竞态反例，以cookie_spec实际调用点插入另一来源TaskState，同页/异页均不引用未来API名，待G3结束后先红、G2新原子TaskAdmission API落地后再接GUI。此竞态当前尚未执行或修复，不混入135P结论。

## 11. 原子接收winner回执及DONE复用的独立边界

G3释放Qt后，本组获独占时段只跑两race：真实cookie_spec调用点发生在GUI初次active查无之后，替身插入另来源真实sched.add，再由原生产try_add裁决。**2F/0.99s**，raw `Temp/og/v019-admission-race-two-red.log`；同页already_queued的task_id为空，异页误报already_queued。两个已有winner的对象/配置/旧intent检查已先通过。产品/test前后SHA在`v019-admission-race-red-{before,after}.json`。当即释放时段，没有同时修产品。

G2随后新增frozen TaskAdmission(created, task_id, url)及Scheduler.admit，旧try_add完整兼容；G2自己核心矩阵89P/0.79s，不计本组执行。GUI接入只消费同一锁内快照：created为新建；existing同页写真实ID并消费重复；existing不同editor页写busy_other_page+实际owner ID，保留原文、不纳accepted。没有失败后再find_active，也没有GUI外层持锁；existing不夺owner的配置/intent。快照不是未来仍存在的承诺，原对象/intent取消保护保持。

两race接后 **2P/0.89s**，raw `v019-admission-race-two-green.log`。相关原轻量范围加两race **137P/44.57s、exit0**，raw `v019-admission-race-green-focused.log`；7范围文件测试前后相同。汇总`v019-admission-race-green-summary.json` SHA256 `fb661ad5669b8a4d0ce3ea6ee16b1a8e85f7858bc09805dbed9dd516caa49be4`含精确新增9 nodeids（两BT兼容、五mixed、两admission race）。此时mw_input SHA `805cb3bcdfd2b2e1ffbae50d6cc182b8b11ec77ede864b13d0a703f91e398956`，scheduler为G2的`08ae5116533bdba973dbab65ccf125e7b5bd487d1a0ea9249468cb50c12ecdff`。

root只读Ruff指出helper参数win遮蔽fixture。137结束后按授权仅改helper局部参数win→window；全模块alpha-normalized AST相同、Ruff通过，未重跑137，证据`v019-admission-race-helper-rename.json`保留前后SHA。该字节差异没有冒称被137同字节测试过。原旧rule/oracle继续未动，Qt时段已释放。

root/G2只读又确认DONE路径独立绕开新admit：初次active无→Cookie期间其他来源抢入→_past_task仍找到历史DONE→旧retry不查另一owner。依root另授权独立参数化same/other两case，不改前两个race：预建真实历史DONE（to_dict/旧marker/priority10/max7/Cookie快照），Cookie首次才插winner（旧intent/max123/自身Cookie），后续读取只记录返回，偏好仅记录，避免stub先抛遮蔽目标。

仅跑这两case得到 **2F/0.99s、exit1**，raw `v019-done-readmission-two-red.log`，前后SHA在`v019-done-readmission-red-{before,after}.json`。两例首断言明示历史DONE已变queued，active同时有历史与winner两个真实ID/URL；Cookie调用两次且替身没有提前失败。custom message附带to_dict与marker，但pytest默认repr省略深层dict，未到达的后续完整保持断言不算已执行。root确认这些首断言已足以确认缺陷，不为更长repr额外重跑。

已释放Qt并再次冻结产品/测试。当前DONE反例仍红，等待G2受保护readmit_done具体契约；未来只可据实际requeued/existing/stale结果处理，stale保原文、不自动新建。该未修边界没有混进137P或任何完整版本通过结论。

## 12. DONE原子复用、真实stale与冻结路由声明的组合缺口

G2发布DoneReadmission/requeued、existing、stale后，本组只接mw_input：传捕获的历史URL，requeued沿用原TaskState/TaskSpec/ID，队尾由API同锁处理，GUI不再move_to_back；existing按同次锁内URL快照判同/异页；stale保留输入并提示“历史任务已改变，本次未加入；原链接已保留，请再次开始”，不自动新建/不保存选项。新增真实stale adapter在调用原API之前真的forget历史DONE，再调用原API得stale，原产品先 **1F/0.84s**，接线后两DONE race+stale **3P/1.03s**。保留全部旧identity/intent取消保护。

当时相关140项得到 **139P1F/55.08s**，raw `Temp/og/v019-done-readmission-green-focused.log`，不是140通过；唯一F为旧v018 route pin，输入/混合/BT及v019严格pins均通过。汇总 `v019-done-readmission-green-summary.json` SHA256 `7be149ba4b56469526f3f0205499b1431fc502ef489af6b688e813d699abf73b`，保留12个准确新增flow nodeids及7文件前后同字节证据。当时scheduler仍为G2的AB00版本，不能将该运行继承给后续clone故障防御修正。

本组静态另发现G2 readmit_done非法detached clone identity路径会返回stale但live已QUEUED；G2承认原32项未覆盖该故障并按root政策另行红→绿。新API将非法clone整体丢弃，live仍current则保留已准备原spec/options并诚实返回requeued，失效仍stale；G2独立123P/0.98s。此为G2执行证据，本组不冒称独立复验。最新scheduler SHA `53f37752151649daf552076fd7580d2339c10b177110048dbba6ac2133455ce2`。

路由F根因是冻结helper在无效magnet恢复后只递归ref_links(restored)，丢了旧提取器已经识别的独立整行generic bare fallback。隔离子进程真实a1f8978输出只有Flickr，15e686db364319b1b6383dc3fe6941a7288007e0和当前产品均输出Flickr、图片，且两者extract_link_occurrences/extract_urls源片段逐字相同。不是本次产品路由新变化。最初见证手写OLD误含图片，先后保留两次夹具失败日志 `v019-legacy-links-first.log`（24P1F/3.55s，含旧route一项）和`v019-legacy-links-witness-corrected.log`（23P1F/1.05s）；没有把失败当参考已证。纠正为实际a1 OLD后新24项 **24P/1.03s**，raw `v019-legacy-links-witness-final.log`，实际child命令/exit/stdout/stderr/函数SHA见`v019-legacy-links-witness-final/released-extractor-witness.json`。

经root明确授权新增外层`tests/tools/v019_legacy_links.py`，不改旧helper/类别/refs/golden/MUTANTS或router。仅原规则拒绝且确有无效magnet delimiter恢复时：每个frozen ref链接必须独立整行；补项只能来自old且original/restored都精确整行literal bare并符合原fallbackregex；任何old无法解释（含magnet）即拒绝；按整行最早位置唯一排序，先独立要求new严格等于该向量，再AND原冻结规则。不能借原规则unchanged早返回绕顺序；无任意substring找位置、不硬编码站点、不从new补URL。三代v014/v016/v018路由调用点仅追加这一拒绝后fallback，不删除/固定动态harvest或更换seed。v014原magnet NEW_MARKERS控制仍完整保留。

新24项包含真实旧失败和a1/15e/current见证、三种generic域名×旧是否已见图片、丢失/新增/错序/重复/改URL八负例、query/embed/prose/validmagnet/无恢复六个边界、原old含未解释magnet拒绝、输入不变及禁止调用产品parser的反证。枚举参数按实际pytest节点计算，不冒作更多独立测试。当前已启动helper24+旧v14/v16路由2+原140轻量范围，共166项；结果待完整退出后补记，不运行原长BT E2E/全套/构建。

该完整定向已退出：**166P/50.93s、exit0**，10条既有Qt drag弃用warning。raw `Temp/og/v019-input-composition-final.log`；evidence `v019-input-composition-final-evidence/master-24272.jsonl`实际collection166，setup/call/teardown各166且全部passed，session_finish0/unconfigure齐全，trace直接读为空。14范围源码前后完全相同，首次组合执行前保存的五个冻结文件SHA也完全相同；P14/P16原MUTANTS赋值源片段和HEAD严格相同。新helper24节点加本轮flow12节点，实际新增总36，精确完整nodeids、原始argv及日志SHA均在`v019-input-composition-final-summary.json`，不是通过事后collect推算。新literal自然参与harvest，三代路由gate仍实际完整运行，未删除/锁死语料。

Ruff检查本次7个相关py全通过，git diff --check通过（仅其它组docs原有CRLF提示）。本轮稳定SHA：mw_input `e756522430ac1342953d3e3518e4015ba56f49d69f3c348709c7153813d29865`；input_flow `f940a1c1ac65acc98e5858566bdba2f9ca5d8dc04dd535e517ee788ac7a19693`；新helper `25e93abca0364fd0320cdb283425b43c7ddc2eefac65244d0cfbb3a497678f3c`；新组合测试 `ee50790763ceb2c08fee4300e8c801c7922aff3059975c196bc705ed3f4e6c8f`。三个旧route调用点文件SHA在14范围manifest内，原旧helpers/类别/refs/golden/MUTANTS没有产品逻辑改动。已明确释放Qt/pytest时段并冻结本组产品、测试和helper，后续仅root统一整体/串行验收；166项定向不等同整个0.19通过。

## 13. 完整functional E订阅更新失败：精确前序复现修饰键泄漏

root完整E正常退出1：6326P1F62skip6xf/367.984s，10worker生命周期/595map/deps/HEAD前后一致，唯一F为原`test_sub_run_options::test_update_all_in_the_window_marks_new_at_manual_priority`。初次手动全部更新真实2任务、priority/新标记/status已过，取消后selectRow(0)+更新选中未建新ID。原报告未记录当时修饰键/选中状态，不能直接说是计时、调度回归或flaky；E原失败保留。

获独占Qt后，原模块4项原样顺序 **4P/1.28s**，raw `Temp/og/v019-sub-update-original.log`；原输入体验模块13+原订阅4+新真实MW观察1 **18P/2.21s**，raw `v019-sub-update-neighbors.log`。增强观察字段后单项 **1P/0.73s**，raw `v019-sub-update-fields.log`。新观察只包装真实on_update记录keys/结果，取消后确为2 CANCELED、active/bulk均空；正常环境selectRow产生一个selection event，按钮启用，真实回调(1,0)，原新ID/不标新/手动优先级断言通过。这些局部通过没有抹掉E原F。

Temp小Qt向量先用QTest widget overload，但实测modifier始终0，只算阴性，不声称已施加修饰键。改为真实QWindow事件后，8向量中CtrlShift+初始未选产生0selected/0selection event/buttonFalse；Ctrl+已有选择会toggle为空。脚本与原始结果在`v019-sub-select-mechanism/observe.py`、`result.json`、`observe_window.py`、`window-result.json`。随后真实MW受控CtrlShift新观察 **1F/0.79s**，raw `v019-sub-update-controlled-red.log`、flags `v019-sub-update-controlled-red.json`：Qt实际100663296，取消状态/active/bulk先过，selectRow后仍0selected/buttonFalse；首断言在click之前，因此该红本身不冒称已执行后半回调。finally真实释放两键并记录回0。

root提供完整gw5前序226节点/14模块，本组仅回放一次，原body/产品一字不改；Temp plugin逐call记录Qt modifiers，仅在目标包真实selectRow与_update观察前后状态，无注入键/替代回调。结果 **221P1F4xf/210.17s、exit1**，唯一仍是原订阅node，raw `Temp/og/v019-sub-prefix-once/raw.log`。实际collection与call顺序和原prefix逐项一致，setup/teardown各226，finish1/unconfigure/trace空。五个相关原文件与最早对照前SHA严格一致。

这次真实链首次非零恰在`test_receipt_keyboard_tab_and_shift_tab_reach_actions_without_mutating_or_submitting` call前0→call后Shift33554432；之后跨v016pins/旧review/gdl/disk/input_experience保持到目标。目标真实全部更新创建两个queued；取消后两个canceled；selectRow前后raw selectedIndexes都空、resolved keys也空，0/1行可见，ExtendedSelection/SelectRows、sorting开启、table/selection未blockSignals、read_onlyFalse、按钮False。唯一_update调用为all_=True，第二次按钮点击未调用_update，故fresh0；不是Cookie、ID或priority发生变化。该prefix没有记录queryKeyboardModifiers，不补造原E或prefix不存在的字段。完整独立解析proof `v019-sub-prefix-once/verified-reproduction.json` SHA256 `3971f62fffedc627f007f7a3bb292be755c34e9a977bc16f732461017e84576d`。

已经释放Qt/pytest。按root最新决定优先修producer测试的真实Shift释放/cleanup，保持原subscription consumer句句不动；consumer显式ClearAndSelect仅曾获可选授权，尚未apply。producer属G3文件，已将真实链和最小修建议交root协调，当前未跨写。新受控review红暂未作为最终候选通过，待producer方案明确后收口。

root随后明确将receipt_gui中该producer单函数转交本组窄修。只增加局部sys导入和finally cleanup：在reject前仍有效的真实QWindow上keyRelease(Shift,NoModifier)，立刻保存Qt modifiers；原reject/wait_orphans仍执行。只有原body没有异常时才assert清理值为0，避免新增cleanup断言覆盖原先业务断言异常。没有添加wait、修改原8次Tab/8次ShiftBacktab、焦点/可见性/原文/0提交/单批次/暂停队列断言，也未修改任何产品或原subscription测试。

受控红观察源完整原字节移存`Temp/og/v019-sub-update-controlled-red-source.py`，copy双SHA相等记录于`v019-sub-update-controlled-source-copy.json`。永久新review移除全部受控参数/键注入，保留真实cancel→raw/resolved精确选中→button→真实on_update(1,0)→新ID/不标新/manual；补记录queryKeyboardModifiers、current/raw rows/UserRole/_by_key但不把原不存在字段补写成E现场。最终新增准确只有 **1 node**：`tests/test_v019_subscription_review.py::test_selected_update_after_cancel_reports_real_selection_callback_and_owners`，无故意红进入候选。

仅一次轻量顺序复验：producer原node→原sub_run_options四项→新review一项，**6P/1.76s、exit0**，raw `Temp/og/v019-sub-update-cleanup-green.log`。同一Temp只读observer记录6项call前后共12个Qt modifier值全部0，producer之后0、原consumer无键注入且真实创建1新任务，review真实回调一个key/(1,0)。7范围文件前后SHA相同，最早保存的5个产品/旧consumer文件至今字节未变；producer整个原try业务体AST严格相同，模块其余部分源文本相同。没有重226或重全套取绿，原E和226同F继续保留。

汇总 `v019-sub-update-cleanup-green-summary.json` SHA256 `55816c7ed2c032d30b3b6f205b42986b542c5a7c01d6af68270c632605bb49e2`，含实际6节点collection、各阶段6P/finish0/unconfigure/空trace、原始日志/evidence SHA、源码前后、受控红源SHA和226复现引用。最终producer文件SHA `428be97bbfb11fa2a1678548d9d4a71ea20f1e98ab5c569a1acca143647f2a53`；新review `969edf2466f440770e09a32cf1293da1ac4eb259be23c6d104540b5245a6b54c`；原subscription文件仍 `cc51b105c82cf308d38da67e90ba8538e6e5ce047a5cc3ff78d31b7352d34e0b`。Ruff两文件全过，diffcheck过。已释放Qt/pytest并冻结本组所有代码/测试/文档，后续只由root统一完整候选验收，不将6项称为整个0.19通过。
