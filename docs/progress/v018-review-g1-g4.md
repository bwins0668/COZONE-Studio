# v0.18：G1／G4 独立审计与修复

## 范围与隔离

- 审计未由本代理实现的输入／Sites／路由和 G4 平台总览、筛选、通知、恢复升格、订阅窗口、迁移与状态栏。
- 按 Product Design audit 技能先捕获当前版本的隔离 UI。为遵守不碰真实用户数据，预检使用隔离的 Product Design 上下文，不读取真实配置。原生 Qt widget.grab 是本轮捕获工具，窗口使用临时 APPDATA／USERPROFILE／LOCALAPPDATA，全部下载与请求仅 loopback。
- G1 生产文件只报告给 G1 修，不跨写；资料库模块由 G1 单独推进，不在本代理编辑范围。

## 当前证据与步骤

1. 平台页：本轮新生成 `Temp/og/v018-review-g1-g4/01-platforms-100` 的浅／深、720／1280 四图。已查看浅色720和深色1280：胶囊与文字能读，长保存路径按省略显示，可通过选中行查看完整说明；尚未据此声称完整可访问性合规。
2. 继续检查筛选溢出、订阅只读、键盘与150%状态，结果将逐条补记。

## 待复现事项

- 原审计 main-1：清除完成／自动归档写失败仍可能丢失唯一任务记录，代码仍有未检查 append_archive 返回值的路径；新反证测试已写，等待执行。
- 原审计 main-5：长状态原因可能撑宽窗口；新实际窗口与截图反证等待执行。
- 父代理补充的 Sites 底层 HTTP 重定向可能绕过内置／Meta 平台 URL 队列防护，准备本机假响应复现，未证实前不标漏洞。

## 已复现、报告、修复的 G4 问题

| 问题／原审计 | 本轮独立复现 | 修复与反证 |
| --- | --- | --- |
| main-1：归档失败丢失记录 | 注入 append_archive=0；清除完成仍移除唯一记录；自动归档两条 DONE、keep=1 只持久一条。首次2 failed/1 passed | 精确全批成功才移除；失败完整 snapshot 写回 tasks.json，保留 dirty 与重试退避。JSONL全批先序列化，短写／flush失败截回批前长度。另测序列化失败、实际写入9字节后抛OSError，原字节不变。 |
| dialogs-1：退出登录无条件释放验证保持 | 父代理代码复核，核对有效来源后加入 file/browser/auto/none 六种组合及 export删失败、选择保存失败反证 | 登录管理保留用户 file/browser 选择、使用当前 Settings；Cookie状态窗口原有 file→auto 操作保留。只有 cookie_spec 无有效来源才 release；未知状态和失败保守保留。确认文案不再承诺匿名或暗示正在下载的任务立刻换身份。只写假文件，不读取Cookie值。 |
| input-7：订阅编码损坏 | UTF16导入0条；GB18030中文名变成replacement字符；新增两例均失败 | UTF8（含BOM）、UTF16 BOM、GB18030严格解码；无法解码明确不导入，不用replacement破坏姓名。检查实际读取长度避免stat后增长。 |
| dialogs-5：订阅保存失败假成功 | _write抛PermissionError，窗口显示“新增1个订阅”并清空输入 | 明确“修改尚未保存到磁盘”；保留粘贴／导入原文，后台解析不消费原文。重复添加时可重试未保存列表，恢复写权限后确实落盘并清输入。保留内存项供导出，不谎称已持久化。 |
| 新增：关闭只读订阅仍交付pending写回 | 先安排后台job再把store.read_only置True，关闭仍调用on_pending | 关闭交付检查当前只读；异步结果已有只读检查；relink最终进入_apply_relink的只读检查。新关闭反证通过。 |
| dialogs-6：设置保存失败仍保留首次登录暂停 | _gate_first_logins调用before_first_login却丢失它已有的undo；保存失败只回滚Settings字段 | 收集每个平台undo，保存失败恢复字段后逆序undo；成功清理回调。设置显式保存接父代理Settings.confirm_reset，自动保存不确认；两次重启后UI保存成功解除默认值保护，失败仍跨重启保持。原first_login成功路径继续通过。 |
| main-5相关：状态原因被硬截断 | 800px隔离窗口本轮**没有复现撑宽**，但截图显示文本直接截断且无省略标记 | _ReasonLabel按实际内容区域省略，零最小宽度与可伸缩策略；text()/tooltip/accessibleName保留全文；Enter/Space原交互保留。截图与真实QLabel呈现断言通过。不能据此把旧“撑宽”复现写成已确认。 |

