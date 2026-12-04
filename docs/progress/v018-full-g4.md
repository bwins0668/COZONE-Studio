# v0.18 整体功能首轮失败：GUI／visual收敛

范围：父代理完整首轮32F6034P后分配的GUI、退出、logout、预览、维护布局及visual故障；仅定向-n0，临时配置，不联网、不读真实账号。

## visual真实定位

- 正确路径是`tests/visual/test_visual_theme.py`。独立单文件`-n0 -s`、faulthandler30：**38 passed / 1.69s**；首次命令误用了根目录同名路径，pytest未收集，已纠正，不能把未运行算通过。
- 按gw9前序组合`test_gui_v014_tasks + test_v016_g4_dialogs + visual`，真实复现卡住。30s栈在`gui/theme.py:682 app.setStyleSheet(css)`，由visual的`theme_name` teardown `T.apply('light')`触发；不是像素扫描或绘制循环。日志`Temp/og/v018-visual-with-gw9-predecessors.log`。
- 组合随后自行Windows access violation退出（-1073741819）。准备停止前核验原PID64452→53428／创建时间，进程已退出，安全检查拒绝Stop-Process，未误杀其他进程。
- 拆分：tasks+visual **79 passed / 74.90s**；原dialogs+visual重新触发`setStyleSheet`20s栈与单核占用，核验PID63020／父38180／创建23:20:05后仅停止该本轮进程。
- `test_v016_g4_dialogs.win`原fixture只停scheduler/indexer，未释放主窗，其关闭的子对话框`deleteLater`也未flush。补hide→deleteLater→DeferredDelete后，完整dialogs+visual **69 passed / 21.13s**。`test_gui_v014_tasks.win`复用的旧close_window也只hide，随后只给该fixture补deleteLater／flush，不改共享GC、绘图或theme实现。
- 仅补dialogs收尾后的原三模块组合，以verbose和独立phase证据运行，**110 passed / 99.43s，exit0**。覆盖原dark-warn和38项像素。日志`Temp/og/v018-visual-original-combination-debug.log`；证据`Temp/v018-g4-visual-combination/master-51764.jsonl`有完整collection／逐项setup-call-teardown／session_finish0。
- 本轮过程中一度误将新组合判断为再次挂死：Windows已打开文件的目录Length显示0且重定向输出滞后，直接Get-Content证实JSONL在推进。新诊断插件工作正常，不能以Length判定空证据。上一个PID56580在核验父63772／创建23:23:51／精确pytest命令后被手动停止，该次不算通过；证据保留在`Temp/og/v018-g4-visual-fixed`。
- 未扩大deadline、skip、移除像素／尺寸断言，未将单文件通过替代原组合验证；原原生AV不能仅凭Python栈断言某一个Qt内部悬空对象，已确认的边界是前序QObject未按fixture生命周期释放，后续QSS重设出错／显著变慢。

## 已定位的旧断言与实际产品问题

| 失败 | 根因／处理 |
| --- | --- |
| gui_features日期预览、audit2预览省略、v013拒绝列表、v016输入栏 | 老测试setPlainText后同步断言，未经过150ms输入防抖；测试不是计时测试，接明确`_preview_links` seam，原文字、几何、像素宽度断言保留。 |
| BT exit等待 | 老测试要求“正在保存续传点”写进notice；与已独立验收main-10不写过期通知冲突。保留等待时间、事件循环、光标、shutdown时序，改断言状态栏提示且notice不含退出进度。 |
| logout两例 | 老文案保证匿名，已被dialogs-1修复明确来源及运行中身份。迁移为仍可能file/browser登录、不立刻切换当前任务；取消与删除行为原断言保留。 |
| archive平台 | 0.18使用平台徽标＋普通文字，老断言整段字染BT色。新断言要求BT标签、非空徽标、正常文字token；不删除视觉验证。 |
| YouTube订阅筛选 | 新下拉显示`YouTube（2）`。精确断言数量和itemData=youtube，BT仍不可订阅。 |
| gui_features后续Settings崩溃 | **实际产品问题**：脚本模拟可选updater不存在，新增平台页直接import recorded_versions导致整个设置打不开。改成ImportError/OSError/ValueError下版本信息为空，本地设置仍可打开；不导入下载内核。 |
| cleanup四BT行 | 整模块真实复现823px窗、内容410px、viewport382px、scroll maximum28。旧7项的560px基准已无法涵盖8项＋主题字体。保存实际clean_scroll引用，tab切换／扫描结果／BT列表更新后由父属单次timer按实际内容缺口增高，仍经原_fit_height屏幕封顶；保留原无滚动断言，在Qt resize后的下一layout事件再断言。新增双主题×桌面／560px小屏4例：桌面全部内容可见，小屏保持560且滚动可用。 |

