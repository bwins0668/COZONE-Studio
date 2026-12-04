# 0.20 协调与接续

0.19交付记录已提交4002e93，完整git bundle含8refs且verify通过，43,236,593字节SHA501d2d539456d3e932a8505641031ebcfd8be2b4322206d7e4ab15af617e39ac。0.20已开始实现，但三个并行代理均返回额度限制终态。root核实无在途v020 Python测试后，将18个当前改动文件和tracked.patch完整另存，再对三组已落盘后端测试复核：51P/1.83秒（外层2.25秒）、无源/依赖/HEAD漂移。仅定向通过，非0.20完成。

- 0.19源码tag仍v0.19.0→2eed80a、交付manifest SHAce8ca224ff1b0cc201bcde7a09cc0da4ae48063fc1424ab35897b798424c0f1e；bundle覆盖含交付记录的HEAD4002e9369ebd18e31461243a5c7b631883bf0129，完整历史、未推送。
- 0.20原分工：G2原子控制/运行期DTO/停止证据，G1固定所选/当前列表/驻留范围与后台controller，G3本批平台user hold与可停止长retry，root本次总结身份范围/长通知/布局。代理中断后root统一接管，不称仍有多路实现运行。
- 新增控制scope绑定owner、membership、attempt、intent与实际State/Spec；prepare/apply/poll分离、accepted事实与StopProgress分离，普通旧默认接口保持。后端51项含内存进程事件/等待路径与SQLite事务，但尚未证明真实worker/GUI全链。
- root已落RunScope/按身份过滤的proxy、本次问题/未完成入口、scope提示条及控制条布局/shutdown接缝；未取得其UI验证，长通知详情仍未实现。版本号0.20.0仅开发候选，README发行仍0.19。
- Temp/og/v020-interrupted-20261113-005637包含18文件原字节副本/manifest及tracked.patch；状态明确interrupted_unvalidated，未覆盖0.19源包或已有交付。
- Temp/og/v020-resume-backends-01完整source-before/after、51项setup/call/teardown各passed、正常session_finish0/unconfigure；repo派生evidence/v020-resume-backends-51.json。全部现有602验证源/17依赖/HEAD前后相同，不等于已经跑完整集合。
- 既有G2 v020-control-*红绿日志与G3代码/测试原样保留；历史代理口头结果不替代root本轮实际记录。未新增包、访问账号/真实平台或用户数据。
- 审查并补原子控制owner冲突、后台准备与旧worker收尾、真实进程停止/退出确认等边界；保原断言，先反例后修。
- 补长通知全文/动作、固定本次范围、G1/G3界面回归及真实loopback进程E2E；480逻辑高度、明暗/DPR1/1.5实际截图与键盘验证。
- 稳定后兼容/pin/完整同源功能与串行门禁、独立审计修复、干净归档和构建检查点，之后继续0.21–0.30。当前目标active，没有将0.20或总目标标完成。


## 控制与长通知定向审计修复

root接管后完成自动反例审计：控制5项真实失败修复后43P（含追加的准备期间新owner竞争）；本次等待误读新owner反例1F后52P；通知/旧总结兼容31P；真实主窗8P及三个真实子进程链最终3P/5.03秒。各轮原始失败均保留、各轮源/依赖/HEAD不漂移，不能将不同源码的小轮拼为完整通过。0.20仍未完成。

