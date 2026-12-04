# v0.19 主窗四流程整合（root）

状态：开发候选，尚未整体验收、冻结构建或发布。0.18 交付保持独立且不回写；0.19 的定向通过不能覆盖原性能未过项。所有执行使用临时三 profile、本机假站点及已有 venv；无真实用户数据、Cookie、Run 或平台访问。

## 主窗实现与真实行为

- `input_details.py` 仅显示 G1 的不可变 InputAnalysis/AdmissionReceipt，不重新分类、不读 Cookie、不访问文件或目录。分析与操作后回执分开显示；200 行呈现上限，来源说明最多 100 条。CSV/TXT 的 URL 数与问题记录数分开，不把未知总数显示成 0，不把入队显示成文件已保存。
- `input_experience.py` 连分析、回执和 pending 三信号；详情提供定位、移除、复制、显式解析。Esc 在当前主窗无模态时取消准备或折叠详情并回输入；Ctrl+Enter 仍走真实统一开始入口。自复制会更新剪贴板去重标记。
- 保存位置默认仅词法描述，显式检查复用 G2 单 controller；结果须匹配当前路径和代次。超时/错误仍标未知；本地卷容量不证明子目录存在或可写。修改位置走 SettingsDialog 成功保存后 hook，失败不漂移主窗或既有任务。
- 等待说明只读 scheduler 内存快照。批次 task_ids 通过 G3 dispatcher 在既有锁下发布的不可变 batch→IDs 缓存取得，GUI 不查库、不遍历 resident。显式本机复查只过期本地探测缓存，不清暂停、冷却或验证保持。
- 撤销只移除本次 `added` 且尚未开始的任务，scheduler 同锁检查对象身份和 intent；`requeued` 旧记录保留。取消使用真实 FnWorker 后台调用 scheduler 的身份/token 保护，不在 GUI 等待原生进程结束，晚回调不改变新回执。
- “打开本次结果”仅由真实 `_on_file_saved` 的 ok 事件启用，事件 token、当前回执、当前 scheduler 对象身份须同时匹配；没有新文件时不猜目录。文件批次另有接收详情入口。
- 关闭先标记 experience_closed，再关闭输入/路径 controller、取消 FnWorker 和移除事件过滤器，不 join。

## 持久格式的精确变化

`settings.json` 只新增可选字符串键 `onboarding_state`，合法值为空字符串（既有配置/未声明）、`pending`（真正缺失配置的新安装帮助）、`done`（已收起或成功开始）。未知值归空。旧版本按原有未知键忽略规则读取；回退保存可能丢失该帮助偏好，不影响任务或门禁。

`load_origin` 是 Settings 的非 dataclass 运行属性，不写 JSON。仅 durable 来源 `missing` 且非 reset_pending 时设置 pending；损坏、备份恢复、只读、已恢复任务/订阅/批次均不能冒称新安装。批次首次异步快照尚未到达时不显示新手帮助，同步已知 `_bulk_held` 优先。关闭帮助只保存偏好，保存失败还原内存偏好并给提示，本次继续收起。

任务持久结构、原账号身份、scheduler 等待格式不新增字段；`_input_intent_id` 是运行期动态属性，不持久化。G3 三辅助表精确 DDL 与有界来源政策单列在 `v019-receipts-g3.md`，不混入 settings 格式声明。

## 正式红绿与夹具纠正

独立 G2 九项交叉审查发现并由 root 最小修复：FnWorker stop 是 callable、关闭应用 worker.cancel；文件旧通知还须匹配 scheduler 当前对象；批次 DTO 使用 rejected 计数；已知 held/未知首快照不能显示首次帮助。独立最终 9P/2.44s，`Temp/og/v019-experience-review-green.log`，原失败日志保持。具体反证与覆盖边界见 G2 记录。

root 首次三模块整合为 19P/1F（`v019-root-full-input-01/workers/master-46700.jsonl`，session_finish=1/unconfigure，trace 空）。失败是 QUrl.toLocalFile 的 `/` 与 Windows Path 的 `\\` 字符串比较，实际文件/按钮/打开调用已走到；只把断言改为 Path 比较，没有改产品。单项真实全链随后 1P/2.72s（`v019-root-first-use-02.log`）。

另正式复现“撤回旧对象→同 ID 新接收→旧 queued changed 先递送”会把旧对象重新插入 task model：`v019-task-signal-identity-red.log`，1F/1.43s。`mw_tasks._on_task_changed` 由 ID 存在检查收紧为当前 dict 对象身份检查；没有改变调度身份或任务格式。

首快照测试原 100×QTest.qWait(10) 在 G3 合并矩阵有一次 1 秒未到（139P/1F），单项重跑通过不能证明根因修复。本轮改为实际 Qt 事件泵加 Python sleep 释放线程、5 秒失败上限；不把该夹具等待当性能指标，不伪造 snapshot。生产 dispatcher 首 tick 本就发布真实 summary，无绕过或定时猜新安装。

上述 root 三模块最终同轮 **21P/5.55s、actual exit 0**：`Temp/og/v019-root-full-input-02.log` 与同名目录 workers；覆盖首次 CtrlEnter→真实 admission→Pinterest loopback worker→完整预期文件→实际打开父目录；同对象再次 requeue 无新文件及旧文件通知不能启用按钮；真实 backend 撤销新增、保留旧 requeue；同 ID 对象替换旧通知；帮助损坏/备份/只读边界；设置保存失败路径不变；取消/关闭晚到与准确计数。

## 尚待验收与明确边界

- G1 旧输入回归 21F/406P 正逐项区分显式解析交互变化与真实缺陷（YT list 参数、坏 magnet 标签、选项 ABA），不能宣布旧回归通过。
- G3 已创建批次的中断、失败、预算问题可持久定位；在 `_create` 前文件完全无法打开的错误目前仅本次 file_results 人可读，不承诺重启还原该前置失败。本轮不为此隐式扩 DDL、不假造 hash/范围。
- 明暗/DPR1/1.5、1000x480 键盘和完整可达、旧 main12 精确边距，由 G2 独立实际截图测量；目前未通过。
- 尚无 0.19 全套同源门禁、实物 frozen helper、构建和交付证据；旧 0.18 性能限值仍如实保留。

## 第二轮接缝收束（04:48 JST）

安全显示正式反证 `v019-safe-display-red.log` 1F/0.53s：RLO/ZWSP/WORD JOINER 被原样渲染，可伪装扩展名。详情 Display/tooltip/accessible、来源说明与等待文本复用原 BF.display_name 标记隐藏字符；复制仍发原 DTO 原文。后三模块 22P/5.37s，G3 另在其文件详情真实复现同类显示问题并独立窄修，片段复制/修正编辑/导出/hash 不改。

模式切换正式反证 `v019-mode-actions-red.log` 1F/0.59s：编辑新输入后，旧收据的取消按钮与等待文字仍露出；切回收据还显示新分析摘要。现在摘要、旧收据操作和等待说明都与所选模式匹配；busy 期间切 tab 不能覆盖准备状态。receipt 的实际任务/token 范围没有改变。

G2 独立原版 15e 与新候选截图实看：状态栏首墨 x=2 逻辑像素，不到原 8px；添加 status_label 左内容边距 8 后差分像素首墨为 10。**这只覆盖 main-12 边距半项，未证明旧总结动作尾部可达，不能整项宣称关闭。**

1000x480 的第一批截图真实窗口为 1000x565，详情表 Tab 在各 cell 循环，80 步不能到编辑/移除/复制。关闭 table TabKeyNavigation 后按键离开表；简单压缩间距的 root-01 仍 545 高，保留失败。随后增加中央内容 QScrollArea，toolbar/status/notice 不随之滚动，恢复原间距；root-02/-03 虽达 480，但动态布局最小值尚未传播，190px 子视图仍被 83px panel 裁切，也保留，不能称视觉通过。