每个生产修复前均已向父代理报告具体路径／反证；settings首次登录问题沿用了已有API返回的undo，没有改G1库或G3 store。

## 已确认的 G1 网络边界问题（转交G1）

- 新增 `tests/test_v018_sites_redirect_review.py`：外站 `files.example/photo.jpg` HTTP302重定向到 Instagram、Facebook、YouTube的假媒体。三例均成功下载、未抛PermanentError，首次 **3 failed / 1.94s**。
- 使用SiteServer.rewrite_transport保留公开host供实际匹配，所有连接由local_only保证仅127.0.0.1；真实平台请求为零。已向G1和父代理发回证据，测试交G1接手；本代理没有跨写Sites生产文件。
- 提供实际内核源码接点：yt-dlp RequestsRH在adapter.send逐跳；UrllibRH需要实例opener的http_request/https_request覆盖初始与每跳，单urlopen外层不足；curl_cffi在C层自动redirect不可只靠Python最终URL检查；HlsFD即使prefer_native仍能回退FFmpegFD，外部下载必须按任务护栏标记拒绝未受控网络，保留本地后处理。
- 此项在G1修复并独立复验前仍为开放项，不将新增3失败隐藏或改成skip。

## 实际UI与证据

1. 平台总览：四张100%浅／深、720／1280截图均已查看；窄表保留平台、登录、节奏、文件夹、状态，完整说明随选中行更新；宽窄切换保留选中项。只读实现仅stat登录文件，旧测试设读取／内核导入陷阱也通过。
2. 状态栏：`before/04-long-waiting-reason.png`与`after/04-long-waiting-reason.png`已查看。后者显示省略，完整等待原因保持可访问名称和提示；激活暂停平台的键盘／鼠标旧测试继续通过。
3. 筛选溢出：`after/05-facet-overflow-keyboard.png`已查看。图标、123,456计数、需验证badge互不覆盖，长平台名省略；实际QMenu Enter选择更新FacetModel，原右键转发与宽度查询无副作用测试通过。未声称做完屏幕阅读器实机测试。
4. 只读订阅：`after/06-readonly-subscriptions.png`已查看，添加、更新按钮灰置；底部解释当前只读、可查看导出。另验证关闭时状态切换以及晚到结果不写。
5. 设置原生Windows字体：完全隔离LOCALAPPDATA／USERPROFILE后，两主题当前源码生成38张图、机械探针0发现；人工查看浅色平台页默认大小与深色BT页默认大小。详情／保存取消区域可见，较长下载路径折行，不存在上轮字体缺失。**退出崩溃使本轮截图门禁尚未通过**，见下一节。

证据根目录：`C:/Users/lvgua/AppData/Local/Temp/og/v018-review-g1-g4/`，不含真实配置／账号。

## 截图脚本异常退出的根因

- 重跑 `tests/gui_scripts/screenshots.py --only settings --themes light,dark --platform windows --no-readme`，开启faulthandler。打印38png、0finding后出现Windows access violation。
- 栈精确落在截图脚本末尾1259行 `os._exit(code)`：Windows ExitProcess仍触发DLL detach／shiboken对象清理。现成 `tests.qt_helpers.end_process` 已有TerminiateProcess路径与同类问题说明。
- 本轮PowerShell打印NATIVE_EXIT=0也出现fatal，因此不能只读exitcode就算干净。日志 `settings-windows.log` 已交父代理修框架；本代理不跨写测试框架。待100／150新进程复验。

