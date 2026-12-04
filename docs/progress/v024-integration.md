# v0.24 平台支持与扩展

从 v0.23 完整交付断点开始。工作分为能力声明、支持详情、主动本地内核检查、公开引擎模板和关闭平台后的恢复。

初始红例及原件见事件 0116 和 [边界证据](evidence/v024-matcher-boundary-red.json)。两轮都先于产品修复完成。首轮有一处错误事件字段，纠正后重新运行三个完整审计场景，三者真实失败。

独立文件由三个子代理并行实施，统一冻结后验证。新实现尚未形成通过结论。


## 首轮集成与独立修复

主树首轮集成因 Qt 原生 Aborted 提前终止，两次最小原节点诊断仍在收尾复现。相互独立的下载模板、协议与后端在单独冻结工作树验证，结果分别保存，不合并成整套通过。

v024-first-integrated-a、kernel-diagnostic-a/b 的主 pytest 都实际 exit3/Aborted，源码、HEAD 与依赖稳定。原始 trace 和诊断原 stdout/stderr/response 均保留，未伪造 session_finish。

v024-minimal-qt-lifecycle-a 的两个独立正常退出子进程用例实际 2P，1.26 秒。隐藏详情单独关闭与无请求的空闲绑定都通过，当前还不能解释主动绑定收尾崩溃。

独立树 cfb8ca6 的 media/wire 组合为 1F1P，2.32 秒；模板修复树 9b11405 全模块 19P；源映射各自前后稳定。主树对应修复提交 4e76852。

独立后端 ec9ce02 完整 358 节点为 354P4F，25.72 秒，全部正常收尾、空 trace、706 文件和 17 依赖稳定。四个新拒绝例先在测试错误解码 '@@OG' 事件前缀时失败；仅修复 harness 后，四个原拒绝断言实际 4P，0.41 秒。修正已集成，原失败记录保留。

所有轮次原件路径与 SHA 位于 evidence/v024-integration-diagnostics.json。v0.23 桌面程序、快捷方式与可转发测试包已经完成，v0.24 仍是开发候选。


## 主动生命周期恢复与最终定向

已定位并修复主动 Qt 绑定的原生收尾崩溃，完成 582P/4 精确冻结跳过的同源定向回归、八张真实截图逐张审查及独立原件复核。导出的公开引擎模板在全新目录从真实 CLI 入口完成 19P。完整 F/T、编译产物和发行尚待执行。

相同实际两阶段 helper 的主动 QObject 绑定对照为 1F1P，绑定子进程真实 exit3、无绑定 exit0。绑定改为显式关闭和断开信号的普通 Python 对象，保留请求身份、代际及迟到结果保护。

修复 Tab 键被表格单元格导航截留的实际产品问题。首次视觉检查还暴露 10 秒内实际两阶段未完成；缓存可信根路径解析，仍保留快照、检查前和检查后三轮文件哈希与每个目标边界校验，期限仍为原 10 秒。

窗口标题明确区分未核实的离线证据与实际本地检查；列表中文标签改善短窗口阅读。复制和原始证据仍保留原身份、原值与具体来源。

菜单测试原 monkeypatch 未拦截 Qt 原生 exec，真实触发菜单循环及 Windows access violation。仅按仓库原有方式改为模块内 QMenu 子类，原行为断言保留，四个 UI 用例随后正常通过。

导出模板首次真实检查实际 19P，却被 launcher PID 与 Windows venv pytest master PID 必须相同的错误要求拒绝。修正为记录两者、校验真实 master 生命周期及流文件名；全部原节点、阶段、哈希、trace 和依赖要求保留。重新导出至新 ZIP、新目录后真实 CLI 检查 19P，4.36 秒。

v0.23 的完整 Git bundle、恢复清单和七文件交付复制到桌面 OmniGrab 开发断点/v0.23.0，九个原件逐项重哈希。既有便携测试包和最新版快捷方式保留。每版完成同步便携包、校验说明和快捷方式已写入全局 AGENTS.md。

active-qt-lifecycle-b 1F1P；binding-lifecycle-check-a 12 个 call 通过后在测试菜单的原生 exec 崩溃；disabled-task-ui-check-b 4P。原失败保留，不把提前终止当完整通过。

integrated-regression-b 577P4F4skip，四个失败全是原 Tab 路径；keyboard-a 与 wire-b 各 1F，真实超时及原 stdout/stderr 已记录。路径修复后 paths-c 1P，four-d 4P。