root-04 最终方案对主内容与输入 panel 的布局 SetMinAndMaxSize，详情按自然高固定有界 ≤190（仅帮助 ≤100），超出屏高由中央滚动承载；实看 PNG 为真实 1000x480，开始/路径/帮助与问题行可见，后续动作按键会滚动进入视口。

合跑揭出另外两个边界：

- 自动首快照会关闭用户主动重开的帮助。最初在“本次已点知道了”的夹具中没有复现（`v019-manual-help-red.log` 1P，这不是产品红）；正式回访配置 done/本次未 dismiss 真实反证 `v019-manual-help-formal-red.log` 1F/0.79s。新增用户点击的运行期 manual 标记，自动资格判定不能覆盖显式开/关；不新增持久键。
- 两层滚动中 Esc 返回输入焦点，但输入可视像素为空。四模块 root-full-input-05 为 27P/1F，保留正式反证。当前主窗 focusChanged 在下一事件轮检查仍为当前焦点，再按内部至外部滚动祖先 ensureWidgetVisible，避免折叠布局晚更新造成焦点在视口外。

root 四模块最终同轮 **28P/6.85s、exit 0**（`v019-root-full-input-06.log` 与 workers）。包含独立视觉边界 480 与 1280、Tab/ShiftTab、Esc真实像素、首墨差分；完整两主题/两DPI截图矩阵仍由 G2 顺序执行，尚不冒称完成。

BT 接缝也统一为 GUI 不探保存盘：G1 获授权增加 refresh_bt_spec(probe_root=True)，默认仍保留原 keeps_root 判定；MainWindow 在 GUI 线程传 False 保守保留已知 pinned root，实际 scheduler 线程仍传 True 执行原判定。BT 须知和文件选择保留；选择列表容量先显示未知，真实调度/worker 继续检查。该行为单列第四条新 pin，不暗塞原三声明、不改旧 reference/golden。

统一验收划分仅将新 first_use/path/receipt 实际 worker E2E 和 input_pins 加入 SERIAL_VALIDATION_MODULES，避免 functional 并发负载相互干扰；所有测试仍全选且待最终 collection 对账，不删用例。Ruff root 相关文件已通过。

## 统一回归前最后路径纠错与 functional-A 诊断轮

G1 收尾只读发现 BT-only 仍显示 s.out_dir，而实际 BT 使用 bt_root/pinned root。root 正式反证 `v019-bt-path-display-red.log` 1F/1.41s。现在被动 BT-only 只词法显示配置 BT 根并明确续传以实际任务为准；收到回执后根据真实 TaskSpec 显示实际根，多根列实际位置，打开/检查使用显示根，单 BT 修改入口去 BT 设置。切分析/收据与居民发布后更新，context 未变不重开 helper。五模块 **31P/18.54s、exit 0**（`v019-root-full-input-07.log`，保留4个既有QDrag弃用警告）。随后仅补 receipt wait 刷新时更新实际根上下文，进入完整门禁。

G2 原完整24图实际12顺序进程 exit0/19.1624s、0网络/worker，原117与当时130个新源码整段SHA未变，逐图 view_image 已核查。旧状态8图首墨2、新8图首墨10，当前问题8图尺寸/Tab/Esc/快捷键通过。证据 `v019-visual-g2.md` 和 `evidence/v019-visual-g2-summary.json`。该矩阵早于上述 BT 上下文补丁，精确归属其封存SHA，不能宣称由后续字节产生；BT专项补图另行安排。

functional-A 已从冻结源码启动 `tools/run_validation_phase.py --phase functional --workers 10 --deadline 1800`，目录 `Temp/og/v019-functional-a`。当前诊断轮检出旧夹具/新格式声明接缝及需要恢复的旧订阅提示，完整结果待实际退出；不在运行中修源码。

**冻结违例如实保留**：G2 在 UTC 2026-11-12T19:53:25.4972196Z 误将“产品冻结”理解为可改自有测试，追加 `tests/test_v019_experience_review.py` 一个真实后台摘除反证。当前SHA `58AD64FB475E3FD9C845013CC95C91B4952DFDAC12A93B1AB4C478FDA260C08A`；额外单节点 1F/1.17s（`v019-path-context-race-red.log`），证实路径 context membership/getitem 间真实 withdraw 会 KeyError。已立即停止全部写入与额外负载，未回滚掩盖。functional-A 的 source_changed 必须包含该测试，**此轮只能算诊断，不能算最终同源验收**。产品尚未修，待完整轮结束后用既有只读 snapshot DTO 窄修，再重跑最终门禁。BT补图同样暂停待明确恢复执行。

## functional-A 实际退出与精确修复

该诊断轮最终 **exit1/499.094s**，并非完整测试结束或 deadline 超时。10个worker collection同为 **6417 selected**；只按原始 report 派生 call=6278 passed/36 failed/6 skipped，setup6321 passed/62 skipped，34节点未开始、36节点未完成teardown。不要把派生数字写成 pytest 最终汇总或完整轮通过。

gw6 在 `test_v016_errata` 实际主题切换 `T.apply('dark')→theme.py:682 app.setStyleSheet` 留下180秒栈，随后 faulthandler exit=True 进入 Windows 退出悬挂；不能直接把180秒称确定死锁。核对 PID60364→28172→8476→64992→65412 的创建/命令归属后，taskkill60364返回“no running instance”，结束其redirector仍未使master完成；最后核对本轮master redirector64992树后结束本轮诊断进程。owned-worker-stop/owned-phase-stop及stdout保留，实际runner result timed_out=False、source_changed仅上述一测试、17依赖版本未变。后续 Win32 Python 进程清单为空；没有选择进程名去结束用户程序。原始与派生对账在 `Temp/og/v019-functional-a/diagnostic-summary.json`，两未完成worker不能冒称unconfigure/干净退出。

主要修复分工：G1精确迁移旧自动短链/回执/拒绝标签，并恢复遗漏的首次订阅提示、跨平台来源箭头和DONE“以前下过”；G3迁移真实后台文件接收/错误/hold批准，严格新增私有kw-only source_text/remaining_text，只在真实complete+意图与原全文仍匹配时消费，防不支持Sites的bulk入口丢unknown；G2定位主题累积生命周期，不降低旧14/13可见行数；root负责格式组合和旧夹具桥接。

root 路径竞态最小改用 `peek_wait_snapshot(...).tasks` 内的不可变 out_dir/platform，原真实后台摘除反证 **1P/0.76s**，没有用 get 默认值掩盖另一个字段不一致。

新增 `v019_settings_rules.py` 与固定 **15e686d** 的 `test_v019_settings_format.py`：完整 write 对象严格只多 `onboarding_state:''`；新旧双方读 legacy/unset/pending/done 时旧版只丢帮助偏好，当前保留合法值，load_origin不持久。负例拒绝缺键/非空默认/错误类型/未知新键/旧字段值与bool/int类型漂移/runtime key；field list只允许尾部精确追加。旧v016/v018断言仅剥离已验证的这一个键后继续调用**原规则**，其它键保留；旧registry实际源码mutant也先走同一投影再被原规则识别，避免仅因为新键就假阳性。旧refs/GOLDEN/MUTANTS/规则谓词和SETTINGS_FIELDS_V016字面量均不修改。