## 原78清单对账与边界

- 已新反证并修：main-1、input-7、dialogs-1、dialogs-5、dialogs-6；main-5本轮为硬截断问题并修，原撑宽未复现。
- 本轮复验未复现／现有实现有对应保护：main-2（继续队列后restore sticky不再保留，新反证通过）、main-4（溢出规划查询无副作用）、main-8（菜单图标／badge与右键）、main-9（由父代理一次通知实现，回归中）；没有将其记成本代理修复。
- G1输入/Sites相关原项（input-1/2/3/4/5/8/9/10/11、platforms-1/3/5/6/7/8）生产实现由G1负责，本代理目前重点发现是新增逐跳HTTP绕过；其原项未全部由本代理独立复验，不直接标“已修”。G3的sites网络/批量调度项platforms-2/4不跨写。
- main-3/6/7/10/11/12、dialogs-2/3/4/7/8/10/11的原始完整行为尚未逐项独立复验；不能因当前定向回归通过便统一关闭。dialogs-9资料库重命名由G1继续审计，不在本次编辑边界。
- 未覆盖真实平台兼容性、真实账号、多显示器屏幕阅读器、真实锁定用户文件、故障磁盘断电行为；网络和文件故障均用隔离假响应／假文件注入。

## 验证记录

- 修复首批与Cookie／归档旧回归：38 passed / 5.15s。
- 订阅修复与controls／subscriptions：67 passed / 12.87s。
- Settings确认＋新反证＋旧首次登录／设置验证：83 passed / 44.99s。
- archive／overview／status组合：47 passed / 11.55s。
- 最新独立反证（含键盘与截图）：21 passed / 2.80s。
- Ruff六个生产文件与新反证模块通过；针对本组文件git diff --check通过。全树另有父代理正在写的交接文件尾部空白，不跨写。
- 所有pytest使用既有venv-test、`-X utf8 -q -p no:cacheprovider -n 0`；未跑全套、未联网、未装包。

## 后续原78对账：小屏、通知、恢复安全

- main-11 **重新复现并修复**：浅色主题空通知ButtonText仍为#1b1c1f（主文字）而非muted#5d6169，QSS覆盖了foregroundRole。加入unread动态属性与主题规则，重polish后浅深实际palette均为muted；有新通知仍用主文字。
- dialogs-4 **重新复现并修复**：available_height=600的隔离真实窗口frame688px。未滚动页面的最小尺寸挤高整个tab stack；给这些页面加QScrollArea保留可滚动内容，保存取消固定在底部。额外480px探针发现Qt首show暂存测量时的最小高度，增加首布局后的尺寸适配。480/600两例检查实际frame与保存按钮中心可达，当前通过。原settings_rows两处“必须大于560／必须填满90%高度”放宽成内容可用的闭区间，保留屏幕上限、BT无滚动、表头固定、行内边距等检查。
- 新增：Sites domain cooldown覆盖平台暂停badge。真实task model＋platform paused＋domain cooldown反证失败（badge仅显示域名冷却，tooltip同时说已暂停）；修复保留平台暂停主badge，域名冷却详情继续在tooltip。
- data-6 **新反证并修复**：源于tasks.json.bak的任务本轮暂停，保存后下一MainWindow的unattended恢复曾自动继续。新增命名sidecar `tasks_restore_pending.json`，格式 `{"needs_review":true,"version":1}`；存在标记即跨重启保护，tasks.json仍原列表格式。显式继续成功删除标记才解除；删除失败继续暂停；首次标记写失败不改写tasks.json，保留.bak来源，使下次仍受保护。新增两个重启、确认后下一次正常恢复、创建／删除标记失败反证通过。
- ig-5 **修复状态遮蔽**：重试判定改从Scheduler.export_waits取真实active cooldown，不仅依赖会被paused/held遮住的platform_states。初版测试误用了_task默认X却设置IG cooldown，已向父代理明确更正证据；最终明确platform=instagram的paused/held两例通过。不能把错误替身的首次失败当成证明。
- data-6与ig-5最终独立组合 **3 passed / 2.39s**；全新反证模块 **31 passed / 21.47s**。
- 新增settings/theme/status改变后旧一轮广组合输出2 failed/72 passed，失败均是中途修复前的480px与无屏幕默认高度；已经修正并在新进程定向通过，最终组合正在复验，不沿用旧进程结果。