integrated-final-c 在冻结 081f70d 上 582P、4 个新增编译包专用 setup skip、1 个既有 urllib3 弃用警告，85.30 秒；707 文件与 17 锁定依赖、HEAD 前后稳定。原六个红例函数 AST 和 46 个断言完整保留。

独立报告 4b3cdedd 核对 181 原件、586 节点逐阶段顺序及正常 master 收尾。四个视觉 child 正常 Qt exit0；16 个原 helper 句柄为 8 个正常阶段和 8 个已取消快照，无孤儿。四次实际 yt-dlp 版本 2026.10.26，本地 API 通过；两阶段耗时 6.08–6.44 秒。

八张 PNG 覆盖深浅主题、100%/150% 和 420/720×480，主代理全部逐张查看，独立复核逐 chunk CRC、真实像素及按键/滚动/按钮回执。此为 offscreen 证据，不扩大为原生桌面或读屏器验收。

导出包 b SHA256 ecb8da8fa2f89c34b0d44a0f5e06dd6251d509e50e9c15f0c69e05cfd58a5c22；clean-b 报告 SHA256 4ab45666cd76f05dd054e0534315e04dd5ae31ba1c634654e159304fa9c1249d，明确 whole_application_verified=false。

最终定向证据绑定 081f70d；之后 eca4802 只改变 public_engine_kit.py 检查器。后续完整门禁将重新冻结当前全部 707 文件，不将旧通过外推为当前完整通过。

从当前冻结候选实际收集 additions/all/F/T，独立重核与 7268 个 v0.23 原节点精确互补；运行完整 F10/Tn0，保留原 63 skip、两项严格 TAIL，新增四项编译专用 source skip。

归档清洁源码、full/lite 构建、原 17 编译检查和 80 helper 以及新增四项真实编译内核检查；独立核验 ZIP 后建立本地标签、七文件交付、桌面版本快捷方式、便携测试 ZIP 和完整恢复断点。

v0.25 TAIL 与低速限流债务已有外部红例及最小补丁草案；完成本版交付后继续。历史小数带宽、吞吐与原始 RSS 趋势开放项未被本轮代替或宣称修复。


## 完整源码与设置生命周期修复

最新用户指令为“跑完0.25收尾停止”，v0.26–v0.30不再自动执行。v0.24 冻结 2202f62 的完整源码为7359P/67skip/2原TAIL；过程中观察到主题重应用性能回归，正常Qt对照证实临时设置窗口被新增闭包保留。一行连接修复及新增回归已集成，当前修后定向583P/4编译专用源码skip；将重新冻结完整门禁。

长期偏好继续为最多64项独立结果、使用可用并行席位；每版都有桌面便携测试ZIP、校验说明和最新版快捷方式读回。当前执行上限改为v0.25。current-user-scope.json成为交接生成的明确目标输入，旧路线保留为历史。

SettingsDialog.finished原lambda强引用self。5轮show/close/drop+GC/DeferredDelete仍保留5个窗口和5115个自有控件，主题切换逐步上升。一行改为bound method，原_close_platform_support行为保留，同一正常Qt原oracle5轮全回收、5个weakref全dead。真实主窗口原已有exec后deleteLater，未把parentless探针扩大为用户主路径已泄漏的声明。

新增原生对象与关闭清理回归先在8e35426真实1F：finished/binding/controller清理已完成但owner仍存活。唯一产品修复提交202199a在主树cherry为d49799a，所有原回归断言保留。

通用桌面放置工具的真实中文快捷方式测试两次失败。诊断证实ASCII JSON正确恢复UTF16，WScript接口在Save前把中文FullName改成问号，系统ACP为932。v3采用IShellLinkW/IPersistFile，原ZIP/复用/新目录/句柄守卫保留，原27项Temp隔离检查全过；没有因此声称真实桌面放置已执行。

v0.25独立7513076已含限流债务与TAIL修复：不新增真实请求、不绕过限流/账号保护，保原strict标记到实际XPASS证据产生。总限速、同优先级平台公平和长等让位正在另一独立树开发，当前不将草案称为可交付。

原2202f62完整7428=6824F+604T，F6760P/62skip/2TAIL/343.78s，T599P/5skip/1711.86s；180秒case与1800秒阶段、restart0均未放宽。源码707文件、17当装锁定依赖、12个实际pytest进程/逐节点所有阶段及空trace由独立审计42368957重算。