v014 fake补同形bridge并精确检查BT/YouTube文件信号、indexer仍只收YouTube；scheduler refresh夹具改为真实后台调用并捕获异常/有界join，旧所有pinned root/删数据后切新根断言不变。library迁移fake补成功设置hook并检查一次，不给产品加“没有hook就忽略”特判；retry旧签名只精确追加已声明 kw-only intent_id=None。root完整相关九模块 **363P/58.12s，exit0**（`v019-root-compat-final.log`），含旧实际源码mutants。

新preflight常驻曾使旧idle任务表少行，未降低14/13门槛：现在空analysis且not bulk、无receipt、无pending、帮助自身隐藏时收起整panel；真实输入、接收或帮助时显示。更多菜单增加真实“使用提示”入口可重开，避免隐藏内部按钮后失去入口。原旧两行数+独立四视觉+root输入组 **20P/3.22s**，真实菜单重开单项 **1P/0.84s**。

旧missing root测试按.19已声明接收后等待迁移：打开文件夹仍给原设置提示，显式Start不GUI探根、不多弹设置、收到added后生产异步gate保持QUEUED/root wait与0worker；真实pane说明可见。其旧17项整模块 **17P/3.02s**；fixture同样完整_shutdown/hide/delete/flush，保留原恢复/任务持久断言。

本节所有定向结果不合并冒称新完整轮。等待各组冻结、主题prefix与BT补图后再执行同源functional-B和串行门禁。

## 候选ba03661、functional-B诊断与最终划分

候选本地提交 `ba03661bd5fe29e4bb2575791a980adf8558baca` 保存前述89文件改动，未push/未发布。G1最后输入组133P54.57s、G3批次63P14.05s、新问题详情Tab正式1F0.77s→3行窄修→整模块17P3.45s；Tab/ShiftTab不改变含原TAB的编辑文本、不提交任务。新格式reader类型小反证经独立G3审核后改same_value，10P1.05s。各原始过程与SHA分别保留组文档。

functional-B 同源运行至最后纯像素模块后按诊断收口，实际 **exit1/977.734s、timed_out=False**；产品/测试/tools/HEAD及17依赖前后完全相同、source_changed=[]。6433 selected且十worker collection相同；原始report派生call6343P/3F/6skip、setup6352P/62skip。余三F为两处旧More菜单精确清单未追加“使用提示”，及日志抽屉被晚到首次帮助瞬时挤至90。最后纯像素组的dark setup/teardown每次44–52s，而实际像素call为毫秒，九个worker已退出；保留全部输出，在再次核对本轮owned PID/命令链后结束最后诊断树，没有提高1800秒整轮deadline。

**派生器口径更正**：v1 `never_started` 是“尚无setup报告”，不是严格“未进入setup”。A两者恰同为34；B为18个没有setup事件、另1个已进入setup但未报告，合19个无setup/teardown报告。旧JSON保留，新准确口径与每个未完成ID见两目录 `diagnostic-summary-v2.json`。没有将中断或缺失hooks写成正常完整通过。

生命周期独立5进程表明：plain Keys强引用形成可GC环，weak可立即析构；但真实主窗在所有后端停止后，无论current/weak仍保留1个C++窗体/227控件，只有deleteLater+flush阳性归零。因此**没有用weakref假装修复真实主窗积累**，产品未加该改动。原conftest明确为避免parentless运行QThread被GC导致qFatal而保留旧主窗；不能无证据全局销毁或改GC。

资源隔离采用更窄方案：只把原 `tests/visual/test_visual_theme.py` 的38个纯像素节点纳入既有SERIAL_VALIDATION_MODULES。原文件/参数/断言/skip/阈值均不变；不是产品速度修复，也不宣称旧测试窗体保留问题普遍解决。fresh独立进程完整原模块 **38P/1.12s、exit0**，说明当前图形结果不需要每次重polish此前的无关窗体；最终仍须在完整串行阶段复验实际前序环境。

日志的几何正式对照：fresh pending帮助最初hidden，打开即时135；下次events首次coach显示后瞬时90、稳定140。最小修采用 `max(closed_h+60, drawer.minimumSizeHint().height())` 的真实内容自然最小112，未把90硬加1、未放宽原严格断言；原12项布局整模块12P4.89s，230保存/重开保持。

独立截图进一步证实新外滚中日志虽有正确尺寸却不在视口。显式打开聚焦日志、Show/Resize时仅在仍focused/open/未关闭的下一轮滚入；先用ensureWidgetVisible仍只露29像素（焦点矩形），保留该有限绿证据。新增真实初始summary延迟→后台wake→queued bridge→自动coach的反证 **1F/3.64s**：29/93可见。最终使用日志底边映射到body的ensureVisible，不抢改焦点/关闭后的旧请求；相关21P11.20s。root复用同原生probe actualexit0/0.942s，`Temp/og/v019-logpane-visible-5120746579`，实际view_image看完整日志，104/104可见、焦点仍log、230恢复正确。

帮助独开时Esc原先未处理，正式1F2.56s；现在关闭帮助/详情并回到可见输入，popup/modal仍优先，准备中Esc仍只取消本次准备，不偷偷操作已运行任务。三十五相关项同轮35P13.38s；后增完整日志反证的21P如上，不混成同一轮。

最终collect-only三独立进程均exit0、finish/unconfigure完整、trace空；591个验证文件与17依赖前后不变。严格集合对账为 **6599 all = 6395 functional ∪ 204 timing**，交集/遗漏/重复均为空，38个像素节点全部且只在timing。完整ID及三原始日志SHA见 `evidence/v019-final-collection.json`，验证文件映射SHA `cbfaeb40ce3541560cdeb6f612b48751767126e922f6a2c5a9e99cc423cc346b`。这是收集与划分证明，尚不是6599项执行通过；下一步在该冻结文件集上执行functional-C与完整serial。

## functional-C 完整结果与单节点时序隔离

第二候选提交 `9e5081f7a338e2becb2f9c811ae7a9382ddbab4e` 后，functional-C 实际完整退出 **1/339.25s**，pytest原始汇总 **6326 passed / 1 failed / 62 skipped / 6 xfailed / 21 warnings，338.73s**；source_changed=[]、17依赖未变。没有中断本轮；最后仅原 `test_v018_repaste.py::test_typing_preview_is_delayed_and_coalesced` 在 QTest.qWait(220) 后 calls仍为空，150ms singleShot生产代码未改。其余旧/新语义检查完成，不把这轮exit1写成通过。

同一原节点、原220ms/原文件/原断言在fresh独立进程 **1P/0.96s**（`v019-debounce-isolated-01.log`）。独立G2只读确认它是原模块七项中唯一直接检查窄余量墙钟交付的节点；原150ms parented singleShot、每次textChanged重启、timeout读取最新方法均未改变。**尚不能确定那次空calls必然只由CPU调度造成**，不以单项重跑当根因修复。

验证资源划分只新增 `SERIAL_VALIDATION_NODEIDS` 的这一完整nodeID；同一布尔条件用于functional/timing互补选取，其余六项repaste语义仍留functional。没有移动整个模块、增加220/修改150或改断言，也没有动产品文件。完整serial若仍失败必须继续观测Timer事件/start/remainingTime/_exit_saved，不通过加时限择绿。

新三份collect原始全部正常退出，严格核对为 **6599 = 6394 functional ∪ 205 timing**，交空/无遗漏/重复；全量节点与上一份6599完全相同，仅这一ID由functional移入timing，原模块其余6项不变，38像素仍全部串行。591验证文件前后相同，较上一收集只差 `tests/conftest.py`，映射SHA `58196d0fac5e70e626756acccd3ee4e4b7a8fb1a4d96c32c314cdcaeaaaf66c8`。证据另存 `evidence/v019-final-collection2.json`，未覆盖上一清单。