## 原生截图复验：退出崩溃已修

- 父代理把截图末尾改为`tests.qt_helpers.end_process`后，本代理独立启动100%和150%两个新Windows进程，分别隔离LOCALAPPDATA／USERPROFILE，字体目录C:/Windows/Fonts，APPDATA由脚本再次隔离；仅settings/subscriptions/login/cookie/update，无真实平台请求。
- `native-100`：两主题 **60 PNG / 0 findings / exit0**；`native-150`：两主题 **60 PNG / 0 findings / exit0**。日志不再出现faulthandler fatal。父代理负责的退出路径修复已得到本轮实际UI反证支持。
- 已人工查看100%浅色默认平台页与150%深色默认平台页，胶囊、行标签、完整详情、保存取消可读。较短表区允许垂直滚动至新平台；未声称120张图全量人工逐张验收。
- 这两套截图在最后480px首布局适配之前生成；大屏外观不受该适配影响，最终独立反证另导出final/07-settings-short-480.png与600图作最终小屏证据。

## 最终组合与补充反证

- 原恢复／重试／设置组合 **104 passed / 91.20s**：独立审计、G4控制／总览、settings_rows、v014设置、statusbar、retry_scope、tray_restore、task_archive、reset。小屏最终480/600截图已人工查看：常规页可滚动，保存取消均完整可达。
- 新增真实FnWorker异常：解析函数抛ValueError后result=None，旧_on_resolved无法从返回值取jid，导致_workers/_jobs不清、resolving永久1。新反证 **1 failed / 2.78s**，已报告父代理；修复用Qt sender定位失败worker，与relink已有模式一致，保留输入和明确错误。
- main-7 **本轮重新复现**：needs=0的成功summary仍把tray route设attention，新反证1 failed / 1.55s，mw_tray正在父代理编辑，已转父代理修；不跨写。
- main-3／main-6 **本轮重新复现**：新增`test_v018_g1_review.py`纯核心两例，任务离开live表后summary.total变0；未知permanent被说成deleted，2 failed / 0.91s。已交G1接手核心与这两测试；本代理不跨写。
- main-10源代码复核仍push bt:exit-wait入history，已报告正在编辑mw_tray的父代理；本轮未做完整BT退出重启反证，仍不能关闭。

## 父代理修复的独立验收

- 父代理已修main-3/6/7/10，本代理接入`mw_tasks._forget`删除前`tracker.remember`，新GUI反证确保完成与移除发生在同一tick内仍计成功1、新文件4。main-3的纯核心反证另覆盖唯一RUNNING行消失时不会算0。
- main-6未知permanent现为manual／需手动处理，保留跳过逻辑；main-7无待处理的气泡route为None。本代理的两个纯核心／气泡／删除接线反证＋旧run_summary **12 passed / 6.36s**，所以这三项可标已独立验证；main-10等待父代理退出专项证据，不冒认本代理验收。
- 后台异常修复＋controls/subscriptions旧回归 **53 passed / 22.60s**。
- 本轮收敛成果：归档失败保留、退出登录保持来源保护、订阅编码／未落盘／只读／后台异常、设置确认／首次登录undo／短屏、状态省略／通知颜色／Sites暂停badge、任务备份待确认跨重启、被暂停遮住的IG冷却与移除前总结快照。Sites逐跳网络安全仍由G1在修，不能据G4通过宣称整体可发布。
- 最后新进程：完整独立反证模块 **34 passed / 15.25s**；首次登录设置定向 **3 passed / 38 deselected / 7.17s**。Ruff与本组diff检查最终通过。