- 新retry/resume在锁内及准备后提交前复核其他活动URL owner、旧worker收尾及刷新占用，拒绝重复排队；旧public默认pause/resume/retry不改。StopProgress只有实际结束及原进程退出（或确未spawn）才能settled，缺退出证据仍待确认，未解析进程状态的GUI poll不触碰native handle。
- 新增ControlItem.current_ref记录真正提交后的epoch等身份；peek_control_wait_snapshot在同锁验证原State/Spec和owner/member/epoch/intent再读内存等待，stale/拒绝项不能借同ID新任务的root/queue等待。
- TaskModel.upsert现在替换同ID新对象并清旧wait缓存：真实UI反例原来7P1F，修后8P，另新增等待串owner反例1F后合组52P。RunScope仅绑定实际本轮及其历史身份；旧行移除、同ID换对象、新attempt都不被老总结收编，返回完整列表可清scope。
- 长通知可展开为literal文本与固定回调快照，最多64000字符渲染、复制保完整；长动作转入可滚动详情，不撑宽窗口，Tab/Esc不触发动作。原先6389px撑宽的反例修复。只读文本Ctrl+End验证滚动到底而非错误要求移动只读光标，测试finally显式释放Ctrl；原失败记录留存。
- 兼容轮原1F来自不必要地改了已结束失败轮标题，现仅有waiting时换结果提示，保旧结束标题和attention route同时私有绑定本轮scope；旧测试/原断言未改，最终31P。
- 真实worker初轮两CLI shim参数错误、一新测试误用旧同步取任务helper；仅修新测试shim/等真实receipt，不改产品骗过。第二轮暴露新入口仍沿用“续传点已保留”和保存失败缺最终反馈；修成新控制普通“已暂停”及实际失败结果，旧同步入口原消息保留。第三个失败是误把lazy线程登记非空当线程活着，改查实际is_alive并落盘dead-thread证据，不延deadline。
- 所有轮次详见repo evidence/v020-control-notice-targeted.json，包含失败/通过节点、原日志及事件SHA、外层时间、各轮稳定性和真实PID/原handle/退出观察。
- 真实长任务测试用原worker CLI、stdin stop reader和现有fake-long engine加测试保存闸门：闸门前control_sent但无stopped/exit；放行后真实停止回执+exit0，resume实际第二attempt生成已知字节，保全局pause、Pinterest冷却和Instagram假验证。不是原生BT下载性能证明。
- 实际gallery-dl/Pinterest本机HTTP：暂停时原PID44120/handle2080已退出1，未收到stopped事件但已确认强停，262144字节part保留；继续后4194306字节逐字节相同且part消失。后台线程登记仍有一个alive=False，非活进程。
- 保存失败的真实子进程最终FAILED、无停止回执，受理requested历史不改写；界面明确“停止结果：失败1项”，不称已停稳。所有真实profile、账号、浏览器Cookie及平台网络继续未触及。
- 补批次平台四域、分页/切批、可停止长retry的真实UI及DB失败/回滚、晚批准/关闭重开等全流程；现有14项bulk core通过仍不替代UI。
- 补Popen窗口/失败清理边界、真实停止剩余、多操作/关闭取消、first-login策略和非GUI I/O证据；窄屏/DPR1/1.5明暗截图与键盘查尾部。
- Ruff/旧模型与兼容pin、完整同源functional/timing、干净archive/full+lite与冻结验收后才交付0.20；再持续0.21–0.30。代理额度仍不可用，root自动审计与修复继续，不虚称新独立代理审查已完成。


## 启动失败与批量提交边界

本轮先复现控制线程启动2F、批量提交后5F、旧进度回调1F和弹窗批准竞态2F，再修复；最终分组54P、22P、含旧批量界面的52P。每组保存原始失败、正常收尾及组内源码/依赖/HEAD稳定证据，不合称完整0.20通过。

- 未开始的控制计划停止即终结为逐项skipped/stopped；Qt worker构造或start失败均释放slot、停止timer并显示未执行。连续64次故障后第65次可正常暂停，不耗尽64项registry。
- 批量结果先记不可变受理事实，通知异常仅记日志，不再将成功事务改写为未生效；受控retry的旧进度回调故障也不阻止后续分段及收尾。
- 平台user hold写入后读回失败保留已提交结果，对该batch/platform暂时阻拦派发，后台下一轮重读；继续只移除user原因，need_verify等仍保留。持续同一分段错误不再每tick重复通知。
- 真实临时MainWindow/BulkDialog覆盖210条X跨分页+A/Pinterest、B/X与普通运行任务的范围、切批后原retry卡与stop token、4/8已提交后停止并暂停A、B保持，以及后台读取期间改变媒体选项。SQLite线程guard覆盖按钮入口，未用GUI读取数据库。
- 新retry批准保留原worker token直至批准返回，提交前再核对取消、会话、generation、媒体选项和shutdown。模拟批准期间改变媒体/较后hold的2项反例原失败，修后均不提交旧retry。
- 更新0.20简报、控制契约和0.19–0.30路线的当前状态，保原候选评估和未完成范围，避免旧规划页误称尚未实施。
- evidence/v020-startup-bulk-audit.json验证9轮真实结果、逐节点setup/call/teardown、正常session_finish/unconfigure、空trace及日志SHA。
- startup-green-01 54P/2.80秒；bulk-progress-green-01 22P/2.01秒；bulk-modal-green-01 52P/9.03秒（外层9.422秒），包括旧test_bulk_dialog和v017_g3_gui。
- 无新增依赖、真实账号、平台请求、真实用户下载目录或安装变更。三个代理额度仍不可用，root继续审计修复，不宣称新独立代理验证。
- 进程Popen窗口/错误清理、first-login策略、停止剩余控制、真实四域派发及新卡片文案继续审计。
- 补1000×480明暗/DPR1/1.5截图并实际查看；Ruff/兼容pin和完整同源功能/串行门禁、源码归档/full+lite/冻结验收后才交付0.20。
- 总目标保持active，0.21–0.30仍未实施，不能将本次定向通过当作完成。


## 进程、键盘、登录保护与冻结前检查

root在开发断点c1059c380a34a29ac64d90b1de6b9097d6b6f029之后继续审计，修复进程退出证据、长通知键盘选择与操作尾部、首登录选择恢复链、批量过期控制卡片。新增109项合组109P/17.11秒，两主题×DPR1/1.5各9P并实际查看12张最终PNG。0.20完整门禁及交付仍待完成。