迁移首轮10节点：8passed、2失败（features暴露可选updater真实问题／同一v013函数后两次setText还未flush）；补齐后features＋完整v013节点＋cleanup等 **4 passed / 3.82s**。

## 定向回归与最终边界

- 清理修复后完整`test_v014_review_gui`：**22 passed / 4.09s**，原像素／尺寸断言保留。
- 新`test_v018_full_g4`4项真实双主题／小屏布局，与完整maintenance、exit、features、audit2_g1、contracts_v013、v016_g1_layout：**129 passed / 36.13s**。日志`Temp/og/v018-full-g4-gui-regression.log`。
- 最终补齐两个fixture的QObject释放后，原tasks＋dialogs＋visual再加完整reviewGUI＋新4项：**136 passed / 32.04s，exit0**。日志`Temp/og/v018-g4-final-combination.log`，逐phase证据`Temp/v018-g4-final-combination`。相比只清dialogs的110项99.43s，增加26项后仍降至32.04s，确认隐藏主窗积累对QSS重设有实质影响；原38视觉像素项全部保留。
- 本轮11个产品／测试文件Ruff通过，`git diff --check`通过（仅父代理README已有换行提示）。
- 不代表父代理整个6034项功能矩阵已重新验收；不涉及真实平台、账号、安装、发布及0.19实施。

## 第3轮完整矩阵的只读复核

父代理候选版本为0.18.0，尚未发布。本次只读取`Temp/og/v018-functional-suite-3.log`与`Temp/og/v018-functional-3-evidence/gw*.jsonl`，未再次执行测试、截图或修改产品／捕获框架。

完整轮次结论是**13 failed、6070 passed、62 skipped、6 xfailed、6 warnings / 420.62s**，仍不是发布验收通过。下列本组10模块共**228节点**均有实际worker的setup／call／teardown各一份passed，共**684份通过phase记录**，无缺失、无skip、无xfail，不是仅凭failure清单未出现推断通过：

| 模块 | 节点 | 实际worker |
| --- | ---: | --- |
| test_gui_features | 2 | gw2-52404 |
| test_gui_v014_exit | 5 | gw3-36548 |
| test_v016_g4_dialogs | 31 | gw9-59036 |
| test_audit2_g1 | 22 | gw4-63824 |
| test_v014_review_gui | 22 | gw3-36548 |
| test_gui_v014_tasks | 41 | gw4-63824 |
| test_contracts_v013 | 51 | gw7-23584 |
| test_v016_g1_layout | 12 | gw0-38300 |
| visual/test_visual_theme | 38 | gw0-38300 |
| test_v018_full_g4 | 4 | gw3-36548 |

38项visual总setup0.808s／call0.650s／teardown0.333s；包括原dark-warn在内的像素项均实际完成，gw0与dialogs所在gw9的trace日志为空（直接读取核对，未只依赖目录Length）。

### 本轮不能省略的退出与告警

