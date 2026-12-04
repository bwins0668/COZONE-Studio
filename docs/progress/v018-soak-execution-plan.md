# v0.18 百轮快速浸泡：执行与判读准备（not-run）

本次仅只读审查fast_soak及相关源码、准备Temp外层driver/verify、做AST静态检查；没有运行浸泡、Qt、BT或其他负载，没有取benchmark锁，没有修改产品、正式测试或既有工具。以下不是浸泡通过报告；后续实际结果以root执行的原始产物为准。

## 1. 测什么、测不到什么

`tests/soak/fast_soak.py`测真实GUI/调度/订阅自动批次在重复使用中的资源增长。六个合成订阅为Instagram、X、Threads、TikTok、微博、哔哩哔哩；排除抖音签名服务，没有四个新增平台或Sites的真实抓取覆盖，也不是发布EXE/frozen smoke或屏幕视觉验收。

本轮固定100轮自动更新周期、间隔12秒、预热20、tracemalloc从10开始、每轮BT2个×16MiB，保留new-every=5/archive-keep=24。**明确--offscreen**，报告只能称离屏Qt；不声称真实Windows插件/托盘或视觉验收。原_env在不传offscreen时不会清理继承的QT_QPA_PLATFORM，外层driver已让实际env与明确参数一致，避免报告假称真实插件。

每个非BT worker借sitecustomize的post-import hook，将get_engine替换为FakeEngine；BT保留真实引擎。FakeEngine每次列表约0.6–1.4秒，第1次两个作品、此后每5次1或2个作品，各3个4–40KiB合成文件并写文案，最后报告最多12个已有文件。random没有固定seed，文件内容来自os.urandom，不能声称逐字节可重复。BT payload按batch*1000+i固定种子，但端口/进程/时间等仍动态。

## 2. 当前源码与环境的真实入口

必须使用`--src <当前工作树绝对路径>`。该路径走shutil.copytree，仅忽略任意层级.git、__pycache__和*.pyc，**包含未跟踪新增模块以及其他未忽略于copytree规则的文件**，不依赖HEAD。默认不传src会git archive HEAD，无法证明包含本轮尚未提交模块。

被测GUI/worker从`<work>/src`运行，PYTHONPATH为src+inject。注入sitecustomize从live `HERE/fast_soak_site.py`复制；sample.py与bt_soak_seed.py也从live HERE执行（seeder cwd/PYTHONPATH指向被测src）。因此只记HEAD或src版本不够：必须保存原src、复制src、fast_soak与三个live helper的完整原始字节hash。Temp driver会在第一次Popen前（copy完成、PREPARE开始前）捕获复制src清单，前后对账；不把“副本路径”冒充提交SHA。

原PREPARE用副本自己的Settings/SubscriptionStore API建立新设置和六订阅。check_updates=False、auto_update_kernel=False、health_probe=False、autostart=False；订阅自动周期开启以触发本试验，托盘气泡默认关闭，restore_tasks=True以保存合成任务。当前脚本已隔离APPDATA/USERPROFILE/LOCALAPPDATA并设系统Fonts。外层另隔离TEMP/TMP，所有Popen保留原flags并加CREATE_NO_WINDOW；不读取真实账号/安装/Run，不复制真实profile。

额外隔离fixture（root后续静态发现，尚未执行）：Settings.use_system_proxy默认True，原PREPARE未覆盖；即使FakeEngine不请求，GUI构造TaskSpec也可能查询用户系统代理。原watch_clipboard默认False已安全，但一并显式固定。本轮不改冻结的PREPARE或任何仓库Python文件；Temp driver仅在AuditedPopen识别GUI、确认唯一原PREPARE句柄已exit0、GUI尚未启动时，对**该run work/appdata/OmniGrab/settings.json**覆盖use_system_proxy=False/watch_clipboard=False。