接下来保存新候选，严格冻结同源执行functional-D与完整205项serial，不能用C的6326P加单项重跑拼成假完整绿色。


## 完整串行 A（失败保留，2026-11-13 JST）

候选3e16934完整205项串行测试正常退出1：193 passed、11 failed、1 skipped，635.296秒。并非发布通过。591验证文件、17依赖、HEAD前后一致；205项setup/teardown各一次，call事件与报告对账，session_finish/unconfigure完整，trace为空。原150/220ms防抖与38项像素全部通过。功能D尚未启动。

- 冻结期间三组仅只读诊断；串行结束并保存source-after后按owner解除定点修复。
- G1负责恢复全部候选已消费时清空分享文案、纯已排队重复的旧notice，mixed问题原文继续保留；先做轻量反例红绿。
- G3负责v016 bulk/upgrade测试助手：真实接收回执、精确数量、默认paused、实际点击继续、真实ready；保原限流/恢复/用户暂停断言。
- root负责v014降级断言仅以严格legacy_document(expected=空字符串)移除已声明帮助偏好，原17个bt/yt丢失及旧键断言保留；G3同样迁移v016具体位置。
- G2只审查/修复Temp验收脚本：明确skip/xfail节点、call事件、worker/PID，冻结helper失败证据和本地卷拒绝原因。
- 完整原始证据：Temp/og/v019-timing-final-a；派生摘要docs/progress/evidence/v019-timing-a-diagnostic.json，未覆盖A/B/C功能失败。
- BT t1/t2实际任务/须知/身份通过，失败分别是分享空壳文字残留和缺纯重复提示，属产品行为回归。
- bulk M1即时清框断言、M2/M3等待启动、M4暂停按钮失败；真实默认paused与旧助手未表达继续意图吻合，修订需真实操作证明，不能仅延迟清框。
- v016升级U2导入后paused导致原30秒失败，后两个U3为同一先前阶段失败级联；U1和v014 U2精确key集合未计已声明onboarding_state。
- 190余项通过不替代完整门禁；本轮结果明确标记failed，后续必须重新冻结完整serial与functional。
- 完成上述反证、修复、定向端到端和独立审查。
- 重新精确收集所有节点并执行同源完整串行与功能门禁，再做clean archive/full+lite/frozen helper。
- 0.19仍未发布；0.20仅规划，最终目标0.30保持active。


## BT输入红绿与新受理race（尚未全部修复）

G1两真实主窗BT反例先2 failed/1.09秒，窄修后2 passed/1.00秒；五类mixed问题原文/位置保留和严格旧pin等定向135 passed/46.56秒。新审查发现初查后另一来源抢入任务时，旧try_add仅返回None导致回执缺ID，异页面可能误清；两真实GUI反例已写但尚未执行，原子API尚未实现，不能称已修。G3正独占Qt跑bulk/upgrade端到端，其间产品源码保持一致。

- 全消费清框仅source=input候选非空且每项实际consumed并有source range；任一拒绝、未决、选项不足、同账号别页、取消选择仍按原URL spans删已接收项并保留问题和原分享文字。
- count/probs均零且有already_queued时恢复原重复skip提示，不读Cookie、不增须知、不改旧intent或偏好。
- 确认新的纯值TaskAdmission(created, task_id, url)与Scheduler.admit方案：锁内返回真实created/existing ID/URL快照，旧try_add保持原签名/TaskState或None/回调时机。GUI以锁内URL区分同页和别页，不在try_add失败后另查冒充同一观察。当前仍仅设计。
- G1准备cookie_spec生产调用点注入真实sched.add的同页/异页反例；待G3释放时段先红，再G2实现scheduler、G1接GUI。
- Temp验收脚本完成独立审查修补：精确skip/xfail及摘要、setup/call/teardown事件、进程PID/worker身份；serial deselected精确按全节点减所选节点，而不是误要求零。冻结helper所有失败保存原始记录，volume未知理由限实际backend原因。
- BT原始红绿与135项日志/零漂移scope证据见Temp/og/v019-bt-input-*；summary SHA256 f427628836b64dca27456afa70c4e5415ea9ca3a0e1c3337f6a3974d2a2431ee。原rules/oracles/4实际mutants均保留。
- G2只做Temp脚本AST和纯旧证据解析：C仍baseline_failed(1F6326P62skip6xf)，serial A仍baseline_failed(11F193P1skip6394 deselected)，没有重分类成通过。verifier SHA256 3ad6c7f05943f36cea237330112bf7f2b309aabf7e549659eee5fbed3e661510，helper SHA256 0b3e46cd3d93582f829297d8d90815242c0c1fdb4a06457f0125ab4f0676e12e。
- 新增完整collection launcher仅AST解析准备，未执行。当前没有完整绿门禁、0.19包或发布。
- 完成G3两个模块；后续测试/源码修改时段明确交接，禁止同时Qt与正在运行worker期间改产品源码。
- 两race先红，原子API实现、GUI接入、并发/旧接口/严格pin复查及文档。
- 所有修复冻结后重新收集精确互补节点、同源完整serial与functional，clean archive/full+lite/冻结helper与发布断点；0.20仍仅规划，最终0.30目标active。


## DONE复用与提交竞态（API已定向验证，完整门禁待重跑）

原子admit接GUI后两真实race2 passed/0.89秒，相关137 passed/44.57秒；独立审查随即发现DONE历史分支仍走旧retry。新增same/other两真实GUI反例2 failed/0.99秒，首断言明确旧DONE变QUEUED与winner两活动对象，不靠Cookie或偏好stub提前失败。新增readmit_done及受保护副本刷新，API最终四文件121 passed/0.94秒；GUI正在接入，完整门禁未重跑。

- TaskAdmission同页返回真实winner ID；异页busy保留原文，已有owner不会被本次撤销/取消夺权；137项测试7文件前后scope一致。随后仅测试helper参数win改window解决F811，alpha-normalized AST一致，未冒称该后改字节已跑137。
- 新增DoneReadmission(requeued/existing/stale)与readmit_done：锁内查实际active owner及DONE对象/URL，同ID复用和队尾调整；refresh副本在锁外，保TaskState和TaskSpec原对象身份。旧retry默认返回/序列化/通知不改。
- 预约和_refreshing同锁建立防提前启动；对象/spec/id/liveURL/intent/attempt epoch/membership episode/预约同时校验。_attempt_epoch只在运行期推进，不写tasks JSON。
- 提交前失效丢副本且原文保留；最终提交、历史结果快照和释放hold同锁。提交后发生取消或移除可抑制旧通知/wake，不能把已受理requeued事实改成stale。
- G1正在接DONE分支、实际forget候选产生stale的GUI反证，尚未声明完成；G3只读审计新API与bulk卸载/暂停交互，不运行测试或改文件。
- 此前bulk完整6 passed/66.25秒、v016 upgrade完整5 passed/37.19秒；两scope和各轮产品字节/依赖/HEAD一致，bulk仅允许新增未执行flow测试造成test文件delta。证据Temp/og/v019-g3-v016-recheck-1；不是最终readmit源码的完整通过证据。
- DONE原缺API纯测试23 failed/1 passed/8.74秒，不冒充GUI根因。root交叉审查commit/membership三项精确Event反例3 failed/0.44秒，liveURL反例1 failed/0.40秒，修后最终四文件121 passed/0.94秒；raw Temp/og/v019-done-readmission-*分开保留。
- 最终API测试为32个新DONE节点加此前89节点；最终保存posthash，不能冒称有未保存的完整before/after零漂移证据。scheduler SHA256 AB00F2E62231B54083C65567D8C0C70B79DE5752B9AA05CEB50AE4DD650939FB；新DONE测试 D672C907F63055EDD800A0462C37CE53AEBF6E47C8916E0C997F8E3FDEBB1935。
- G2曾消息误写230项旧scheduler已过，已明确纠正为不存在此轮；没有相应命令/日志/证据，禁止纳入通过统计。实际最终只有上述121项，89为更早独立轮。
- 完成GUI DONE两race+实际stale与轻量严格pin、独立只读审查、静态检查后再冻结源码。
- 重新精确收集所有旧节点和新增节点、不重不漏，同源完整serial与functional；此前失败记录永久保留失败状态。
- 0.19 clean archive/full+lite/真实冻结helper/本地发布断点仍未做，README维持已交付0.18。0.20仅规划，最终目标0.30继续active。