- 必须纠正“无worker退出／无180s超时”的初步描述：`gw1-55748.trace.log`首行明确`Timeout (0:03:00)!`，JSONL停在`test_contracts_v017_gui::test_tasks_from_the_backup_always_pause_the_queue[visible]`的call，缺call／teardown结果；stdout第529行也记worker crashed。不能因为其余6070项通过就忽略。
- 该call原本触发“继续队列”，真实栈却是NoticeBar.trigger_action→mw_safety.show_platforms→mw_dialogs._open_settings_tab:351→dialog.exec，说明新平台hint覆盖了关键动作，进入真实模态设置后无人关闭。stdout第106行还出现guards.eventFilter的Windows AV输出。这个超时／退出与新hint链相关，不能归为本轮visual复发，也不能在G3修复前标记已消除；已将精确路径及phase发父代理。hint修复须包含该真实节点，不能仅改为忽略crash。
- pytest的6个warnings为4处urllib3弃用TLS选项、2处旧Qt拖放事件构造器弃用（同一输入辅助文件94／95行）；未发现其直接引发本组失败的证据，不为消除warning而改产品TLS或拖放行为。
- stdout另有本机127.0.0.1 HTTP handler的WinError10054连接重置。日志没有将该输出绑定到具体nodeid，因此仅保留为本机伪服务器噪声待框架复核，不能断言已定位为预期或直接删除捕获。
- 损坏subscriptions／library等WARNING属于本轮失败反证的真实诊断输出，不能把notice被覆盖后的用户动作缺失当成“只有日志噪声”。相关hint／媒体路径由G3／G1负责，本代理没有跨写。

## 待放行的100%／150%全景截图方案（未运行）

1. 等G1媒体反证与G3 hint定向验收结束、父代理冻结源码后，记录候选版本与源码SHA。使用既有venv-test，无安装；100%和150%两个独立Windows Qt进程**顺序**运行，避免媒体生成／字体渲染争用。
2. 每进程单独创建临时APPDATA／LOCALAPPDATA／USERPROFILE与输出目录（`Temp/og/v018-release-shots/native-100`、`native-150`）；显式使用`C:/Windows/Fonts`和Windows QPA。截图脚本会再次隔离APPDATA，并禁WebEngine、真实worker与真实更新检查；仍须父级三个目录隔离，不以脚本仅隔APPDATA替代。
3. 调用既有`tests/gui_scripts/screenshots.py --themes light,dark --platform windows --scale 1`及`--scale 1.5 --no-readme --out <对应临时目录>`，不带`--only`，覆盖注册的全部场景与默认／窄窗变体。不给当前docs截图目录写入，避免旧证据被覆盖。
4. 每进程分别核对原始退出码、stdout/stderr是否fatal／AV／timeout、PNG实际数、checks JSON列出的场景／尺寸／主题／DPR与finding数；不以“0 findings”替代干净退出，也不预先把旧120张计数当新全景应有数量。
5. 人工查看两主题／两DPR的主窗默认与窄宽、关键notice动作、平台页窄表与详情、清理页四BT行、订阅只读状态、登录来源提示；逐图记录。脚本未提供的失败／只读场景需单独列未覆盖，不能用已有定向Qt行为测试冒充截图。
6. 截图不建立真实平台请求、不读真实Cookie；预览联网／首用hint时序以离线行为证据单列，不通过截图重置once标志掩盖时序问题。仅在最终全景完成且异常／finding已处理后更新发布证据，0.19仍待0.18验收后再启动。

## functional-A主题切换性能与通知布局生命周期

本节在functional-A结束后，经父代理明确授权实施。A轮本组visual38项均passed，仍持续前进，**没有把它称作挂死**；完整A轮6F6108P62skip6xf／350.83s，父代理确认6F为其证据插件继承父worker环境身份判断，另行处理，不是本组功能失败。

### 只读顺序与性能定位

`Temp/og/v018-release-functional-a/workers/gw4-34640.jsonl`实际先后包含updater、Sites redirect、marker model、viewer、BT gate、IG、subs、scheduler／net／lifecycle／library／local contracts、wiring、v012、BT safety／quotes、G4 controls、bulk／Pinterest，最后visual。关键Qt相对顺序为viewer→subs→wiring→v012→controls→visual。

visual浅色setup约0.002s／teardown0.007s，深色切换setup／teardown约2.5–4.5s，call主要为毫秒；符合QSS重新应用大量遗留控件的成本，不能归因于像素扫描。viewer的LibraryDialog确有部分只close的旧用法，但其ViewerDialog由`LibraryDialog._viewer_closed`明确deleteLater，不能笼统断言viewer均未释放，也没有在本轮扩到viewer文件。

### 最小前后对照

只串四个授权模块的原相对顺序：`test_v016_g4_subs`→`test_contracts_v016_wiring`→`test_v012_regr3`→`test_v018_g4_controls`→visual原fill参数组10项，共70节点。临时内存Probe只在模块边界记录QApplication.allWidgets／topLevelWidgets及类型，序列化纯数字／字符串，不持有窗体引用；未改全局测试框架。