- 真实OS子进程2项原反例失败：Popen返回窗口强停虽真实退出却没记force；输出异常后实际退出没被记录。现由后台线程观察poll的实际退出码，kill_now记强停事实，不能确认的假进程仍保留停止中；48项含原进程/E2E组通过。未增加GUI wait/poll或改旧PAUSED默认文案。
- 通知详情激活后保文本焦点，readonly显式允许键盘选择，Ctrl+End能到多行通知末尾；操作按钮支持PageUp/PageDown/Home/End阅读其长说明，Esc不执行。渲染上限64000、完整复制、固定回调快照保持。
- 新增视觉测试最初验证scrollbar.value==maximum；键盘选择修复后实际尾部光标可见但90/91为Qt底部留白，改为文档末尾cursor且cursorRect全在viewport，保原旧通知测试断言。另两DPR失败系Esc后WA_DeleteOnClose已删除对象，再调用isVisible；改核对bar详情引用已清空，原失败日志保留。
- 首登录反例1F证明paused retry没加入原通知任务集合。controller在后台受理后发独立operation_applied，GUI仅对当前完整ref仍匹配的PAUSED项补原gate通知。实际照常更新可继续这一项，全局pause保持；策略登录读取线程断言为非GUI。
- ControlItem增加运行期message快照，不改变持久格式；反馈区分真正重排、仍等通知选择和跟随订阅保持暂停，并保精确订阅恢复说明，不再把受理PAUSED计作ready。
- 新ControlStaleError区分永久失去generation/mark所有权与暂时SQLite占用。过期卡片结束并释放其旧runtime操作，不删改后来持久mark；2F后修复，含原批量与v013登录保护的84项通过。
- 停止剩余UI验证第一项已提交保留、第二项未受理不变；关闭controller时未返回的后台仍占全局slot，返回后新controller才能执行。初轮失败是新fixture用同一个X帖子123不同用户名，规范化正确识别同URL owner冲突；新fixture为第二帖子显式124后14P，未改生产去重规则。
- 完整门禁前将新增3个真实下载E2E、2个真实进程异常边界、4个主题渲染节点列入serial；原6690节点不重新分类。下一步实际collect核对补集，不能先把预期计数写成完整通过。
- evidence/v020-process-visual-and-login.json逐轮验证26组原始节点/三阶段/正常session_finish+unconfigure/空trace、源依赖HEAD稳定及SHA；所有红轮与诊断轮保留。
- 新增11个模块109节点合组109P/17.11秒，外层17.532秒；新视觉全4节点+notice5：DPR1 9P/4.15秒、DPR1.5 9P/4.26秒。
- 最终12张原始PNG均由root实际view_image：主窗1000×480、批量管理1000×480、通知720×420逻辑像素，两主题两DPR；按钮/通知完整尾部可达。仍是offscreen Qt，非真实桌面/读屏器实测。
- Ruff检查omnigrab和v020全部新测试/worker及conftest通过，git diff --check通过。已保存开发提交c1059c3，尚无v0.20 tag或安装。
- 冻结当前产品/测试/tools/HEAD，实际独立collect all/functional/timing及旧节点包含核对；完整同源双阶段门禁和严格原始事件审计。
- 完整门禁发现问题必须保红证据并修复后重冻，不能拼接不同源码的通过组。门禁后干净源码归档/full+lite/GUI/冻结与辅助协议检查及本地交付。
- 0.21–0.30仍待继续，六个旧known xfail与性能开放项保持，不因本轮定向通过消失。代理额度仍不可用，由root持续审计，目标active。


## 首轮完整功能红证据与修复

7cf5909完整功能A最终6423P/5F/62skip/6既有xfail/20warnings，385.03秒（外层385.485秒），6496项全部执行、612验证源/17依赖/HEAD稳定、11进程正常收尾且trace为空。失败均保留。修复后117新增节点合组117P/17.68秒、旧新关键回归46P；尚需新同源完整功能/串行门禁，未发行。

