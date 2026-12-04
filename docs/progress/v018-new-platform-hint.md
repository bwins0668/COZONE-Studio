# v0.18 新平台提示优先级与可见确认

## 实际故障来源

候选版身份从0.17切为真正0.18.0后，`_new_platforms_hint` 的真实版本分支开始执行。第3轮功能日志 `C:/Users/lvgua/AppData/Local/Temp/og/v018-functional-suite-3.log`：**13 failed、6070 passed、62 skipped、6 xfailed／420.62s**；本组接12项新提示相关，viewer数据库问题由G1处理。

不能写“所有worker正常”：主代理和G2复核gw1-55748.trace.log，`contracts_v017_gui::backup_tasks[visible]` 在180秒dump时主栈是trigger_action→mw_safety.show_platforms→SettingsDialog.exec，随后该worker原生AV退出。原“继续队列”动作被新平台提示的“查看平台”替换，导致误开模态设置；这不是原visual回收问题，也不能把断言改成history来掩盖动作丢失。

本组在第3轮结束前仅只读。结束后主代理授权mw_safety与测试，另明确授权mw_tray退出timer名单追加一项。没有修改12项旧失败的任何断言，没有改平台、路由、Cookie或持久格式。

## 根因

原helper只看版本号、平台列表和QSettings once键，完全不看现有current、sticky、held或actions；notify未设timeout，成为永久sticky；随后立即写`platforms/notified_v018=True`，即使主窗在tray隐藏也算已显示。其在startup最后执行，覆盖了自检恢复、暂停提示或用户已做的操作反馈。此前仍为0.17身份时，版本条件提前返回，旧门禁没有触及这条真实分支。

## 正式反证先红

新增可正常收集 `tests/test_v018_new_platform_hint_review.py`，使用真实MainWindow与真实NoticeBar，窗口`show()`且断言isVisible，隔离profile、调度暂停；仅禁其它startup hooks，显式调用目标helper，以免测试准备动作前就被另一启动事件确认。

第一批6例 **6 failed／2.59s**，均是helper不应发布时实际返回True：

1. 可见窗口上真实“一键恢复”按钮。
2. 可见窗口刚出现“已添加3个链接”的临时操作反馈。
3. 一个当前恢复动作、一个后台held验证动作。
4. 主窗隐藏tray时不应发布/标记。
5. 待确认的继续队列动作与退出取消。
6. 实际可见模态窗口仍在处理操作。

未改成只在hidden fixture下断言空文本；前三例明确验证bar.isVisible，修后还等待多个retry tick再核对current/actions/held完全不变，点击恢复仍只调用恢复回调。

## 最小修复

- `mw_safety.py`：主窗隐藏、最小化、存在activeModalWidget，或NoticeBar有current/sticky/held_keys/action_labels时直接让位，不发布、不写once。
- 只创建一个`QTimer(self)`，singleShot，60秒后重试；重复调用不叠加timer，忙状态到期不会强行覆盖用户操作，未显示就留到以后空闲/下一次启动。
- 空闲且主窗真正可见时以12秒transient发布，key仍为`v018:new-platforms`，不生成永久sticky。发布后再次验证主窗可见、真实bar可见且current确为该文案，才写原`platforms/notified_v018`键；未实际展示的notify调用也不能提前确认。
- 仅内存`_new_platforms_shown`防止当前窗口因QSettings写失败重复刷；没有新增持久key。显示成功后停止retry；之后用户新反馈覆盖它，不再返场。
- `_exit_saved`使回调不再发布/写盘；`mw_tray._shutdown`原timer名单仅追加`_new_platforms_timer`，退出立即cancel。没有改变GC、通知优先级全局规则、损坏恢复或验证保持。

## 原一次提示测试的必要夹具修正

`tests/test_v018_g4_controls.py` 的新功能once测试原为SimpleNamespace，只记录notify调用，没有真实bar或可见窗口，无法证明用户实际看到。此单节点提升为真实可见MainWindow＋NoticeBar，仍严格断言Pinterest/niconico文案、点击“查看平台”→platforms页与niconico焦点、第二次不显示。仅把设置hook替换为记录页名，避免正式测试掉进真实SettingsDialog.exec；不是放宽旧恢复动作。

## 定向验证结果

- 初次新6例先红后，追加busy释放后自动显示；新7例＋提升后的G4 once节点：**8 passed／2.79s**。
- 新7例＋G4 controls全文件＋原12失败节点：**26 passed／8.54s**；包含曾180秒阻塞的真实原backup_tasks[visible]节点，保留其继续队列真实动作，正常结束、无45秒dump。
- 再追加最小化与notify未实际呈现两例，新正式用例共9例；最终同组合：**28 passed／9.59s**。
- 原12个节点全部保留：资料库garbage/page真实恢复2项、restored_auto_pause、notice_actions_survive、resume_on_start无sticky、无链接drop、torrent导入viewport/window2项、坏设置提示、订阅损坏/备份2项、tasks备份visible恢复。没有把任何旧断言改为history，也没有跳过动作。
- 新例覆盖隐藏→可见后实际呈现、同一parented timer、不叠加、busy多轮retry仍不覆盖、解除busy、modal结束、最小化→showNormal、notify no-op不写once、12秒transient可到期且不返sticky、shutdown立即timer inactive且不落once。
- 项目Ruff四个相关产品/测试文件通过；新helper与新增测试另按isolated E/F/W/B、120列通过。相关diffcheck通过。完整isolated扫描mw_tray/G4旧文件曾报告3条既有超长行，均在未改区域，未为此扩大改动；项目规则通过。

## 最终快照与交接

- `mw_safety.py` SHA256：`61c443c49f19d118407b43fb6afd6600e0ba4fb2b462ac726ec4ffb0887e0677`。
- `mw_tray.py` SHA256：`5011349b39f27b7293b69f71caf87d845b7719846405ba9090e6ecc808721ac6`。
- 仅上述两产品文件、新反证测试与原新功能once测试夹具变动；不触其它组文件或冻结格式。
- 已通知父代理可开始下一轮快照；本组不把28项定向当作全套通过，不重复完整门禁。剩余viewer实损由G1独立处理。