该路径必须由已验证的新Temp工作目录推导，APPDATA必须恰为该work/appdata，USERPROFILE/LOCALAPPDATA须仍在本run内，拒绝设置路径及父层的symlink/junction和任何resolved路径变化，不触碰真实profile。四个原安全开关check_updates/auto_update_kernel/health_probe/autostart必须在覆盖前已False；只允许上述两个字段有语义差异，完整ig_pacing必须前后相同且mode保持on，其他设置不变。**这是额外外层测试fixture，不是产品变更、不是关闭Instagram保护，也不能说所有设置原样。**

driver保存gui-settings-before.bin/after.bin原始字节及SHA、gui-settings-guard.json（确切路径、前后两个字段、唯一PREPARE PID/exit、GUI原argv和相关有效env、实际变动字段、完整IG配置前后值、GUI启动前时点及随后GUI PID）。新profile内替换使用同目录临时文件fsync/replace；不覆盖原产品备份。strict额外核对receipt/原始字节/真实GUI归属与时序，并检查退出后系统代理/剪贴板及四原安全开关仍False、IG配置未变。原helper字节依旧不改，外层fixture行为明确独立记录。

每个child强制OG_BT_LOOPBACK=1。PREPARE关闭DHT/LSD/UPnP，生产bt_session检查最终监听/出口/发现开关及tracker/peer端点，IP过滤限127.0.0.1；seeder也强制loopback。FakeEngine不发平台请求，scheduler网络探测被注入为True。这里的结论来自源码，不把假引擎等同系统级网络防火墙；若hook_error必须不可验。

`--work`必须新目录，**不传--clean**，避免rmtree。`--no-report`把报告仅写work/report.md，不在冻结工作树docs/soak生成报告。root外层继续持有既有合作锁、记录命令/依赖/来源并串行执行；driver不自行取锁或安装包。

## 3. 原脚本真正的完成与通过判据

批前记录k的done=k-1是batch_records人为派生的原工具索引，**不是全部订阅实际已完成数**；_Probe.batch_start没有检查idle。原脚本target=101，结束条件为max(done事件标签)≥101或started>101；后者仅证明周期编号推进，不证明上一轮所有任务已空闲。增长窗口保留原命名done20..100，正常有81点，不是“只有100个事件”。原截止从GUI启动算为 `(102*12)+180+120=1524秒`（25.4分钟），另外还有复制/准备/做种启动及退出/分析时间；外层总超时应留这些固定开销，不把20分钟误作严格总deadline。

独立源码核对：Settings.DEFAULT_IG_PACING仍mode=on/rest30–90秒，MainWindow._pacing_for直接接该配置，Scheduler._pace_rest在FakeEngine运行后仍生效；PREPARE没有关闭它。_queue_due_subscriptions按12秒选到期订阅，_queue_subscriptions遇到已有活动IG任务会计skipped；_auto_batch是所有未结批次的union，原hook只在该union从有变空时输出当前PROBE.batch的done标签，因此done标签可以稀疏，六平台运行次数可以不同。这些都是合法真实节奏，不应为凑验收关闭保护。

我最初Temp验证器新加“六平台各有1..100次FakeEngine run”、done标签1..100全齐、timing.done≥100均不成立，超出了原runner/evaluate契约；已在**任何执行前**纠正。此项是本次静态自审纠错，不是用运行结果迁就门槛。现在保留100轮/81点/原runner结束条件和资源门槛，另要求每预置平台至少一次真实FakeEngine完成作为最小覆盖证据，报告真实run次数、done标签与整体added/skipped分布，不宣称六平台各100完成。

| 指标 | 原判据 |
|---|---|
| 私有字节 | OLS斜率≤50KB/批，KB按1024；满足原规则时可扣一次大块跳变，必须同时保留raw值和note |
| 句柄 | OLS斜率≤0.2/批 |
| GDI、USER | 各OLS斜率≤0.1/批 |
| Python线程 | 末5点中位数−首5点中位数≤2 |
| 主窗QObject | 同样中位数差≤10 |
| Python堆小块 | 首末快照中<256KiB分配净增长/快照批间距≤10KB/批 |