完整联合记录原SHA1ba8605b；原63skip身份和两个strictTAIL不变，仅增加四个预声明编译专用source setup skip。原7268节点与分区全部保留，新增160；这份完整通过仍只绑定2202，不作为之后修后源的完整通过。

control-a子Qt真实5个oracle失败，但启动器把venv launcher和实际Qt PID强制相等而自拒，原件保留。v2只补实际parent_pid元数据及正确lineage校验，全部oracle/guard/正常Qt流程不变。control-b为Qt25868/launcher24968正常exit1、5次失败；bound-c为Qt54640/launcher63036正常exit0、全部回收，原Popen句柄只指launcher。

control/bound两物理树raw唯一Settings一行差；独立报告a92e6e98核对所有原件、22个进程回执、707/17及42个control/main仅EOL差。未声称OS完整沙箱、活跃support/controller、冻结程序或完整性能阈值已验收。

修后d497定向23模块实际583P/4skip/1既有弃用警告，105.61s（outer106.39），source/HEAD/deps稳定，包含新增原1F回归。原始stdout、master与辅助进程/图片SHA索引已保存。

v0.25实际6个新TAIL runner全部P/2.09s；两原strict例真实XPASS(strict)按原策略2F/exit1/0.88s。旧125函数展开200节点全部P/50.79s、空trace、709/17稳定；未迁移strict或改原断言。限速四新+六旧此前实际10P。

复制到仓库的本轮JSON只做明确CRLF→LF行尾转换或逐字复制，每个原始SHA与归档SHA均记录在v024-full-gates-lifetime-and-scope.json，不把二者混同。

将当前707文件重新收集、独立核对并执行完整F/T；观察原主题重应用成本，同时保原预算和旧skip/TAIL身份。通过后归档、full/lite构建、原17+80与新4真实冻结内核验收、ZIP独立核对和桌面交付/完整断点。

v0.25独立集成树d5f0dfe前移了Settings修复及回归，后端与GUI按真实DTO集成总带宽/公平/让位；须真实红绿、混合引擎与异常进程回收、完整源码/编译/桌面便携测试包验收，再保存最终恢复点。

v0.25完成后停止，v0.26–v0.30延后。历史小数带宽、吞吐、RSS及未知旧T7原因按实际证据披露，不因本轮新增功能改称已达标。


## final3 完整源码收尾

冻结f088fbd真实完成7437项：7368P/67setupskip/2原TAIL。独立重算全部原件、逐节点阶段、12个实际进程及707源文件/17依赖一致，原超时10秒预算保留并通过完整复验。当前只证明完整源码，尚未声称full/lite产物或桌面交付完成。

主树从3b436a7精确cherry为f088fbd，仅产品source_digest及原测试模块追加八节点。源文件完整有序哈希使用最多四个读取器，不缓存摘要，不跳过pyc/资源，原路径及open审计守卫保留；异常关闭会join所有本轮读取器。

原5ad完整T单例及静默单例两次真实10秒超时保留。修后同600秒targeted/180秒case/10秒GUI下原单例1P，全部相关42P；固定2089个SDK文件/20776634字节的指纹仍与原串行golden完全相同。

v0.25字幕a537与实际预算9a正在独立组合；其测试和程序不修改本版冻结源。用户最终目标及停止边界仍为v0.25。

实际收集7437=6824F+613T，169新=95F+74T，原7268节点与分区全保，修后新增8个T节点与final2原7429精确互补。collection SHA8e7f814f，707源mapa3958f91，17锁定版本满足。

F-final3实际6760P/62skip/2原TAIL/20既有warning，345.99秒（outer347.047）；T-final3实际608P/5skip/4既有warning，1289.19秒（outer1289.906），均正常exit0。没有改动180/1800秒、F10/T0、restart0。

全部12实际pytest进程configure/collection或master投影、逐node setup/call/teardown、session_finish/unconfigure与空trace重算一致。所有运行前后源码/依赖/HEAD一致；63原setup身份加4原编译专用setup身份，2原TAIL身份精确不变。

checker55ebea55仅在两个实际阶段终结后由664b7f生成并真实执行；完整joint原SHAbc1daa16。独立joint原SHAc06564a4标准状态independently_recomputed_joint_verified，releaseheld=False；原8个证据reader函数AST保留。

F-final3比final2少一次原test_sites_children关联的urllib3 SSL弃用warning；无新增种类，原日志不证明具体缓存或宿主原因。本次T7实际call14.3995秒，setup0.0046、teardown2.3446，未宣称所有历史性能目标已达标。