- 原visible_task_rows三项实际只有12/11/7行，低于原14/13/8。移除永久占高控制条，将任务操作按钮放入既有平台行；打开独立非模态面板，默认表格不损失空间。面板首次打开才创建，收起后不取消已受理工作，再开保原结果。39项及最终46项含原布局原断言通过。
- 原statusbar观测排队1而期望2，有fake worker启动日志；隔离复核该项实际通过，原F没有精确同步打点。另以屏障复现生产_tick在refresh期间全局pause仍提交RUNNING的1F；提交前重查paused，set_paused用同RLock与启动提交互斥。该修复与原表象一致，但不称已证明原F唯一原因。
- 原A5实际调用weibo/youtube/douyin，成员正确且无Instagram，只是并行顺序不同；当前候选隔离仍失败。已验证归档v019原测试1P/2.62秒、1048源文件不漂移，未声称旧版同样失败。生产health/probe逻辑不改。
- 明确的旧夹具例外：World的探测观察记录改为锁内保留每次调用并按注册顺序排列，原A5精确断言不变；新增正反例验证乱序同域可接受，而意外Instagram、重复、遗漏仍拒绝。新helper缺失的5F仅为新增红轮，原真实失败仍为完整A及隔离轮。AST反向撤销仅1处producer替换与新增helper/lock后，整个旧模块AST与0.19完全相同，所有旧断言、deadline、平台计数和其他夹具不改。
- 新增晚到首次登录选择反例1F：后台refresh期间新gate出现仍直接排队。现在有refresh的retry在I/O后、提交前对原匿名attempt的detached快照再查策略；保持PAUSED并加入原gate通知。默认无refresh的后端policy原调用时机不变。
- 新真实下载E2E通过实际任务操作按钮打开面板再操作；视觉矩阵增加独立面板，主窗/批量1000×480、面板820×260、通知720×420，两主题两DPR共16PNG。八张新主窗/面板已实际打开，其余八张SHA与此前已查看的bulk/notice原图相同。
- 一个定向命令误写不存在test_scheduler_order.py，exit4/0测试，单独保存为选择错误；修正文件名后33P/2原skip，不算产品失败或成功全套。新增测试总数由109增至117，待独立collect实际核对新总数。
- evidence/v020-functional-a-complete-failed.json用既有严格阶段审计器逐节点复核全部三阶段、master/10workers报告一致、known6xfail、62skip、正常退出与源/依赖稳定，保存5个失败及各worker有序前缀。
- evidence/v020-first-gate-fixes.json保存12轮定向原始SHA与逐节点状态、选择错误、16张图和范围；evidence/v020-probe-observation-oracle.json保存旧producer例外及AST完整性证明。
- probe-observation-green-01 100P/24.06秒；lazy-layout-regression-01 46P/23.22秒；refreeze-targeted-02 117P/17.68秒。最终视觉两轮各9P（4.15/4.25秒），Ruff与diff --check通过。
- 首候选git内容身份记录v020-legacy-oracle-identity仍只适用于7cf5909，不能将它用于现已改producer的新候选；下一冻结要重新给出精确差异与全部旧节点包含。
- 保存本轮提交并重新收集all/functional/timing，确认117新增及原6690节点；重新完整双阶段且相同源/HEAD/依赖后才视为0.20源回归通过。
- 完整通过后才更新发行声明、归档/full+lite/冻结和本地交付；0.21–0.30继续自动推进，总目标active。
- 旧六模型问题及HTTP/BT吞吐、冷表格取数限制仍保留；无真实账号、平台请求、用户数据或安装改动，代理额度仍不可用。


## 第二冻结候选与完整功能B

修复提交8c8c88b9484c617fbe054a713f1ea8266db14dc2已保存。独立all/F/T三次收集核实6807=6504功能+303串行，原6690项及原阶段归属全部保留，新增117（108功能/9串行）；614验证文件、17依赖同源。功能B正在运行，当前不是完整通过或发行声明。

- 本次冻结包含非模态lazy任务操作面板、全局暂停提交竞态修复、late-login策略复核及明确的并行观察夹具修正；原始失败和定向证据在0057及对应JSON保留。
- 相对v019旧验证/工具/依赖471个Git blobs完全相同；仅conftest新增9个串行节点、v016安全夹具的单处观察producer规范化有声明例外。整个原安全模块除producer增补外AST逐项相同，原精确断言、超时、计数及排除Instagram保持。新增14个测试/worker文件，无旧文件删除。
- 保存时root在git add会话4878尚未完成前误发commit，未成功；收集器随后以非clean拒绝且未建立snapshot或运行用例。已等待同一会话完成、确认暂存再提交，使用全新collection-final3成功，不覆盖失败的final2目录。未把控制命令exit0的外层打印当作collector通过。
- collection-final3/verified.json与source-before/after核实两组不交叠、并集完整、无重复、全部旧节点保留及17锁定版本已安装；源码map SHA c41e910518e7c6b2e2cd26a5b9470ee3c0b6b15625161465e2ccf50858532964。
- 功能B source-before与collection映射完全相同；执行原run_validation_phase functional -n10/loadgroup、全局1800秒和原每case180秒，不调整断言或时限。
- evidence/v020-second-frozen-candidate.json记录精确旧新blob边界、收集SHA、工具恢复及当前执行状态；不与首候选7cf的失败结果混合算通过。
- 等待功能B完整结果；有失败则保存全量证据并修复重冻，没有失败则在同一HEAD/源码/依赖运行完整串行303项并严格联合核验。
- 双阶段完成后进行干净归档/独立纯审计/full+lite/原生探针/GUI启停/冻结与辅助协议验收和本地交付；当前没有0.20发行包。
- 0.21–0.30继续自动推进；六个原known xfail和既有性能开放项未变，目标active，无真实账号/平台/用户数据/安装操作。


## 功能B不完整、直接驱动兼容与键监听生命周期

功能B最终7F/6399P/62skip/6既有xfail/20warnings，436.13秒（外层436.563秒），不是完整执行：6504收集、6474开始、6473三阶段完成、1主题case触发原180秒退出、30未开始。六项断言失败来自直接_tick旧语义被新全局pause检查阻拦，另一个为worker崩溃占位。修复后57P、输入生命周期53P、原290项顺序重放288P/2skip，新增119项合组119P；仍须重冻后完整双阶段。