## 139P1F与旧链接规则组合边界（未完整通过）

DONE GUI三项3 passed/1.03秒（真实stale adapter先1 failed/0.84秒），相关矩阵最终139 passed/1 failed/55.08秒；失败为旧v018 route pin对新harvest组合的拒绝，不能称140通过。G2补非法detached id/url后留QUEUED却报stale的缺口，正式2 failed/0.45秒→四文件123 passed/0.98秒。G1/G3独立确认router提取自15e未变、旧helper在无效磁力恢复递归时漏原old整行generic bare；正构建严格外层组合适配，旧规则不改。

- 非法clone若live仍current，丢整个副本的非法identity及outdir/Cookie/options，保live原身份与合法已准备options，锁外日志，按实际受理返回requeued；live已失效仍返回stale不改他人状态。scheduler SHA256 53F37752151649DAF552076FD7580D2339C10B177110048DBBA6AC2133455CE2；DONE测试34项SHA58E4FA31F8769B8AF40F087FA6CBD8208312049F1EBBC0CA2D78FCA24C151B84。
- G3只读确认新readmit与bulk的claim/hold/forget/settle/unload/pause-resume守卫链未见新阻塞；实际BulkDispatcher并发集成未跑，不能冒称实物反证。
- routes失败原文本含整行www.flickr.com/photos/someone/、magnet:?dn=no-hash与中文逗号后photo.jpg、重复bare。旧old顺序photo/flickr，新为源序flickr/photo。旧oracle invalid恢复后ref_links只扫描http(s)，漏old已证的bare，然后把Flickr当未声明extras拒绝；这是提取行为已存在的规则组合缺口，尚待冻结15e实物见证。
- 新组合只允许restored每个frozen-ref URL独立整行，补项来自old且original/restored均同一完整物理bare行并符合旧fallback形状；old任一未解释项(含合法magnet)拒。aug按严格整行最早位置排序，先精确new==unique aug再AND原rule，堵原unchanged捷径接受倒序。嵌套/glued/trim无整行证据保守拒。
- G1独占测试/新helper与自有tests，旧refs/golden/MUTANTS/原helper/router字节禁止改变；仅原旧rule拒绝后精确外层组合，不删harvest，不改seed，不接受任意与当前产品相同。
- DONE GUI独立只读审查通过当前接线，stale真实forget后调用原API而非fake DTO；保原输入/偏好/IDs/对象守卫。
- 139P1F raw Temp/og/v019-done-readmission-green-focused.log；非法clone2F/123P raw Temp/og/v019-done-invalid-clone-red.log及-final.log，原121与后123分开保留。
- 当前全部修改Python的Ruff曾通过；新增legacy组合尚在实施，完成后需重新静态与定向收口。
- 原失败case及严格反例、冻结15e==current提取见证、新组合独立审查与所有受影响旧route pins。
- 重新收集精确所有节点，不重不漏；同源完整serial/functional、clean archive/full+lite/真实冻结helper仍待完成，0.19不发布。
- 新源码节点总数将随新增防御/组合反证变化，先前静态预期6660仅对应此前61新增，不能套用最终collection。0.20仍规划，0.30目标active。


## 定向收口166P与完整候选冻结准备

修复与独立审查收口，最终真实166 passed/50.93秒、exit0，14范围源码前后相同，setup/call/teardown各166P、finish0/unconfigure、trace空。原140轻量矩阵、helper24与旧v14/v16 route2同轮通过，覆盖最新53f scheduler。全部组停止写入与Qt/pytest，root将commit后独立重收集与完整serial/functional。0.19仍未发布。

- 更正事件0043中据截断repr误记的实际旧输出：同TEXT在a1f8978实际只返回[FLICKR]（无效magnet吞PHOTO），15e与current均[FLICKR,PHOTO]；[PHOTO,FLICKR]只属参数化合成边界，不能当真实旧记录。旧事件原文保留，实际见证JSON已入仓。
- 新v019_legacy_links只对invalid恢复+严格整行refURL/old已证generic bare组合提供精确列表适配；原项未解释、嵌套/粘连/额外合法magnet、丢增重排改全部拒绝。三个旧pin调用点只在原规则拒绝后使用此严格外层组合，原引用/规则/探针/MUTANTS不改。
- 独立G3只读审核该helper及三个调用点通过；root核8个原oracle/ref/probe文件raw SHA与3e串行baseline完全一致，MUTANTS与old_tree AST锚点同；产品router提取函数及registry与15e静态同，实际归档版本见证已取得。
- G1首次新组合24P1F的F为新见证夹具误以参考子函数为完整旧入口，后改为直接归档a1/15e extractor；随后24P1.03与最终166P分开保留，未删除原失败。
- root13个修改Python文件Ruff全部通过。当前新增节点期望87：flow12、admission17、done34、legacy helper24；预期6686=6481functional+205serial。63个常规新增由AST对账，24helper从实际166 collection与源码7函数参数数目交叉核对，尚不等同执行完整6686。
- 原始日志Temp/og/v019-input-composition-final.log；事件master-24272 SHA27e2332c7f77a83146c66f7809a9c4312c49af3f94d5f3e43d62b4b02884824d；完整汇总SHAde59f7f079c6470260ac175494ac8c82ce9ba06f98faa9f454432e2400b3a908，repo副本docs/progress/evidence/v019-targeted-final-g1.json。
- 真实旧/新见证repo副本v019-released-router-witness.json；原参考a1f8978未换，发布参考15e仅作已发布提取行为见证。
- G2最后123P/.98s为独立纯API轮，不能与166拼成所谓289项同轮；G3早前6P+5P也各有独立记录。此前完整C功能和A串行失败永久保留failed。
- commit并冻结全部产品/测试/tools/HEAD；三进程独立collect all/functional/timing核对旧6599全保留与87新增、无漏无重、源码依赖同。
- 先完整serial B，再完整functional D；root独占执行，无额外Qt/pytest/构建，验证器按raw事件/允许skip与6个既有xfail/进程身份对账。
- 完整门禁实际通过后再文档发布冻结、clean archive/full+lite/native+GUI/frozen smoke/真实path helper，0.19发布断点后再启动0.20。0.18已公开性能限制不因功能通过而消失；最终0.30目标active。


## 串行B完整通过与窗口版helper管道修复

候选3f0完整205项串行B正常exit0：204 passed、1 skipped、6481 deselected，566.672秒。595验证文件、17依赖、HEAD与Map前后一致，全部事件/进程/trace严格对账。独立只读打包入口审查发现stdin被windowed恢复为BufferedReader却取.buffer，串行结束后真实pipe反例1 failed/0.56秒；仅helper读取两行修复，最终相关44 passed/2.44秒。新候选要重新执行完整功能与串行，B不能借作新字节通过。