| 阶段 | 总耗时／结果 | visual前存活对象 | visual10项setup／call／teardown总计 |
| --- | --- | --- | --- |
| 原始短串联 | 70 passed／28.71s／exit0 | 6369 QWidget、363顶层，含23 MainWindow、10 SubsDialog、2 SettingsDialog | 10.1853／0.0158／10.6268s |
| 四文件主窗及既有deleteLater正确收尾后 | 70 passed／8.40s／exit0 | 8 QWidget、3顶层、0 MainWindow，剩一旧v012 NoticeBar | 0.0467／0.0136／0.2242s |
| 再收尾旧bar，布局先排空的临时诊断 | 70 passed／8.24s／exit0 | 仅1个既有样式anchor | **不用于关闭产品晚回调问题**，见下文 |

原始每模块边界MainWindow数为subs后4→wiring后17→v012后22→controls后23；与代码13个wiring主窗、5个v012主窗、4个subs主窗及1个controls真实once主窗一致。

四文件修改仅真实`_shutdown`→hide→deleteLater→flushDeferredDeletes；已有dialog.deleteLater补flush；v012纯NoticeBar加finalizer。所有原断言保持。未改产品主题、GC、像素、超时或跳过策略。原始／中间／最终log与inventory均在`Temp/og/v018-g4-lifetime-{before,after,final,settled}*`，失败日志不删除。

### 清理暴露的真实产品晚回调：先红再修

直接删除纯NoticeBar后，虽然70项assert通过，日志出现真实RuntimeError：`NoticeBar.showEvent`的`QTimer.singleShot(0,self._relayout)`在控件销毁后仍调用`_relayout`，访问已删QLabel。不能用提前processEvents排空来掩盖产品边界，已第一时间报告父代理；其随后明确授权只修这一个产品点及独立正式反证。

新增`tests/test_v018_notice_lifetime_review.py`两例：真实push／show→deleteLater→flush确认C++对象已销毁→processEvents；另一例保留窗体，证明初次布局仍真正执行。旧源码**1 failed／1 passed／0.66s**，销毁后回调记录`[False]`，并实际捕获label already deleted stderr。

本机`QTimer.singleShot.__doc__`为None，因此用PySide6.support.signature.get_signature确认真实签名包含`(msec:int, context:QObject, functor:Callable)`，同时核对项目既有7处同类用法。产品**只改NoticeBar.showEvent一行**为`QTimer.singleShot(0,self,self._relayout)`，让QObject生命周期自动取消迟到回调，不删正常布局。

撤回fixture提前processEvents，恢复直接hide／delete／flush。原70＋新增2：**72 passed／8.69s／exit0**；原始`Temp/og/v018-g4-lifetime-context-fixed.log`无RuntimeError／Traceback／fatal／timeout。没有把测试assert通过当作日志干净，已另查原始日志。六个相关产品／测试文件Ruff和diffcheck通过。

### 视觉来源变化与补图

此前274全景＋4hint图来自旧NoticeBar单行修复前源码，不能继续说与当前候选逐字节完全同源，也未悄悄覆盖原图。按原相同隔离和真实可见场景，顺序补拍新源hint两倍率、各浅深2图：`hint-context-100` **2.297s／exit0**，`hint-context-150` **2.062s／exit0**；0网络尝试、日志无异常，新源137文件前后一致。

新源清单SHA为`818d242ba5aab3f5ee4ca404c19d989d54ff37ce6ce1a8ffcc32dcb2dbe3a169`，与旧清单逐文件仅`omnigrab/gui/notice_bar.py`不同。已人工看新100%浅hint与150%深hint，文字／动作正常；未重跑274全景或声称其已变为新源截图。

NoticeBar最终SHA256：`16DAFA8F76460780826C0A9D97A65147F4B9C67F3A8501C35481E1D833FA82A8`；新的正式回归SHA：`77188867ED7472B8B1745EEDEE6D2010D9B99852D4441E9AF37D24ACCE12D462`。父代理负责用新产品／测试快照执行下一轮完整门禁；本组不追加其它性能或生命周期范围。