- 为保旧手工/测试驱动约定，_tick新增keyword-only respect_queue_pause=False；仅生产_loop传True，在实际启动提交前重查暂停。set_paused仍与提交用同RLock。原六个失败测试未改，连同生产模式屏障/旧直接驱动及状态栏共57P。
- gw9在test_token_lookup_follows_the_applied_theme触发原case180秒faulthandler，trace停在input_experience._ExperienceKeys.eventFilter。未加时、未把该语义测试移到串行、未允许worker重启掩盖缺失。诊断JSON逐项列出30未开始及1未收尾，保原非空trace和所有报告。
- 隐藏/从未显示的MainWindow原来一直在QApplication全局过滤任意控件的事件；新增Subclass观察真实反例red-02 1F。_ExperienceKeys改为本窗Show时注册全局监听、Hide时退出、本地Show/Hide过滤保留，关闭时两者都移除。显示时Esc原行为继续，隐藏时不取消后台输入/任务。
- 最初red-01在QObject构造后monkeypatch virtual method，Qt缓存旧绑定导致连显示态也观察不到，是新harness问题，不能说它证明产品bug。改用真实CountingKeys子类后才得到隐藏态PaletteChange被收到的反例。
- 修复后重放原gw9超时前完全相同290个setup顺序，288P/2原skip/4旧warnings，158.36秒（外层158.985秒），主题项29.52秒、trace为空且正常unconfigure。回放是单进程，对比原并行上下文不同，不据此宣称全部并行根因消除。
- 本轮另一次选择旧文件名失误：test_v019_input.py/旧onboarding文件并不存在，exit4/0测试；列真实文件后正确53P。该命令不算产品测试或通过门禁。
- 10个当时dirty/untracked文件、原字节/SHA、tracked.patch另存Temp/og/v020-debug-checkpoint-20261113-022501，HEAD未改变；完整B记录及本轮代码随后仍要提交。0.21只读核对补充已写文档，未实施产品。
- evidence/v020-functional-b-incomplete-failed.json核实614源、17依赖、HEAD8c8前后稳定，10正常进程收尾、gw9无session_finish/unconfigure且trace非空；master合成crash记录不冒充实际call/teardown。
- evidence/v020-gated-loop-and-key-lifetime.json核验6轮节点/三阶段/源依赖HEAD、原始SHA、290项精确有序前缀、debug副本及命令选择错误。
- gated-loop-compat-01 57P/5.85秒；hidden-key-filter-green-02 53P/11.97秒（4旧Qt弃用warnings）；refreeze-targeted-03 119P/17.56秒。
- 当前119项组内DPR1的8PNG、独立DPR1.5 9P/4.26秒的8PNG，全部SHA与先前已查看的16张原图相同；不是新增native/读屏器证据。Ruff/diff检查通过，旧断言/超时未降。
- 提交修复、实际collect all/F/T核对119新增，保持旧节点/阶段，重新完整同源功能及串行。当前没有任何0.20完整通过声明。
- 完整通过才进行源码归档、纯审计、双构建、原生/GUI/冻结/辅助协议与本地交付，再继续0.21–0.30。
- 旧六xfail及性能限制保持；无账号/真实平台/用户数据/安装变化。代理额度仍不可用，root继续推进，目标active。


## 第三冻结候选与完整功能C

代码、测试及此前完整红证据已提交4a8d665ae98e7569e626afae791db338fcb2dae4。collection-final4三次独立收集核实6809=6506功能+303串行，原6690项及其阶段归属全部保留，新增119（110功能/9串行）。功能C原n10/loadgroup、case180秒、父1800秒正在执行，没有完整通过或发行结论。

- 第三候选包括保直接_tick旧默认、生产_loop显式respect_queue_pause=True、隐藏窗口输入键过滤生命周期，以及既有0.20功能与审计修复；未修改主题测试断言或其原阶段归属来规避超时。
- 上轮B的缺失节点、超时trace和原始报告完整保留，单进程290项重放只算诊断。当前C是新的完整运行，不拼接B或定向结果。
- 614验证文件与17锁定依赖和collection映射相同，SHA 03882d4feca58101ffdbb16a3a7a71234b0c6bc792e3a0c94499e005d1157b58；C/source-before对应同一HEAD和文件map。
- collect all/F/T均正常session_finish/unconfigure、空trace；无交叠、遗漏或重复，旧节点保留。实际执行结果待后续完整事件审计，不以收集代替通过。
- 继续观察Temp/og/v020-functional-c，当前exec session27165；若会话仍活着应续同一owned session，不能重启或同时跑其他Qt测试。代码/测试/tools/HEAD冻结，文档证据可追加但不提交。
- 功能C完整通过后在同一源码运行完整串行303项，再严格联合核对三阶段、skip/xfail、源/依赖/HEAD及所有进程收尾；有失败则保红证据后再修。
- 双阶段、归档、纯审计、full+lite、原生/GUI/冻结/辅助协议验收及本地交付完成后才发布0.20，再继续0.21–0.30；目标active，无用户数据/账号/实际平台/安装变更。