- __main__._ensure_stdio的旧标准流契约保持：stdin open(fd0,rb)返回BufferedReader，旧worker_proc.read_spec用os.read。只在path_preview_worker以getattr(stdin,buffer,stdin)兼容原文本wrapper或已重开二进制流，MAX_WIRE_BYTES+1/DTO/早期入口/audit不变。
- 新增3真实隔离pipe反例valid_unc/oversized/bool_generation；child保活原六streams防fd被GC关闭，再把sys streams与__streams__设None，经真实__main__.main重开，检查BufferedReader无buffer、协议/identity、禁加载Qt/settings/Cookie/引擎/网络/额外写盘。
- red valid PID61764/原handle752正常exit2/stdout0；非法输入先2P/.64秒仍exit2。修后valid PID39540/原handle812 exit0/478字节协议，两个非法仍exit2/空stdout；5秒原句柄界限内全正常退出。stderr唯一OG_PATH_STDIO审计行由测试wrapper输出并严格解析，真实helper没有新增日志。
- 原44项包含整path_preview与旧contracts_v014 source/frozen-stdio longworker、read_spec实pipe和line/control相关节点；__main__/worker_proc原字节未改。此为source windowed模拟，实际full/lite EXE协议仍未执行，不能冒称frozen验收。
- 完整串行B原始Temp/og/v019-timing-final-b；严格派生repo evidence/v019-timing-b-complete-3f0.json，Map b0e62250f7111fc5c553c59dbfeea925f28debd9b3edae1b11bc0097b23db241；源3f0仅此轮全串行已通过，功能D尚未跑。
- stdio原始日志Temp/og/v019-helper-stdio-red-01.log、-reject-before-01.log、-green-01.log及同名目录逐case events/stdout/stderr/source-before-after；6文件scope各轮前后同，wrapper无forbidden attempts/imports。
- 新helper SHA C6B42C8D3335CBA0D3D0F331B72754ABFC04CDA50D02EEA93DA6A529BEB27A48；新test SHA9EDA4679D6B46ABF0543F61A0F5EF68C68681092F6A56621C9828931617C4323；Ruff/diffcheck通过。
- root全snapshot确认B之后唯一验证文件差异是helper和其test，共595文件/17依赖，新增精确3节点已AST核对；预期6689=6484功能+205串行，实际三进程collection待commit后执行。
- commit新候选后全冻结，重收集all/functional/timing核旧6686全保留与3新增；先完整functional D，再完整serial C，同一新HEAD/595文件Map且全部raw事件核对。
- 新源码门禁通过后clean archive/full+lite/native/GUI/frozen smoke与两真实EXE helper协议；0.19仍未发布，README维持已交付0.18。
- 0.18已公开性能限制仍保留，0.20仅规划，最终0.30目标active。


## 功能D实际1F与受控诊断结束，精确上下文隔离

0348候选功能D被root受控结束，607.625秒、exit1、timed_out=False（人工诊断结束，非完整pytest通过）。10worker各收集6484相同节点；worker call6345P/6既有xf-skip/1真实F，setup62skip；8个worker unconfigure其中7个exit0、gw7 exit1，另2个及master未正常完成。70项无setup event、72项无teardown report。595源/17依赖/HEAD前后一致。不能把局部或独立重跑拼为完整绿。

- 完整原始事件汇总发现此前尾部日志漏报的真实F：test_v018_new_platform_hint_review隐藏窗口[minimized]，showNormal后原QTest.qWait(60)通知尚未可见；failed report完整保留。不是声称没有断言失败，也不能肯定仅CPU/OS导致。
- 另两个绘制/主题模块在保留旧主窗的worker中仍推进，但setup/teardown达到38–50秒，绘制call约0.03秒；main_delegates77仅10call时剩67，theme10仅2call。未见timeout trace，不称死锁；没有延1800deadline或改任何绘制阈值。
- root先核对独占D链runner51768→pytest redirector58160→master18816，原创建时间及OpenProcess句柄620均核实；只taskkill该自建58160树，原句柄退出1，runner正常保存source-after/result。完整before/after及native stop日志在D目录；未按进程名全杀。
- 原样87项在新独立进程完整通过：87P7.56秒（外层7.859秒）、exit0，全部阶段/finish/unconfigure、trace空、595源码和依赖无变，支持上下文隔离；包含少量内存MainWindow与原200次绘制平均<5ms断言，不能说全部纯无窗像素或已过原1msGUI预算。
- 原tray/minimized两项原样独立2P1.10秒（外层1.391）、exit0，60ms/fixture10ms不变；不抹D原F。仅迁移此2node family，模块其它语义测试留functional，未按同文件一锅搬走。
- tests/conftest.py唯一验证文件差异：完整test_main_delegates77+test_theme10归serial，再加原恢复family2精准节点；原38pixel与单220ms repaste安排保留。总6689节点无新增/删除，预期functional6395、timing294；必须重collect实证，产品/绘制fixture/断言/像素oracle均未改。
- D raw Temp/og/v019-functional-d，owned-phase-stop-before.json/owned-phase-stop.json/owned-phase-stop.raw.log；verified-diagnostic-v2.json修正完整失败计数与8worker退出状态，旧v1留存。repo副本evidence/v019-functional-d-diagnostic-v2.json。
- 独立原87证据Temp/og/v019-render-isolated-87，原2证据v019-hint-restore-isolated-2；root逐项setup/call/teardown计数87与2、全部passed、正常session/unconfigure与空trace已核。
- G2只读确认两模块主目标主题/绘制及87精确原节点、恢复family2窄时序；未运行/改源。root只改分类器且Ruff通过，595其余文件与17依赖同D前。
- commit分类与诊断断点，全冻结；新三进程collect证明all6689原样、恰89节点F→T、无漏无重，F6395/T294。
- 新同源完整functional E与完整serial C，原始Node集合/允许skip+6xfail/每个worker正常退出/完整源Map均严格核对；独立87+2不能代替完整294串行。
- 若原60ms在完整serial仍失败，保原时限用事件QPC/窗口状态/timer/notice/ack取证；不得延qWait掩盖。
- 0.19仍未发布，原.18性能限制未清。实际full/lite frozen helper及构建验收仍待完成；.20只规划，最终.30目标active。


## 功能E完整失败与精确前序键盘残留定位

00ba候选功能E正常完整结束：6326P、1F、62skip、6既有xfail，6395项，pytest367.56秒、runner367.984秒、exit1。唯一失败为旧订阅测试更新所选行未新增任务。E没有记录修饰键；随后一次226项精确前序回放在原代码上再现同一失败，并直接观测到收据键盘测试从0留下Shift且跨模块持续到目标。