release-v3只将真实collection/head/count/map更新为本候选并保原17+80+4/67skip/2TAIL/ZIP/tag守卫；尚未生成真实发行checker。checkpoint-v3保留原v2坏SUMS反例，并补完整11文件预期绑定及精确.25两TAIL政策；纯Temp22项检查通过，尚未真实保存本版恢复点。

原始JSON只做明确CRLF→LF归档，原SHA与归档SHA逐个记录在v024-final3-source-proof-index.json。源码完整通过不替代编译、真实平台、账号、Explorer、读屏器或新吞吐/百轮浸泡结论。

仅更新README/docs/root交接后保存precommit全文件manifest，提交清洁源码，建立Gitblob/行尾独立映射；实际full/lite构建、原17+80及新4冻结检查、两个版本的原生界面补充观察、ZIP逐项核验后交付。

交付后同步本地版本目录、最新版桌面快捷方式目标/工作目录读回、桌面固定便携测试ZIP/校验说明、全refs含worktree HEAD的完整断点。

继续已授权的v0.25字幕及预算组合、精确TAIL期望迁移和完整源码/编译发行；v0.25全部收尾后停止，不推进v0.26及以后。


## 首轮编译失败与final4候选

2644ade首轮双构建、原native与17项smoke及80项helper实际通过；新增4个真实编译内核检查为2P2F，原发行包因此保持未交付。SDK默认插件发现触发隔离审计保护，旧EXE单因素对照通过。两项受控源回归2F后修复，相关33P，已合入主树；将完整重验新源并重构建，所有候选产物在完整通过前保持held。

产品仅_isolate增加YTDLP_NO_PLUGINS=1，及_diagnostic_error使用最多8个帧的文件名/行号/函数名和原异常，不读取源码行。原audit、source_digest、三项真实YTDLP接口调用、wire与期限均不变。

两个新增回归追加原test_v024_local_kernel_check模块；d97首次测试producer的linecache patch作用域过宽而干扰pytest格式化，原件保留，不称其2个有效红。d4修正作用域后正常red-b2F；7879ac8修后green-a33P，所有原断言与测试函数AST保留。

v0.25独立fdb461a预算/字幕组合24P，733源文件/17依赖稳定。原MP4补128KiB VTT按同一个32KiB/s钱包实际计费4秒；取消后无最终/临时字幕、下一语言或重复视频请求。四张source offscreen图主代理逐张查看，720×480与DPR1/1.5入口完整可点击。

后续完整源码与候选构建可针对同一个冻结候选并行准备；清洁archive来自真实Git blob/precommit manifest。正式archive独立验证、发行、桌面放置与断点仍须等待新完整F/T和全部编译门禁实际通过。

首轮full/lite原build进程退出0，原SkipDependencies、17锁定metadata、1372源码/175明确行尾映射核对通过。ZIP全173/lite139文件路径/CRC/尺寸/SHA逐项与实际产品一致；full SHA74b27cd5、lite225bd565。这些ZIP保持原件，不以新代码重新标记。

原17 smoke为16P与精确1network setup skip，真实master正常退出和空trace；原10+28+42=80全部通过。旧helper原件证明原Popen正常回收退出，不伪造其没有记录的显式Close字段。新增4 gate真实2P2F、12阶段、master正常exit1；8个helper句柄exit0/reap/Close且profile不变，进程正常退出不能代替YT功能通过。

两YT响应的actual_source_pin和existing_compat_names为P，仅本机extract/process/prepare为RuntimeError。SDK插件发现链与platform环境探测相符；gethostname为堆栈/静态链定位，不据此宣称发生外网连接或实际启动子进程。stderr为空的唯一现场原因未插桩确认；受控红例证明源码行格式化可被audit阻断，修复避免这一额外IO。

旧实际EXE因果对照：full/lite各control failed与仅YTDLP_NO_PLUGINS=1 passed，保持真实snapshot/pin/三接口、20秒、严格audit，8个原phase句柄退出回收且EXE不变。此为旧EXE环境对照，不作为新默认编译产物通过。

源green-a实际33P/26.05秒（outer26.75），原正常red-b2F/7.23秒；707源、17依赖、HEAD前后稳定，完整master收尾/空trace。Ruff E9/F与AST/diff检查通过；七个原E501长行未改，不声称全规则零告警。

独立组合报告4756d0fa重算128原件/13轮、预算17及Qt2个新原句柄；4秒为真实monotonic而非virtual。取消例512是throttle前记录的请求收费参数，不能称实际已写出字节。所有验证仍为自有Temp/手写目录/loopback，无真实账号、Cookie或平台。