## 功能C完整通过与历史进程资源释放

功能C完整6438P/62skip/6既有xfail/21warnings，335.15秒（外层335.594秒）。独立严格阶段审计确认6506节点完整、旧skip/xfail集合一致、614文件/17依赖/HEAD稳定和11进程正常收尾；仍非0.20发行完成。随后的资源审计用8个真实临时进程复现历史记录持有Popen/管道，新增1F反例后修复，相关65P、全部新增120P。

- 新增控制记录每个attempt均创建，普通下载完成后仍持有record.proc，抵消旧_finish清空st.proc的资源释放。真实子进程通过生产spawn/feed/iter_events/wait写入8个临时文件并全部DONE，保留8行历史后Popen弱引用仍活，构成实际反例。
- 仅在输出读取/收尾finished且实际观察exited后释放record.proc，保留退出码/停止确认/强杀/最终状态事实。stop helper先退出但done尚未被读取时继续持有，避免吞掉最后确认；结束早于确认时由helper/observe路径释放。
- poll_control将真正未spawn与已释放的已退出进程分开；不增加GUI poll或I/O。异常_finish清理后补实际退出观察，未确认退出仍保留并阻止误报settled。
- 新测试处于既有真实进程串行模块，收集前已明确新增分组120=110功能+10串行，旧119节点及原阶段保持。没有改变旧断言、超时、known xfail或阶段。
- evidence/v020-functional-c-complete.json保存严格C阶段核验；此前A完整失败、B不完整失败及trace原样保留，不混合结果。
- process-lifetime-red-01 1F/0.80秒；green-01 65P/20.24秒（外层20.703秒），包含原37控制/进度、2真实边界、3下载E2E和旧收尾/取消。
- refreeze-targeted-04 120P/18.15秒（外层18.562秒）；8个DPR1 PNG与先前实际查看图逐字节SHA一致，当前修复未改UI。
- evidence/v020-process-history-lifetime.json逐节点核验三阶段、正常退出、空trace、原始SHA与前后源/依赖/HEAD稳定；Ruff及git diff --check通过。
- 提交当前代码及完整证据后重新独立collect all/F/T，预期6810=6506功能+304串行，以实际收集为准。C仅适用于原4a8d665，不能算新修复的门禁。
- 新冻结候选重跑完整功能及串行并严格联合核验；通过后再干净源码归档、独立纯审计、full+lite构建、原生/GUI/冻结/辅助协议验收及本地交付。
- 总目标继续至0.30；六项旧known xfail与既有吞吐/冷表格性能开放项仍未消除。root继续，代理额度未恢复；无真实账号/平台/用户数据或安装变化。


## 第四冻结候选与功能D

资源修复与完整红绿证据提交b99c3a11db723a64df09d7204d7b15f7930afd13。独立三次collect核实6810=6506功能+304串行，原6690节点及阶段保留，新增120=110功能+10串行。完整功能D正在执行；43,505,798字节、8引用完整历史bundle校验通过。

- 第四候选只在第三候选之上增加完成且已确认退出后释放Popen/管道引用、未spawn原因区分和真实8子进程历史回归；其余产品及旧测试不变。
- 此前功能C完整通过只适用4a8d665，不能用于当前源码。各失败、未完成与通过运行均独立保留，禁止拼接结果。
- collection-final5/verified.json核对全部旧节点、旧阶段、两组无交叠/遗漏/重复，614验证文件及17锁定依赖一致；map SHA 83ccb6a39a68a763a785062faf02aad3be2209b04bb26d078255d546da5fc475。
- all/F/T collect均正常session_finish/unconfigure且空trace；D/source-before同源同HEAD，原n10/loadgroup、case180秒、父1800秒运行，无超时或断言放宽。
- Temp/og/v020-frozen-candidate-b99c3a1-20261113.bundle完整历史8refs verify通过，SHA a98aeef2c685f9a0073da598c5e5d49197fb18cbd362c8d156661d74c1be562b；对应checkpoint.json记录真实收集、D目录和owned session34626。
- 保持代码/测试/tools/HEAD冻结，续owned session34626或读result.json确认D实际完成；不得并行运行其他Qt/pytest/build。当前不是D通过或发行结论。
- D完整通过后同HEAD完成串行304，再严格联合审计；之后干净归档、纯审计、full+lite/原生/GUI/冻结/辅助协议和本地交付，才算0.20完成。
- 文档及外部checkpoint允许记录但运行中不commit。后续0.21–0.30继续；当前无真实账号/平台/数据/安装变化，代理额度未恢复。


## 功能D完整通过与串行A启动

第四候选b99c3a1完整功能D 6438P/62skip/6既有xfail/20warnings，205.13秒（外层205.578秒）；严格阶段审计通过。随后同HEAD、614文件、17依赖启动完整串行A304项；尚无完整双阶段或发行结论。