- E为完整失败，10worker各收集6395相同节点并正常生命周期，595源/17依赖/HEAD/Map前后一致；没有把此前串行B或独立小轮拼作当前完整通过。
- 226回放collection与call顺序均精确等于E失败worker前序；221P、1F、4xf，210.17秒、exit1，226项setup/teardown完整、trace空、5个订阅与scheduler相关源码前后同。
- 真实observer非键盘注入：receipt键盘node call前modifiers0、后33554432(Shift)；目标cancel后两任务均CANCELED且无active/bulk owner，selectRow前后空selection/空keys、按钮False，行可见、signals未blocked、非read_only。仅all_=True的一次_update，没有所选更新回调。
- 受控CtrlShift反例及无修饰键对照分别保存，前者只能证明机制；原E未记录modifiers，不能声称拥有E时刻的直接观测。精确同序回放才提供producer与consumer完整链。
- 产品与旧订阅测试保持原字节；授权G1只修receipt测试的finally按键释放，保原8Tab+8ShiftBacktab/焦点/原文/零提交断言，不延等待、不改consumer flags、不把语义测试搬串行。永久review保真实取消后新增ID与manual/not-new语义，故意红仅留Temp证据。
- E原始Temp/og/v019-functional-e，严格派生verified-complete-failed.json；Map a4310ea09aac51237d56616592e5ad31f6be7d1511b0bac8176d95aaa89e9f7c，完整失败保留。
- 回放Temp/og/v019-sub-prefix-once/raw.log、observation.jsonl、evidence/master-51940.jsonl及verified-reproduction.json；proof SHA256 3971f62fffedc627f007f7a3bb292be755c34e9a977bc16f732461017e84576d。
- G1独占Qt/pytest取证，G2独立纯解析核对；此事件只记录修复前事实，不预先宣告清理修复已通过。
- producer清理后一次6项顺序验证并观察modifier归零；原subscription test和产品维持原字节，独立静态审查。
- 新候选commit冻结后重collect全节点与唯一新增review，完整功能F及完整串行C同源执行；通过后才clean archive、full/lite构建、native/GUI/frozen smoke与真实helper协议。
- 0.19尚未发布；0.18已披露性能限制仍在，0.20仅规划，用户要求最终自动推进0.30的目标active。


## 收据键盘producer清理与原订阅语义通过

仅收据键盘测试finally在活QWindow释放Shift并验证NoModifier；原8Tab+8ShiftBacktab与焦点、文本、零提交断言完整保留。producer→原订阅4项→新增review共6P/1.76秒，12个call边界modifier均0，原目标真实选中1行并调用所选更新、新增1个manual且不标新的任务。

- 原订阅测试逐字未动，SHA CC51B105C82CF308D38DA67E90BA8538E6E5CE047A5CC3FF78D31B7352D34E0B；产品未作此次修复。仅producer测试清理全局Qt键状态，无任意等待或consumer selection flags替换。
- finally保留原reject/wait_orphans，新增modifier断言只在原body无异常时执行，避免覆盖原业务断言；root AST对比证明原try body完全相同。
- 永久review仅1个新增节点，检查真实cancel、active/bulk owner为空、选中及按钮状态、真实callback(1,0)、新ID/manual/not-new，附有限观察JSON。故意CtrlShift红测试原字节存Temp作为诊断，不进入永久全套。
- Temp/og/v019-sub-update-cleanup-green.log及同名-evidence，6项setup/call/teardown全passed、session_finish0/unconfigure、trace空；root纯解析原始observer验证modifier归零及两次_update。
- repo evidence/v019-producer-cleanup-targeted.json记录节点、原日志与事件SHA和范围限制。此6项不等同226重跑或整体通过；原E和226失败均永久保留。
- 独立只读审查、Ruff/diff检查、commit冻结后，三个独立collect进程验证6689旧节点保留+1新增，timing294不变，预期all6690/functional6396。
- 完整functional F与timing C同HEAD/源Map/依赖执行并核原skip/6xfail及每case生命周期。通过后实际clean archive/full+lite/native/GUI/frozen smoke/真实helper协议，才建0.19发布断点。
- 0.19仍未发布，0.18既有性能限制未宣告解决，0.20尚未实施，最终0.30目标active。

### 最终候选清理审查

G2只读审查另指出两个异常清理边界，root已收窄修正：仅当producer body本身失败时抑制新增keyRelease异常，保留原异常；新review的诊断写入置于独立try/finally，写入失败也关闭dialog并处理退出事件。原wait_orphans清理习惯未扩大修改。原producer业务try body与旧订阅测试仍保持原样，产品无差异。

最终字节再次执行相同6项顺序：6P/1.76秒、runner2.172秒、exit0，596验证文件、17依赖及HEAD前后相同。原始证据Temp/og/v019-sub-cleanup-final（完整source-before/after、workers生命周期及pytest.log），repo派生evidence/v019-producer-cleanup-final-result.json。此轮没有observer注入；此前12边界归零属于上一最小清理版本的直接观察，本轮producer自身继续断言NoModifier。Ruff两文件与diffcheck通过。下面进行commit冻结、精确新增1node收集与完整F/C门禁。


## 完整功能F通过，串行C进行中

206055a候选完整functional F正常exit0：6328P、62skip、6既有xfail，6396项，pytest456.50秒/runner456.984秒。10worker及master生命周期、每项setup/call/teardown、原skip/xfail节点、空trace及596文件/17依赖前后同均独立解析核实。同一HEAD已启动294项串行C，尚未得到其最终结果。

- 三个独立collect进程实证6690=6396 functional+294 timing，集合互补无漏无重；6689旧节点全保留，仅新增订阅真实取消/更新review，原串行294节点未改。
- 本轮Qt全局换肤在最后worker中较慢但持续推进，完整F自然退出；没有扩大180秒case或1800秒phase上限，没有改断言/重分类/中止后拼通过。后续可调查具体fixture资源留存，不能把静态机制猜测称已解决。
- 为持续保存断点，root仅追加docs/progress事件、证据及交接；验证源码omnigrab/tests/tools与构建配置/依赖及HEAD继续冻结，不在串行运行中commit。
- Temp/og/v019-collection-final6/verified.json；HEAD206055a7d8646e027528e40185af1aa00752cc9d，源Map857d9d7f19432686e7cad24dfd80b304942cab52c3b3ba0603740aed90b4f71a，596验证文件/17锁定依赖。
- Temp/og/v019-functional-f/verified-complete.json SHA256 f629d35c0833731d460567a4a66cd0ae1d55cd11137e8e7012c6a690df3b1508；repo副本evidence/v019-functional-f-complete-206055a.json。此前A-E诊断/失败保留，不覆盖。
- 串行C原始目录Temp/og/v019-timing-final-c，runner使用-n0，保持原测试/断言/像素/等待参数，root独占Qt/pytest，无并行构建或探针。
- 等待完整serial C并与functional F同源严格联合验证；若失败保存原始失败再定位，不提前称6690全过。
- 源完整门禁通过后docs发布准备、干净archive/full+lite构建/native+GUI/原17 frozen smoke/两实际EXE helper协议，才建0.19本地发布断点。
- 0.19尚未发布，0.18既有性能限制与6个模型known xfail未宣告解决；0.20仅规划，最终0.30目标active。


## 同源完整门禁通过与源码发布准备

206055a候选完整功能F 6328 passed, 62 skipped, 6 xfailed, 20 warnings in 456.50s (0:07:36)；完整串行C 293 passed, 1 skipped, 6396 deselected, 4 warnings in 824.75s (0:13:44)。两轮正常exit0，同一596文件/17依赖/HEAD/源Map，联合验证6690节点互补无漏无重，原63skip与6known xfail精确保持。此为源码门禁通过，尚非打包交付结论。