tracemalloc从batch10记录，快照名snap_020.pickle与snap_101.pickle；第一份在batch20开始（done19）保存，第二份在batch101开始（done100），小块分母为81；OLS窗口是done20..100。这是现有索引与门槛，不能静默重算成另一窗口。大块折扣只作用一次，不能扣多个步骤掩盖持续增长。traced总量、gc对象、工作集、控件数和sched_tasks仅参考，无原始pass阈值，不可事后凭“看起来平稳”替代必需指标。

analyze将未完成/窗口太少判INCONCLUSIVE；任务failed或need_login、GUI提前死亡、BT错误会把原PASS降级。BT要求added>0、无hook error、无failed/need_login/canceled，done≥added−2（最后一批可在退出时未完成）。正常exit0=PASS、1=增长超限、2=不可判断、3=harness error。

**实际框架缺口，不能只看exit0/中文PASS：**缺某项指标时evaluate行ok=None，缺双快照时py_small=None，仍可能PASS；analyze不拿meta.quit的非零/“killed”作为独立降级条件。旧test_fast_soak的分析fixture也明确允许无双快照且quit仅“--quit rc 0”的PASS，属于纯算法fixture，不是发布验收证据。

## 4. 外层driver与严格解析器（Temp，均仅prepared）

文件：`C:/Users/lvgua/AppData/Local/Temp/og/v018-soak-driver.py`及`v018-soak-verify.py`。前者通过runpy执行**未改动**的真实fast_soak，临时用Popen子类保留每个原始句柄/命令/PID；记录terminate/kill调用和taskkill目标/调用栈/真实退出。该monkeypatch只覆盖外层脚本直接Popen，**不会神奇继承到GUI孙进程**。

原脚本正常收尾必taskkill sampler，所以不能要求所有辅助exit0。verify仅在有原fast_soak `_kill_tree`调用栈、匹配目标PID、taskkill自身成功及目标真实已退出时接受辅助非零。seeder通常写bt/stop后等待20秒；超时也可能走原脚本kill，保留实际情况。GUI则必须--quit rc0、原GUI句柄rc0、无任何GUI kill意图。脚本结束后driver先有界等待仍活的直接句柄，仅仍活时按own live PID树补救；任何driver补救清理会使本候选不可验收，不能靠杀干净后宣称自然退出。

退出后对samples.csv实际记录PID逐个做**一次只读**OpenProcess/WaitForSingleObject/GetProcessTimes核查：不存在error87、句柄已signaled可证明已退；若当前PID被复用，只在creation_time明确位于全部CSV估计区间之外才确认原身份已退。CSV的age_s和ts都仅整秒，故区间保守±2秒，区间内活着或查询失败记unknown，不能当成功。不杀这些只有样本记录的PID，不引入长轮询。样本未观察到的短命/脱离孙进程仍不被证明，全树字段始终null。

严格解析器只读JSON/JSONL/CSV及报告，AST读取原CRITERIA常量，不导入产品/Qt，不反序列化pickle。强制：全部六原指标+py_small非None/有限数且ok=True、双非空快照、81点原始数据完整、原runner结束条件、每预置平台至少一次真实FakeEngine完成、BT计数、中文报告、GUI/quit真实退出与三方原始日志、无hook/probe error、真实source/helper/copy清单一致。全部失败/取消/验证异常与部分文件失败仍检查，缺字段/证据、异常数值、未知退出均exit1“不可验”，不伪造默认False/True。