- 功能D包括历史进程资源修复；没有引用功能C充当当前代码验收。D期间只追加文档，源码/测试/tools/HEAD保持冻结。
- 变更笔记及路线状态更新到第四候选，消除仍写首候选117项的陈旧说明。0.21只读规划补充显式JSON字段、失败事件folder、原KNOWN迁移证明边界；未实施下一轮产品或试验。
- evidence/v020-functional-d-complete.json SHA ebf860579946552027c2e348ea39391fdf5d53c9537c5b04f9bdfca24b8933df；核实6506节点、master/10worker报告一致、三阶段无遗漏或重复、11正常收尾和空trace、精确旧62skip/6xfail集合。
- D前后map SHA 83ccb6a39a68a763a785062faf02aad3be2209b04bb26d078255d546da5fc475、HEAD及17依赖稳定；串行A/source-before逐文件与D相同。完整收集6810=6506+304、120新增原分组已在0062核实。
- 串行A在Temp/og/v020-timing-a、owned exec session55773运行；续同一会话或result.json观察完成，原case180/父1800秒，不并行任何Qt/pytest/build，不改代码或HEAD。
- 完成后严格联合核实6810节点、精确skip/xfail、源依赖HEAD、全部进程退出；有红则保原证据再修，不能用定向通过覆盖。
- 之后保存发行文档提交并证明验证文件完全一致，再干净归档/纯审计/full+lite/原生与冻结/辅助协议/本地交付。0.20尚未发行，0.21–0.30继续，六项旧模型问题和性能开放项仍在；没有用户数据、账号、平台或安装改变。


## 同源双阶段完整通过与发行源码准备

冻结b99c3a11db723a64df09d7204d7b15f7930afd13的功能D6438P/62skip/6既有xfail、串行A303P/1skip完整通过。联合严格逐节点审计6810=6506+304，无交叠遗漏重复，合计6741P/63skip/6既有xfail；614验证文件、17依赖和HEAD一致。源码回归完成，包尚未验收或交付。

- README、0.20变更笔记和路线按实际同源双阶段结果更新，包验收仍单列。默认表行数、固定操作范围、后台停机事实、批量数据库提交、通知快照与运行期兼容边界明确。
- 此前完整A失败、B不完整及超时、C旧候选通过和全部新反例/定向记录保留，当前D+A不拼接其他候选。旧probe producer唯一声明例外、原精确断言与超时、所有旧节点/分组和6个known xfail保持。
- 功能D205.13秒/外层205.578，20旧类型warnings；串行A765.37秒/外层765.750，4旧Qt弃用warnings。12个进程正常session_finish/unconfigure、全部trace为空、master/worker报告与三阶段数量一致。
- 严格联合v019-verify-complete-phases.py原工具SHA3ad6c7f05943f36cea237330112bf7f2b309aabf7e549659eee5fbed3e661510；当前combined SHA44b04cdabe16014e9f0a8abd998825efb3e316148c46de77ae45632f8d0110ff。
- repo evidence/v020-complete-frozen-b99c3a1.json与Temp原审计逐字节相同；v020-final5-collection-summary.json绑定独立三收集原件、120新增分组及SHA。
- map SHA83ccb6a39a68a763a785062faf02aad3be2209b04bb26d078255d546da5fc475。当前快照再次与D-before全部614文件及17依赖相等，只追加文档。
- 保存docs-only发行源码提交，逐文件证明614验证源相等；干净git archive/EOL/BOM/完整Git blob纯审计之后再构建，不从dirty目录打包。
- 现有venv、SkipDependencies顺序full/lite；原生BT/JS、自检、临时GUI启停、原冻结17项和10辅助协议案例、每个ZIP文件/CRC/SHA、阶段源/产品/依赖一致后，才打tag并本地交付，不安装/推送。
- 旧六模型问题、HTTP/BT吞吐、首次表格取数及原始百轮资源趋势限制保持，没有全性能或native读屏器通过声明；代理额度仍不可用，本轮root执行。
- 0.21–0.30目标继续，无真实用户数据、账号、平台或现有安装变化。


## 发行源码归档纯审计通过与双构建启动

发行源码842d793768d9ca88fc64f877dfd4dd62a21079bd相对验证b99c3a1仅12个文档/证据文件，全部614验证文件完全一致。1102文件干净归档通过独立实际Git blob/EOL/BOM/AST审计；现有venv、SkipDependencies的full→lite顺序构建已启动，尚未包验收或交付。