- root仅追加交接/证据及README/0.19笔记，源码功能事实已完成，包是否交付以归档后产生的清单为准；所有验证与构建源文件不变。
- 保留旧A-E失败/诊断与B串行旧源通过的独立事实，不拼轮、不抹失败。原skip/xfail及断言不放宽；新修键盘测试清理不改产品或旧订阅test。
- 只读规划0.20固定scope/真实受理/批次停止、0.21结果定位及三旧磁盘episode、0.22订阅逐项结果/写失败恢复，0.25扫描墙与旧吞吐限制，已存独立规划文档；均未实施，不算0.19成果。
- 外部源码审计工具参数化后经G2独立静态审查补齐完整门禁map锚定、输入raw冻结、安全输出与异常边界；V1/V2均保留，准备使用V3。AST准备不等于实际archive审计通过。
- 严格联合派生Temp/og/v019-complete-frozen-206055a.json SHA256 b65a25d86ec4c3b336147f9ebe9111a22040acea9426bf31f9a06e8876f9e378；repo同名evidence副本含每phase、baseline、原始文件SHA与限制。
- 最终源Map 857d9d7f19432686e7cad24dfd80b304942cab52c3b3ba0603740aed90b4f71a；完整raw为v019-functional-f与v019-timing-final-c，collection-final6三个独立进程6690=6396+294。
- 旧6xfail仍有真实未解决行为，不能从功能通过推导全性能/全模型通过。真实账号、平台在线请求、用户数据与Run实验均未参与。
- 文档提交后证明596源Map仍同，干净Git archive逐文件/真实Git blob+EOL独立审计，然后full/lite顺序SkipDependencies构建。
- 实际两变体native/GUI、原17 frozen smoke及新helper继承pipe协议；保存所有源/依赖/产品前后hash和临时profile边界。失败先记录修复，不先打发布标签。
- 通过后本地v0.19.0标签/源码和包清单/校验/bundle形成断点，不推送、不替换日常旧安装；再启动0.20实质流程，持续自动推进最终0.30。


## 干净源码独立核对与双变体构建启动

源码提交2eed80a相对完整门禁206055a仅13个文档/证据文件变化。干净Git archive共1048文件，经独立真实cat-file body、完整集合、Git属性及EOL/BOM审计通过；596验证文件仍对应原冻结map，原始字节与归档差异仅允许的行尾转换。已启动既有venv下full→lite顺序构建，SkipDependencies，无构建结论或发布标签。

- 独立审计V3真实执行exit0/7.359秒；537 Python及1spec仅AST解析，未导入产品或运行额外测试。原6个EOL/BOM负例与新增8个参数边界向量均实际通过，不再只是静态准备。
- 1042归档文件与Git blob精确相同，6个按明确eol=crlf展开；相对工作树912精确、135仅CRLF→LF、1仅声明的LF→CRLF。136 raw不同没有被冒称逐字节完全相同，没有Unicode/BOM/内容宽松归一化。
- 审计以可信联合门禁summary原始SHA锚定完整snapshot计数/head/map及两phase各自map，逐596验证文件检查实际工作树rawSHA及archive EOL关系；输入证据末尾逐字节不变，输出在源树外。
- 构建源为Temp/og/v019-clean-2eed80a-a/src，输出v019-build-2eed80a-a，继续采用原1800秒双变体总预算与临时三配置，root独占构建。
- 源ZIP SHA256 1a2e0c70f8eeddbdc51d6803572d4658e27a2499aa94f1c0b7f2a6141d36bd2b；manifest SHA256 14a1ed32edc4c2e3e620d23af99094e3012d7c959f7763752f33d65cf5cd76a4，完整manifest与ZIP在v019-clean-2eed80a-a。
- 独立审计Temp/og/v019-clean-source-independent-2eed.json SHA256 169d1688af686b3210db1590e13e402faf778a3a2dcefce3bcd4f63bf7f9c64f；repo evidence同名副本。审计脚本V3 SHA19966bec65da7d07e1812d6d2d3002a9493f9eb269171457a54405e02d1c6103，经G2只读复核。
- 完整门禁仍为206055a：F6328P62skip6xf、C293P1skip，联合summary SHAb65a25d86ec4c3b336147f9ebe9111a22040acea9426bf31f9a06e8876f9e378；文档提交没有借用不同产品字节。
- 等实际full/lite构建完成并核source/deps/product manifest；失败原始日志保留。
- 两变体native+GUI、原17 frozen smoke、新helper真实继承pipe协议，全部在临时配置与loopback；源windowed模拟不代替真实EXE结果。
- 实际验收通过后才本地tag/交付清单/校验/bundle，不推送、不替换用户旧程序；随后0.20实作并持续至0.30。0.18性能/6known模型限制仍未宣称解决。


## 0.19本地交付完成

0.19源码标签v0.19.0指向2eed80a；full/lite从同一已审计干净归档构建，分别55.421/42.797秒exit0。实际native自检/BT64MiB/JS探针、离屏GUI启停正常，原17 frozen smoke为16P/1原联网skip（12.02秒），两实际EXE helper十种协议检查全部通过。发行ZIP与构建/current目录逐文件对应，七文件交付目录和SHA256SUMS核验完成；未安装或推送。

- G2独立纯解析6690节点F/C确认11+1进程正常finish/unconfigure、12空trace、63skip与6xf原规则、596源码/17依赖/HEAD/Map一致。F仍20warnings、C4warnings，不宣称无告警。
- G3独立读取ZIP与逐case证据，full172/lite138所有member SHA对应各自构建manifest；各变体EXE分别8c962a3df67df38b6695526b25b0798de2da9d5d1750fc9a7687bb41ad30b968和6bc69548ac58c13e59ed64521d9da4d07d9c544bccefcaf570e147751c7dd7fc，在nativeGUI/smoke/helper均一致，未误称两变体彼此同SHA。
- 构建前后及后续各阶段1048源码map相同；三阶段366项非缓存产品map前后及跨阶段相同。ZIP内部无重复/额外文件，逐项大小/流式SHA/CRC均核，不只看外层ZIP名或版本字符串。
- GUI明确offscreen QPA，真实--tray→--quit及DB quick_check正常，不代表真实Windows视觉/屏幕阅读器验收。helper每变体unchecked/UNC/volume exit0、bool_generation/oversized exit2空stdout，15秒继承pipes、原句柄退出、profile文件未变且未建OmniGrab appdata；仅协议/隔离/本地卷metadata，不是原生网络无请求观测。
- 源码和可移植包仅新增Temp交付目录，不碰旧0.18及更早安装/快捷方式，不自动运行日常profile。原吞吐、1ms首次绘制、6known模型和0.19未重跑100轮长期浸泡等限制逐项记录。
- 完整门禁F6328P62skip6xf、C293P1skip，6690精确互补；source gates206055a与release source2eed80a只文档证据差异。
- Temp/og/v019-build-2eed80a-a、v019-native-gui-2eed80a-a、v019-frozen-smoke-2eed80a-a、v019-frozen-helper-2eed80a-a，原始process/pipe/JSONL/log/前后map保留。repo evidence/v019-packaging-verified-summary.json为派生摘要。
- 交付目录 C:\Users\lvgua\AppData\Local\Temp\og\OmniGrab-v0.19.0-delivery-20261113；full ZIP239724330字节 SHA7d9e16c82f7cd4fb3104c2aa9b9638dd05815d048080320f11b0353a1dedbd49，lite129968174字节 SHA0e547edfa6016871f0bea13598ae3fdaebc9b20f79f7159a559f19a727643240。
- 源ZIP SHA1a2e0c70f8eeddbdc51d6803572d4658e27a2499aa94f1c0b7f2a6141d36bd2b；release-manifest SHAce8ca224ff1b0cc201bcde7a09cc0da4ae48063fc1424ab35897b798424c0f1e。七文件含两包、源ZIP、source-manifest、release-manifest、delivery-receipt及SHA256SUMS；原始规范在Temp，repo JSON为语义相同派生。
- 将本次交付记录commit后创建并verify本地git bundle，另存checkpoint绑定bundle/head/tag/manifest，下一事件记录实际bundle值。
- 启动0.20固定范围队列控制、受理与停稳分离、批次平台和可停止长重试、真实本次总结与长尾可达；接口和唯一文件owner先明确，不把0.19已有功能重复计入。
- 最终0.30目标继续active；0.21/22/25具体只读计划已存，但尚未实施。每轮实质流程、审计修复、测试和交接后再推进。