strict结果额外列每平台worker次数/运行counter/新增作品/已有文件跳过数、真实done标签、整体added/skipped组合频数、sampler排队/运行/暂停/中断数频数，以及含archive的最终各平台状态和未完成任务消息。原hook只保存整体skipped（重复或不支持入队），**没有逐平台历史rest/cooldown原因**；不能把“100−IG运行次数”全算IG节奏跳过，也不能从最终消息还原历史等待时长。退出queued按实物披露，参考采样频数不冒称空闲次数。原report.md的旧“完成批次/空闲点”措辞保留作原始产物；正式中文结论改用strict.chinese_summary，写“100轮自动更新周期/批前增长窗口”，附真实含义和上述计数边界。

driver自动调用verify，将严格结果写`<evidence>/strict-verification.json`，因此该**单一driver命令exit0已经包含额外验收**。此0仅声明“资源+直接句柄+实际观测PID范围通过”，不声称未采样完整进程树已证明退出。

待root接入原合作锁/外层超时后执行的唯一命令（路径必须新建）：

```powershell
& 'C:/Users/lvgua/AppData/Local/Temp/og/venv-test/Scripts/python.exe' -X utf8 'C:/Users/lvgua/AppData/Local/Temp/og/v018-soak-driver.py' --script 'C:/Users/lvgua/OneDrive/Desktop/视频全平台/OmniGrab/tests/soak/fast_soak.py' --fresh-evidence-root 'C:/Users/lvgua/AppData/Local/Temp/og/v018-perf-final/soak-audit' -- --src 'C:/Users/lvgua/OneDrive/Desktop/视频全平台/OmniGrab' --work 'C:/Users/lvgua/AppData/Local/Temp/og/v018-perf-final/soak-work' --batches 100 --interval 12 --warmup 20 --trace-from 10 --bt 2 --bt-mb 16 --offscreen --no-report
if ($LASTEXITCODE -ne 0) { throw 'soak failed or evidence incomplete; retain all raw artifacts' }
```

这是未来执行配方，**本次没有运行**。两个Temp文件仅AST/静态核查，首次运行若出现未知schema/WinAPI行为，保留实物再对照当前producer作准确迁移，不能为了PASS猜字段/忽略缺失或改变原100批和资源门槛。source全清单包括被复制docs等文件，运行期间不要在原source写交接/文档；如需进度先写Temp，避免来源声明不一致。

## 5. 预期产物、保留与尚未保留的数据

原work：src完整副本、inject/sitecustomize.py、soak.json、gui.pid、gui.log、gui_batches.jsonl、workers.jsonl、tracemalloc两pickle、samples.csv、summary.csv、sampler.log、appdata/OmniGrab（设置/订阅/tasks/archive/library/logs等）、downloads合成文件、bt_seed.out、bt下tracker.json/req/magnets/seed.log/stop和最近seed数据、report.md、verdict.json。

外层evidence：driver.raw.log（二进制fd1/2及Windows标准句柄直写）、lifecycle.json（所有直接Popen真实退出/清理意图/原始argv）、strict-verification.json、gui-settings-guard.json与before/after.bin额外隔离fixture收据、原src/复制src/helper前后完整hash、必要时cleanup独立日志。root外层另存合作锁/原始启动器exit/env/依赖快照、总超时与完整来源映射。报告/表格只用于读结论，原始数据不能删。

原脚本没有单独持久化PREPARE完整stdout+stderr（只打印选择的片段）、quit stdout/stderr、sampler/seeders真实退出码与收尾全树快照；新driver补句柄码/意图，但**不声称补回未打印的prep/quit原始缓冲**。非BT随机seed未保存，不可逐字节复现；seed helper主动删除超过3批的旧seed payload，不能要求保留全部历史种子数据；下载目录合成结果仍在。原始verdict没有单独window/n/growth全对象，需按JSONL和pickle保留复核，不能只留压缩中文摘要。

最终接收前root核对strict结果、全部mandatory行、raw/扣除说明、正确离屏标识、无强杀GUI或driver补救、辅助预期清理证据、实际观测PID核查与未观测孙进程边界，并按当次真实文件补齐尚缺证据。本计划当前状态：not-run。