- README/变更笔记/交接与完整双阶段证据提交后Git clean，先snapshot再git archive，没有从dirty目录构建。
- 另备新v020-release-checkpoint.py，真实源码/双阶段SHA、1102归档文件、614验证文件及12文档差异固定；仅准备未执行验收，不继承旧0.19交付事实。
- 干净包Temp/og/v020-clean-842d793-a：1102文件、54,516,750字节、555 Python AST及1 spec AST；1096个原Git blob精确相同，6个显式eol=crlf变换。
- 相对冻结的工作区原字节964精确、137仅CRLF→LF、1显式LF→CRLF；138项raw不同都有完整映射，不声称所有源码字节原样相同。
- 归档ZIP SHA f110ddb5fbbde2493c7e420a5ea68ecac25a06a18863259dd10e94c12e81acca；manifest SHA d9d39eda20a9627f00b1331289c3ddba6f521945e1bd660b412104cc230be248。
- 纯审计工具v3 SHA19966bec65da7d07e1812d6d2d3002a9493f9eb269171457a54405e02d1c6103，报告内auditor_origin字段是旧工具起源SHA，不能误作本次脚本SHA；本次实际工具已另行核实。
- 6项EOL/BOM/内容反证和8项参数边界全通过，无项目import/test/build；report本轮耗时7.603秒，验证map/head/combined SHA精确绑定。
- 构建目录Temp/og/v020-build-842d793-a，owned exec session20229；继续同一会话，full/lite不并行、不装依赖，不修改clean/src。
- 双构建通过再逐一原生BT/JS/自检及临时GUI启停、冻结17项、辅助协议10例；所有阶段源、产品、依赖保持，逐个ZIP文件/CRC/SHA核对后才打tag和本地交付。
- 当前没有0.20安装、推送、账号或真实平台操作；源码双阶段通过不代表所有原性能限制或真实平台可用性。交付后继续0.21–0.30。


## 0.20离线本地交付完成

v0.20.0已本地交付，源码842d793768d9ca88fc64f877dfd4dd62a21079bd，tag对象3ee0bfc5197b7aa9876d3b0240c53bc95e4f3c7e。full/lite、自检/BT/JS、离屏GUI启停、冻结16P/1原联网skip和10辅助协议案例均通过；全阶段源/产品/依赖稳定，所有ZIP文件匹配。未安装或推送，旧安装保留；总目标继续0.21–0.30。

- 交付目录Temp/og/OmniGrab-v0.20.0-delivery-20261113共7文件：full/lite ZIP、source ZIP、source-manifest、release-manifest、delivery-receipt、SHA256SUMS。每项已复制后再次SHA核验。
- README、0.20变更笔记及路线状态更新为已交付；源tag保持842d793，后续交付文档不冒充源码包的一部分，614验证源再核对未变。
- 新preflight校验器由原0.19完整只读checker复制并固定本轮真实事实，核对source gates SHA、1102归档/614验证文件、12docs差异。执行前修正旧preflight文件名短缀，原准备收据+v2校正收据保留，不涉及产品或验收条件。
- 完整源码6810=6506功能+304串行，6741P/63原skip/6旧known xfail，全部节点及三阶段核对；combined SHA44b04cdabe16014e9f0a8abd998825efb3e316148c46de77ae45632f8d0110ff。
- full构建57.734秒/173文件570208530字节；lite42.203秒/139文件306290366字节，SkipDependencies、临时配置、原source map不变。实际EXE SHA见packaging summary，与native/frozen/helper记录一致。
- 两个原生BT64MiB及JS探针、自检退出0；两个离屏GUI--tray/--quit观察正常exit0、不强杀、database quick_check=ok。冻结17节点16P/1原联网skip，三阶段各一次、正常unconfigure及空trace；不是新增完整native桌面/读屏器证据。
- 辅助协议每变体5例共10，正确请求exit0、布尔代次/超大参数exit2且stdout0，stderr0、owned退出、临时profile不变、未创建OmniGrab APPDATA。此范围是协议/配置/卷信息，不是native网络抓包证明。
- full ZIP239789309字节 SHA36d6ad427e969fb091e52a717931a054a84df249c042da66f5483d8efba71b8a；lite130032926字节 SHAec32b1c5d4fb80d0226457ffaaa9c1b731f608ac1a4a2f10a4ee2ca7ae635ae8。312产品文件内容/大小/CRC与构建及后续实物逐一匹配，ZIP无重复/越界/符号链接条目。
- source ZIP30261591字节 SHA f110ddb5fbbde2493c7e420a5ea68ecac25a06a18863259dd10e94c12e81acca；release-manifest SHA7502e0399c3e2f8c6b72fcb58e158972861fd4a4ba0e43b16c8a146446eadc0a；preflight SHA2569b0c2fc75c1c0c7482c89fd3c683bfbc9eb77af2819a3282ecaf69ea06f03。
- 保存交付证据文档提交并制作完整历史bundle/校验收据，再正式进入0.21：实际结果清单、只读文件检查、已确认改名跟随、去重解释、本机磁盘等待恢复。
- 六旧strict xfail未移除，原HTTP/BT吞吐、首次表格1ms与原始百轮趋势限制未消除；本版不声明全性能或新100轮通过。0.21按原轨迹实际修复后才迁移KNOWN。
- 代理仍额度受限，本轮归档/产品/ZIP为root用不同纯审计机制核对，没有新独立代理签字。未来0.21–0.30每轮继续实质功能、反例、审计修复、全套和可追溯交接；总goal active，无真实用户数据/账号/平台或现有安装操作。