归档JSON原SHA与CRLF→LF后的归档SHA见v024-first-compiled-failure-proof-index.json；不覆盖先前失败及其已构建产品。

实际收集修复候选final4、执行同源完整F10/T0，原180秒case/1800秒phase/restart0不变，原setup/TAIL身份不改；独立重算后才生成新完整gate结论。

实际重构建full/lite，重新执行native/原17+80与新增4全部功能验证；通过后再做真实编译界面观察、ZIP预检/独审、本地标签与七文件交付、桌面测试ZIP/校验说明/快捷方式读回及完整断点。

v0.25组合实现已就绪；待本版完成后实际合并、精确移除原两TAIL strict标记而保原节点与oracle，完整门禁和新的分发便携包验收后停止。


## final4源码、T4失败保留、F4+T5与实际本地交付

最终source ca1562d，707源/map648fc88b/17锁定依赖。实际collection7439=6824F+615T，旧7268节点及phase全保，171新增=95F+76T。F4 6760P/62setupskip/2exactTAIL20warn326.21s；T4 1F609P/5setupskip1264.66s，失败为X暂停后Y metadata120s等待；T5独立610P/5setupskip4warn991.41s，whole991.844s正常0。三次记录均保留；未改变产品、原oracle或180/1800/restart0。

原T7单例1P17.38s、原T1/T2→T7被动模块3P34.906s/T7call15.108s。正确Y peer与2MiB完成是后续实测，不能定位T4根因。T4开始原BT模块时native BT已结束，T7相隔约78.33s，不能归因为未证实的并发。T5T7call13.999s且在.25新targetBT之前结束368.454s。

真实联合checker bacdd001仅在F4/T5终结后生成并执行，joint cca73248；独立joint e8cfb34f逐节点/12真实pytestPID/空trace/所有raw/预算/source707及17META重算。7370P67精确setupskip2exactTAIL；原8reader AST未变。旧f088历史绿色另存v024-complete-frozen-f088fbd，不能替代当前源。

同ca1381文件Gitarchive正式独审596b7eaa：644 Python AST/175明确EOL映射与原707真实验证raw一致。重构建full173/lite139文件，EXE36f95e64/37670ff7，PE0.24.0.0；build独审ebd5ff2b与runtime独审dc4328c9。新原17项16P1网络setupskip/80helper全P/4SDK全P；caller显式清除YTDLP_NO_PLUGINS，产品隔离内部设置。资源及SDK语义代码已核，compiled Settings reader/UI流程未完成，scope False保留。

用户物理Escape停止补充桌面交互后，两个自有临时profile分别通过原--quit正常退出/reap/Close，无kill、source/product不变；仅原生主窗口曾观察，不写支持详情或reader完整交互通过。后续未再使用Computer Use。

实际release-v6生成checker4f676ad0，preflight b897ed3f；本地annotated tagv0.24.0→ca1562d，tagobject f3ee9df4。7文件交付 Temp/og/OmniGrab-v0.24.0-delivery-20261114，独审5a5e32aa逐ZIP成员CRC/SHA/Windows路径和注释tag。fullZIP53390383f2dde0b83dccc1f585da1ae1db6bf731651b1dc1037002a073e564a2、lite6b206ee304219ba034339e5f8093f1a9b3612cc31439683f57ec42e740316995、source7b116d2f226542edd443a9803f2b2354a7be853997670b19119faa6c71aa8a91。

实际placer-v3创建Programs/OmniGrab-v0.24.0、桌面OmniGrab v0.24.0.lnk并COM读回target/workdir/args为空、桌面固定便携测试包/v0.24.0的fullZIP/说明/SUMS。未启动该用户安装副本，不读写真实应用profile。完整Git恢复断点另执行并由外部Desktop回执判定，当前提交保存本轮全部验收与失败链。

原始及归档SHA/EOL映射详见evidence/v024-final5-delivery-proof-index.json；manifest两条历史limits在v6及.25v2强制存在，fresh工具独审d866d42c无放宽原guards。继续.25 source633候选99针对项通过（不是fullgate），独审c5e76fa4，完成最终字幕和全链交付后停止。

桌面放置独审c7085691进一步实核Programs全173成员、桌面3files及原COMcreate/read；额外原工具COM只读真实快捷方式正常0/reap/Close，目标/工作目录/空参数一致、快捷方式SHA未变，实际PE0.24.0.0。
