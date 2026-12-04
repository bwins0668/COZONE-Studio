# 0.21 根协调实施与审计

状态：0.21.0开发中；实际gallery双目录下载/重启/缺失和确认改名链已通过，改名相关最终71P；原核心/助手/结果视觉证据保留。实际跳过原因、同标题ID命名和超长路径检查链通过；原四磁盘模型已实修/迁移；首个完整功能A为6495P/3F/62skip/2xf，三旧消息兼容与独立复核两项已修，扩大定向314P；完整功能B为6499P/3F/62skip/2xf，字节/BT兼容与整次dry-run隔离再修，相关43P；完整C为6501P/1F/62skip/2xf，既有receipt线程收尾竞态已按真实屏障修复，相关47P；当前128新增待候选D完整双阶段/交付，舍入边界仍开放。已交付0.20证据保留；范围6093f03、核心6ec4fc1、助手f31ef2e、结果界面d35aef9。

范围见[v021-brief.md](v021-brief.md)，已有只读事实见[v021-file-flow-review.md](v021-file-flow-review.md)。先处理真实结果事件/持久化与身份绑定，再后台只读检查和懒GUI、确认改名、去重解释及原磁盘模型。代理额度错误仍在，本轮root执行，不宣称并发独立复核。

后续每个实质步骤追加原始运行目录、精确红/绿、源与依赖身份、未完成项，里程碑写不可覆盖events并重新生成交接。真实账号/平台/用户数据/现有安装禁止触碰。


## 完整断点与范围固定

交付证据文档提交bd2ae0a，完整历史bundle43,550,551字节、9refs verify通过，SHA b9b5e2ecb936b4fa61d68ffb5ebdf0109f72a2bb8559b0aca1bb71bc1b44391c。外部完整checkpoint绑定源码/交付/原始双阶段，没有活动测试或构建。0.21范围已写brief，产品仍0.20.0，未实施或宣称通过。

- 新增v021-brief明确四链：真实结果与只读打开、实际改名跟随、保存/跳过原因及原四磁盘模型修复；v021-integration标记真实起点，不重复0.19预览或0.20控制作为新成果。
- 明确有界记录与覆盖/重启/降级边界、原attempt身份、旧on_file兼容、后台路径检查独立协议、旧卷根helper合同不扩大、默认表行数和键盘/两主题DPI验证。
- 原KNOWN若实修须原轨迹strict XPASS后精确迁移，收集和联合审计只认可声明的一对一映射；剩余两个TAIL不改标签。
- 0.20全部证据已写至事件0066和对应发布/交付/打包JSON；bundle含bd2ae0a完整历史与v0.18/v0.19/v0.20注解tag，未推送。
- Temp/og/v020-delivered-checkpoint-20261113-1208.json绑定bundle大小/SHA、验证b99/发行842/docs bd2、6741P/63skip/6xf、614文件/17依赖及全部原始目录；新0.21规划文档和0067不在该bundle内，状态明确。
- 先实现真实文件事件的有界记录/序列化/owner绑定并保存红绿，再接明确路径后台检查与懒结果面板、改名/跳过解释、本机等待修复；尚无0.21产品变更或测试结果。
- 每步更新交接，完成同源完整双阶段及归档/双构建/原生/冻结/ZIP验收才交付0.21，再继续0.22–0.30。旧已交付代码和目录保留；总goal active，代理额度仍不可用，root继续。


## 结果事件核心与有界保存

0.21.0开发核心初步实现：保留保存/跳过/失败的原路径与attempt，支持可选tasks.json往返，32条/8KiB单任务规范JSON上限及队列快照结果附加值1MiB总预算。首2F、格式/容量2F、快照1F、空预算1F均保留并修复；最终相关173P/2原联网skip，尚无0.21整体完成或发行。

- 结果记录为冻结DTO，无文件系统读取；原on_file/索引/自动订阅接口不变。dry-run不入记录，BT transfer仅标记reported目录并合并同attempt重复心跳，不声称文件已完成。
- 原_run开始时固定owner/membership/epoch、State/Spec指针、URL/平台和input intent；六类变化的晚到真实管道事件不被新身份接收。旧State计数等旧行为不借此重写。
- TaskState末尾增加result_history，保旧位置参数约定；默认空数据序列化不新增字段，旧JSON读写原样。重启保留有限事件事实，不自动检查或认证文件存在。无DDL/依赖变更。
- JSON校验保留未知覆盖标志和未保留数，消息截取标明；不截短路径后拿它打开。先校验大整数范围再转float，避免损坏时间戳使整任务读失败；错误标志加入后重新检查字节上限。
- 300个长路径结果的原快照附加2339370字节，新增反例证明单任务上限不足。现快照优先近期手动/订阅，再批量驻留，结果值默认JSON编码合计≤1MiB，任务顺序与运行期历史不变；预算耗尽不遍历其余记录。首次快照修复漏了json引用，green-01实际1F/95P/2skip，随后改为纯模块同时返回值/字节数，原失败保存。
- v021-result-history-core.json逐节点核验9轮的三阶段、正常收尾、空trace、原始SHA、每轮源/依赖/HEAD稳定；不同红绿候选不混作冻结验证。
- 首轮两个实际反例0P2F，初修39P；边界轮9P2F，修后124P/2skip；快照上限1F，首次修复1F/95P/2skip，修后170P/2skip；空预算1F，最终173P/2skip（29.24秒、外层29.672秒）。
- 新增15项当前分组6功能/9真实进程串行，conftest仅追加新模块不改旧节点阶段；尚未完整collect。旧调度/策略/收尾/取消/归档、批量索引、readmission和0.20控制/进度/原生资源回归在最终175项组内。
- 子进程为自己创建的隔离Python脚本，经生产spawn/feed/iter_events/wait并写临时字节，未请求真实平台；不是实际OmniGrab CLI、gallery或BT内核下载证明。预算长路径仅数据，不是长路径磁盘证明。
- Ruff/diff检查通过；无需增加依赖或触碰真实账号/用户目录/旧安装。代理仍额度不可用，本轮root执行。
- 先保存本核心代码和交接提交，再实现独立的有界只读路径检查协议/后台生命周期与懒结果面板；旧0.19卷根helper合同不可扩大。
- 结果UI须区分当前/前次attempt、重启前记录、超限或旧版未记录；空记录不等于没有文件。接已确认改名映射、实际引擎去重解释及真实长路径/失败/取消/写失败链。
- 三STALE与LOWER原strict反例仍未修，两个TAIL也仍在；按brief真实修复再精确迁移原四case，不降断言。
- 之后完整同源双阶段、归档/双构建/原生与冻结/ZIP/交付再推进0.22–0.30。当前所有0.21产品更改尚未完整验收，没有新安装/推送/账号或真实平台访问。


## 独立路径检查与整请求期限

独立result-path-helper和严格DTO已实现，显式检查一条记录路径；默认不stat、不创建/打开目录或读取内容。后台服务复用原有界进程传输而保旧卷根协议。初始83P、控制器93P；新增Popen返回延迟1F，补GUI层整请求期限与晚结果封口后相关109P。新增累计58项当前30功能/28串行，仍未完整collect或0.21验收。

- 新协议固定request id/generation/path/期待类型与显式inspect标记，65,536字节线协议上限，严格bool/整数/有限时间与状态一致性校验；空文件present不等于内容完整，类型改变单列，错误/权限/超时不伪称缺失。
- 新CLI分支早于updater/settings/Qt bootstrap，stdlib-only worker只stat当前路径；默认unchecked和不支持路径无I/O。Python审计阻止socket客户端、子进程和startfile，但不伪称阻止OS层UNC访问；真实UNC未访问。
- 原_ProcessService仅增可选失败/解码/匹配/分配hook，默认旧协议逻辑不变。新Controller一活动进程+一最新待查，支持按原句柄停止、最新请求/路径/类型匹配、Qt排队结果、取消/关闭不等待，并可使用现有Scheduler Job Object。
- 实际出生子进程但Popen包装返回延迟时，原服务期限尚未开始，新增真实子进程屏障1F。新控制器精确定时器从提交起结束UI请求并取消服务；后台仍等原handle返回后终止回收，不把timeout说成已退出，迟到结果不替换未知。
- 仅新0.21 deadline测试把“收到timeout”和“观察清理退出”分开等待，表达上述真实两阶段；原0.19测试/断言/时限完全未改。新controller销毁/取消停止计时器，未知响应不携带伪造checked_at/size。
- v021-explicit-result-probe.json核验4轮三阶段、正常退出、空trace和每轮源/依赖/HEAD前后相同；base HEAD6ec4fc，当前新代码仍待提交，不混作冻结全套。
- core/CLI初始83P/5.87秒；控制器93P/6.81秒；launch deadline 1F/1.18秒；修后合组109P/7.53秒（外层7.969秒），含原0.19三模块51项、结果核心15项及新检查43项。
- 源CLI8例阻止settings/updater/PySide6导入，三重临时profile目录前后完全相同；明确文件/缺失/类型改变/未检查，以及bool generation/额外字段/超大请求/额外argv拒绝exit2无stdout/stderr。
- Qt检查测试限定Python stat不得在GUI线程调用，实际助手读取临时已知6字节文件，事件循环继续；另覆盖超时清原子进程、60次请求合并、错路径/类型/伪造/超大响应、分配hook异常可恢复及Popen期间关闭/超时。
- Ruff及diff检查通过；未安装依赖、未触真实平台/账号/用户数据或现有安装。
- 保存此节点后接MainWindow持有的单一Controller与懒ResultDialog：关闭面板只cancel、主窗退出close，重开不得增加后台服务；提供sched._job，实际按钮/键盘/窄屏/DPI验收。
- 结果列表固定任务/原attempt与记录快照，显式刷新、主动检查、复制和准确打开既有位置；不能fallback当前根、mkdir或执行下载文件。空记录/超限/重启/不同尝试须说明覆盖边界。
- 实际已提交改名跟随要捕获原记录引用/任务归属，避免改名中晚到新文件被旧映射接管；原路径与更新位置明确。实际引擎删除记忆解释、真实长路径和原三STALE/LOWER模型仍待做。
- 然后完整同源双阶段、精确KNOWN迁移证明、归档/双构建/旧新helper冻结/原生/ZIP验收与交付，继续至0.30；当前不是0.21完成。


## 结果界面与身份提交边界

结果窗口接入任务操作面板底部和任务右键；默认不检查/不造目录，只有显式检查确认对应类型存在才打开原记录的父目录/目录。主窗复用唯一检查Controller，关闭重开不增服务。新增入口1F、真实菜单身份4F、构建/刷新2F、菜单构建1F均修；最终相关123P。另保一轮菜单夹具未截获导致原180秒超时/强退AV的不完整记录，未当作完整门禁。

- 窗口固定原任务owner/membership/epoch、Spec指针、URL/平台/intent与记录快照，区分当前/较早/历史尝试，显示保存/跳过/失败/目录报告、完整可复制路径、未保留数与覆盖不完整。零记录解释未知而非无文件。
- 显式检查使用主窗唯一Controller并提供现有sched._job，切换记录/任务取消旧请求，关闭窗口只cancel、主窗退出close。真实文件检查后仅打开原记录既有父目录/目录，源码不调用旧mkdir/fallback入口，也不执行下载文件。
- Shared ResultOwnerRef纯运行期.matches校验State/Spec身份及全部范围字段；用于原文件事件和UI三个提交边界。右键前固定ref，窗口构建后再验ref，刷新也沿用原ref，失败保旧快照或不打开；不因同ID或同对象新attempt接管。
- 结果入口在既有lazy操作面板footer，不增加默认主窗行；只读表、全文说明与按钮有可访问名称，Tab离开表与正文、CtrlEnd读尾、Esc只关闭结果。当前尚待截图/尺寸审计，不能据此称布局全部通过。
- 新增测试夹具直接替换原QMenu.exec未截获native菜单，回溯到原_context_menu直到原180秒case期限，强退时Windows AV；换为既有模式QMenu子类。QUrl路径用Path身份比较而非斜杠字符串，键盘先等待真实激活窗口；这些是新harness修正，不假称产品修复。
- evidence/v021-result-ui-scope.json核验8个完整红绿轮及1个不完整轮；完整轮逐节点三阶段、正常finish/unconfigure、空trace、源/依赖/HEAD稳定。当前base f31ef2e、产品代码尚待提交，非冻结门禁。
- 入口red 1F→相关51P；scope red-02完整7P5F，其中4真实身份+1焦点未等待；同源同步焦点隔离1P；提交竞态2F；scope green01 122P；菜单构建1F；最终green02 123P/15.89秒（外层16.360秒）。
- 不完整scope-red01：12收集、6开始、5三阶段完成（4P/1路径分隔符harness F）、1call未完成、6未开始，exit3221225477、外层185.234秒、trace以Timeout(0:03:00)开头、无正常finish/unconfigure；父300秒期限没有触发。所有原件保留，不计完整执行。
- 真实临时5字节文件检查/复制/父目录目标与删除后missing禁用、换任务丢旧返回、12次重开共享一个延迟出生子进程、同ID换对象、五类菜单过期、构建/刷新屏障、长字面路径与键盘均在最终组内。QDesktopServices已替换为观察器，未真的打开文件/Explorer。
- 累计73新增当前分组30功能/43串行；新UI模块在首个全候选收集前明确串行，未改原节点/阶段、旧断言或超时。旧队列/任务控制/托盘筛选50项保持通过；Ruff/diff检查通过。
- 保存本节点，执行480逻辑高/两主题/100%与150%实际PNG及几何/焦点QA、原14/13/8默认可见行断言，不加时或减断言。新CtrlEnd测试生产者应在live windowHandle上显式释放Control，防止跨case修饰键遗留。
- 接实际gallery/HTTP文件事件→记录→检查→重启链；真实应用内改名只在已提交后按预捕获记录/身份映射，避免晚到新文件被旧映射接管；保存/删除记忆说明与真实长路径仍待。
- 原三STALE与LOWER strict案例未修，两个TAIL保留；之后声明一对一迁移、同源完整双阶段及干净源码/双构建/原生/旧新helper冻结/ZIP交付再推进后续版本。
- 无账号、真实平台、用户下载数据、安装、依赖或推送改变；代理仍额度不可用，root继续至0.30，当前0.21未完成。


## 结果视觉与默认行数审计

结果界面两主题、DPR1/1.5已通过几何与实际键盘检查；最终20张PNG全部实际打开查看。主窗1000×480、面板820×260、结果/空态720×480、任务变化窄窗420×480，按钮完整可见、长字面路径可读复制。原默认14/13/8任务行断言两缩放均原样通过。当前仍非0.21整体或原生桌面验收。

- 新增结果视觉模块首个全候选收集前明确串行，保主窗默认布局，检查默认不启动helper。每主题捕获main/operations/results/narrow-stale/empty，DPR1/1.5各10图。
- 人工查看初始DPR1十图发现空态标签被纵向分散，已将说明顶部对齐并只把弹性空间给空态区域；保持底部操作固定。非功能失败，不虚构红测试；初始几何6P+6P原样保留，修改后扩大到全15项结果UI+原3行断言+2视觉。
- 新UI键盘测试的CtrlEnd生产者在live windowHandle上finally释放Control，防跨case修饰键残留；键盘断言不减、旧测试不动。两主题验证CtrlEnd到全文尾部且光标可见，再CtrlHome返回。
- v021-result-visual.json核验四个完整运行逐节点三阶段、正常finish/unconfigure、空trace、源/依赖/HEAD稳定及20个最终PNG原始SHA、IHDR物理尺寸/逻辑尺寸与DPR相符。
- 初始DPR1 6P/2.50秒、DPR1.5 6P/2.52秒；最终DPR1 20P/5.52秒（外层5.937），DPR1.5 20P/5.45秒（外层5.890）。每最终组含新结果UI15项、视觉2项与旧行断言3项。
- 最终图目录Temp/og/v021-result-visual-dpr1-02/runtime和v021-result-visual-dpr15-02/runtime全部20图已实际查看；主窗无横向滚动，footer操作rect均在视窗且有accessibleName，空记录解释未知，过期范围禁刷新，默认helper启动数0。
- 当前新增视觉2项，累计75项的新阶段归属待最终完整收集实际确认；旧节点/断言/阶段及全部六strict xfail未改。
- 这是离屏Qt和合成数据/键盘，不是native桌面、读屏器、实际长路径落盘、真实平台或账号验证。
- 保存此节点后接实际引擎+本机HTTP下载→多目录记录→当前位置检查/设置变更/重启与缺失链，再接已提交改名、实际删除记忆/跳过解释与真实长路径。
- 三STALE和LOWER原strict模型仍未修；实际修复后保原轨迹并精确迁移。两个TAIL和既有吞吐/冷表格/百轮趋势开放项仍保留。
- 完成同源完整双阶段及归档/双构建/原生/旧新helper冻结/ZIP交付才完成0.21，继续至0.30；无安装、推送、新依赖、真实用户数据/账号或平台请求，代理仍不可用。


## 实际工作进程、双目录结果与重启

新增端到端验证使用实际PinterestEngine/gallery-dl、生产调度/CLI工作进程和本机HTTP：一个作者任务下载两个画板文件，结果窗口主动检查、设置根改变、保存重启后准确恢复，删除自己的第二个文件后显示缺失。未访问真实平台或账号。

- 新增test_v021_result_e2e，只复用旧world夹具，不调用旧测试函数；新模块收集前明确串行。
- 固定原事件路径与attempt，检查前助手启动数0；拦截QDesktopServices仅观察真实父目录目标，不执行文件或打开Explorer。
- v021-result-real-e2e-01：1P/2.55秒，外层2.984秒；逐节点setup/call/teardown、正常finish/unconfigure和空trace核验。
- 两个目录下载字节与本机HTTP响应完全相同；修改设置根不创建新目录，重启无下载请求，原TaskSpec根与ResultHistory完整保留，来源转为历史记录。
- 自己创建的第二个文件删除后missing、禁用打开、复制原路径；恢复及主动检查均无新平台HTTP。evidence/v021-result-real-e2e.json保存原始文件SHA和运行身份稳定事实。
- 累计76项新增尚待完整收集；已确认改名映射、去重/删除记忆准确解释、真实长路径和三STALE/LOWER修复仍待。
- 完成同源完整双阶段、归档/双构建/原生/旧新helper冻结/ZIP交付才完成0.21；继续推进0.30。代理额度不可用，未宣称新的独立并发审计。


## 已确认改名与位置跟随

任务结果已跟随应用内已提交的同盘文件夹改名：改名前固定任务归属与原事件对象，仅文件系统及资料库成功后更新；原始下载路径保留并显示。实际下载→收藏/标签→改名→主动检查新位置链通过；冲突/占用/权限/库回滚/捕获失败不更改位置。最终相关71P。

- ResultRecord增加可选original_path，旧默认JSON不变；原路径与更新路径共享原32条/8KiB和全队列预算，长路径超限明确计入未保留数。
- Scheduler.prepare_result_relocation在锁内捕获精确记录引用、State/Spec/membership/epoch/URL/intent；后续结构相等但晚到事件不被采纳，重复应用旧计划不再映射。
- LibraryDialog新增可选prepare_result_move，MainWindow传实际Scheduler；捕获失败在文件操作前拒绝，只有relocate返回ok后提交结果映射，后续账号/订阅附属工作不决定已经提交的改名事实。
- 首轮8F为新功能不存在；green-01实际28P/2F，两项是新夹具错误：fresh_appdata本就创建appdata、初始任务尚无_attempt_epoch。调整为比较原目录集合和getattr初始0，未修改旧测试或产品断言。
- green-02 65P/10.77秒；补五类original_path校验和长路径数据预算后green-03 71P/10.49秒（外层10.922秒），逐节点三阶段、正常finish/unconfigure、空trace、源/依赖/HEAD稳定核验。
- 14项纯结果映射、5项真实临时文件/SQLite拒绝回滚、新实际gallery改名E2E和旧library_relocate全组、结果UI等包含在最终组；相同ID换对象/成员关系/Spec/epoch/intent/URL均拒绝旧映射。
- 实际loopback下载字节改名后保持，收藏/标签/item ID保持，另一画板不被移动；旧打开结果快照保持原记录，显式刷新后说明原路径并只打开确认的新父目录。QDesktopServices是观察器，未执行Explorer。
- evidence/v021-confirmed-result-relocation.json保留全部四轮日志/三阶段/源快照SHA与完整节点；Ruff/diff通过。上轮handoff render实际写完后cp932终端print失败，本次-X utf8重新渲染，不把终端错误隐瞒为成功命令。
- 累计96新增当前44功能/52串行，待完整collect；去重/删除记忆准确解释、实际长路径落盘与三STALE/LOWER strict案例仍待。
- 默认结果窗口与旧目录打开约定不混同；只跟随应用内确认改名，不扫描或猜测外部移动，回滚失败返回未知时不假称同步成功。
- 同源完整双阶段、归档/双构建/原生/旧新helper冻结/ZIP验收后才交付0.21，继续至0.30；未访问真实账号/用户数据/平台、未安装或推送，代理额度仍不可用。


## 跳过原因、命名及实际长路径

实际gallery工作进程复现删除记忆跳过被提示为已存在，现使用原决策生成准确原因；已存在/零字节/删除保护/单作品恢复的布尔及副作用合同保持。真实同日同标题作品保留不同ID路径和各自字节，无凭空宣称通用碰撞漏洞。实际超过260字符文件已落盘却检查不到的问题，经原助手请求修复并通过。

- base.existing_reason保留旧exists/stat/skip_deleted检查及revival副作用，file_exists继续返回bool；MediaDownloader、gallery原生及fallback、DASH和yt-dlp普通结果区分删除记录或未知来源跳过。
- 明确原因的skip消息仍是原file事件，计数/接口/删除记忆不改变；原dry-run和部分既有统计文案未整体改写，不夸称每个历史跳过都已具备精确原因。
- result-path-helper对Windows≥260字符的已校验普通绝对路径，只在后台stat调用内部使用规范化扩展写法；界面/协议/复制路径不变，无额外resolve/目录创建/读内容/注册表变更。
- 首个真实删除记忆反例1F→相关45P/1原skip；较大组116P/1F/1skip，唯一失败为新长路径测试自身普通Path读取；改用扩展写法核实实际字节后，进一步在真实GUI检查断言1F，证明产品助手确未正确确认该已存在长路径。
- 助手修复后相关102P/1原skip/25.62秒（外层26.078），含5条实际CLI/gallery结果E2E、43助手契约/进程/控制器及旧gallery/增量/字节/删除保护；全部正常收尾、空trace。
- 现有下载/分块完整性模块在较大组中完整通过，原73.98秒组仅新长路径测试自身read失败；没有把失败轮计为通过。另六类原语义矩阵及旧引擎套件44P/2原skip/3.18秒，真实平台联网未执行。
- 实际gallery删除记忆场景两次skip但媒体CDN请求0，现存字节和原删除标记不变；主动检查分别present/missing，缺失禁用打开。原IGNORE_DELETED恢复记录行为及零字节不当完成的语义保持。
- 实际相同标题/日期/作者/画板的两个作品ID输出各自不同响应字节；无需修改已有含作品ID命名规则。长路径完整事件/字节/显式助手present/复制一致；这不是UNC或原生Explorer长路径打开验证。
- evidence/v021-file-outcomes-and-long-path.json核验六轮原始节点与SHA、正常finish/unconfigure、源/依赖/HEAD稳定；Ruff/diff通过。
- 当前累计105新增，预期50功能/55串行待完整collect；原三STALE与LOWER strict模型仍未修，两个TAIL也保持。
- 仍需磁盘模型实际修复、原轨迹strict XPASS与精确KNOWN迁移、同源完整双阶段、干净归档/双构建/原生/旧新助手冻结/ZIP交付。
- 0.21未交付，继续至0.30；无真实平台/账号/用户下载数据/旧安装改动、无依赖安装或推送，代理额度不可用，root执行。


## 原磁盘模型与精确节点迁移

旧盘episode无任务等待时清退其disk_waited/disk_hit，保留别盘等待；降低保留空间后，原保留空间检查拒绝的已知大小文件按新余量逐项检查，不继续挡在小时等待。原三STALE/一LOWER实际4F后两次原样strict XPASS，逐字迁移原配置/动作到硬回归。扩大审计发现并明确保留已有舍入边界，最终相关186P及1000条mix2完整通过。

- 新增_retire_disk_shortage共用清理逻辑；_shortage_over仍只表示空间恢复/实际写入后结束，idle退场不调用它，不把撤销等待说成磁盘恢复。
- 所有big保留空间拒绝保存可读的文件大小；仅reserve降低、已知全部待查大小、盘可读的原big/blind等待转逐文件判断，释放放得下的，保留其他文件/盘/根离线/未知和真实ENOSPC保护。
- test_disk_model原四元组AST完全一致，旧REGRESSIONS字面量不变、原KNOWN strict函数/随机生成器/断言不变。回归入口临时硬化其名称，保原断言；空KNOWN不制造额外skip节点，两个TAIL未改。
- 原4case --runxfail：4F；初修保原strict：4个XPASS(strict)；迁移后扩大组185P/1F，暴露复用_shortage_over被旧模型恢复语义观察器视为back。按语义分开idle清理，原观察器/断言不动→186P。
- 候选最终产品再次临时使用原fdb34a7完整test_disk_model字节，原四case4个XPASS(strict)；finally恢复完整迁移候选并校验字节一致。随后最终相关186P/17.43秒（外层17.907），全三阶段/正常退出/空trace及源/依赖/HEAD稳定。
- 六项新增直接生产调度器验证另一盘仍等待、已知文件逐项释放，以及未知大小/未知余量/真实写满/根离线保护；新设置不清平台冷却、平台暂停或队列暂停。旧disk_guard/contract_local/local_wait及原模型组保留。
- 首次mix2 1000请求实际遇到两处原LOWER舍入边界后按原测试逻辑提前停止（1F），不能称1000已跑完。原LOWER soft本就包含该边界，恢复其全局既有分类，同时所有固定case始终临时硬化LOWER；STALE_RK在随机探索保持hard。第二次mix2种子1019000–1019999实际完整1000条通过（1P/15.07秒，外层15.516）。
- v021-disk-node-migration.json逐条保存旧→新节点和tuple AST SHA，原模型模块/函数/旧断言身份核验；v021-disk-wait-repair.json保存8轮全部原件SHA及精确结果。Ruff/diff通过；0.21仍待整版门禁。
- 累计111新增，预期56功能/55串行；原6810个节点仅声明4个known→regression精确映射，待完整collect确认。原6xf现在应仅保留2TAIL，不可简单取消旧xfail集合检查。
- 需升级候选收集/联合审计器只接受上述4迁移、完整同源双阶段、归档/双构建/原生/旧新helper冻结/ZIP交付。
- 接近四舍五入余量阈值仍可能等待，原LOWER随机soft与BAND_HOURLY保持，不宣称全部LOWER语义解决；README开发段明确。未触真实账号/用户数据/旧安装/真实平台，代理额度不可用，继续至0.30。


## 完整收集与首个功能门禁

cfafea4干净候选独立三次完整collect：6921=6562功能+359串行，原6810节点仅4个已审计KNOWN→REGRESSION一对一映射，新增111=56功能+55串行，其余旧节点阶段不变。631文件/17依赖固定；功能门禁A已启动，仍在运行，不称通过。

- v020收集与v019联合审计器原件保留，派生Temp v021工具仅接受四个固定label/节点映射与原tuple AST；校验候选/原模块SHA、原REGRESSION字面量，逐阶段旧节点经映射加明确新增后必须等于完整节点集合。
- 新联合审计器基线继续要求原六xf，当前要求仅余两个TAIL；源模块SHA同时绑定原双阶段及新双阶段，当前mapped新case必须是正常硬回归，不能用改变旧skip/xf分类放宽门禁。
- 准备只收集12个新模块实际111项，按预声明模块56功能/55串行；正式all/functional/timing三次collect无执行、三份正常finish/unconfigure/空trace、源/HEAD/依赖前后稳定。
- 正式候选cfafea465fa0f553168803d9c2d09c971c54a9f0，631验证文件，map SHA b9fe07b672d3097702c6404316cc110717e689efaa0f6b272dfe0b159f931a15；全部17依赖required==installed。
- 7种缺项/重复目标/改label/改原元组SHA/改候选模块SHA/改原模块SHA/串向其他节点均在pytest collect前拒绝；Temp/v021-migration-negative-01/receipt.json保存精确拒绝日志SHA。
- collector SHA386cf5c032cc2cebd6cfa8df306de0205607bbf58fb94b8cfa457489b65ff253；联合checker准备稿SHA4c9549a483761551717211affe37e101772d99fc241474f8fb109061e6507e48，后者尚未针对完整0.21门禁运行。
- 原始v021-collection-final1/verified.json和仓库evidence/v021-collection-summary.json绑定collect原件SHA；v021-functional-a以原10worker/loadgroup、case180、整体1800秒启动，无源码/测试/工具或HEAD在运行期间更改。
- 功能A正在运行，之后同源串行359及联合原始证据审计；没有结果前不得算整版通过。等待期间仅准备Temp打包/助手验收工具与追加未提交交接文档，不改冻结源/HEAD。
- 完整同源两阶段通过后再归档/独立源码审计/双构建/原生/旧新helper冻结/ZIP交付0.21，继续至0.30。舍入、两个TAIL和已披露性能开放项保留。
- 无真实用户数据/账号/平台、安装/推送或新依赖改变；并发代理额度仍不可用，本轮root执行，不宣称新的独立代理签字。


## 独立复核修复与功能A兼容审计

独立架构代理在cfafea4只读确认改名缺少周期保存触发，并提出emoji UTF-16边界；root实际两条反例2F后修复。功能A完整6495P/3F/62skip/2xf，3F均是原引擎精确旧消息契约；保旧测试/消息，增加可选解释字段给新结果清单，扩大组314P。新整版候选尚待收集与门禁。

- 架构代理从pending_init成功启动，只读复核，无测试或文件更改；另两额度错误代理不因此恢复。独立报告v021-independent-review.md保存边界与原发现。
- 已提交改名实际有变化才替换历史并在锁外on_change；GUI保存签名包括不可变ResultHistory，非force周期保存可落盘，重复旧计划不发无变化事件，原callback异常不撤销已提交文件/索引事实。
- helper长路径阈值按UTF-16码元；完整emoji原路径字符数<260但UTF-16≥260的真实gallery下载/字节/显式检查通过；只改元数据助手内部拼写。
- 真实Emitter.existing_skip保原status/path/msg和计数，另带skip_explanation；SideEmitter继续listing=False，三参数旧适配器仍兼容。新结果清单优先取该解释，旧日志/旧断言不变，未清删除记忆。
- 功能A cfafea4完整6562项：6495P/3F/62skip/2xf/20warnings/293.57秒，外层294.078；11进程正常结束、全部三阶段/空trace、源/HEAD/依赖稳定，经v021 checker inspect_phase精确原始证据审计。3F来自test_integ_engines的gallery fallback/yt-dlp/B站直连删除跳过消息。
- 新非force改名保存与emoji助手2F/17.31秒，均是真实路径/SQLite/工作进程/GUI而非合成断言；修后相关113P/1原skip/15.61秒，扩大新协议/映射/改名/真实结果/UI/原引擎与v013/v014契约314P/39.79秒（外层40.265）。
- 改名通知断言锁外执行且重复计划0通知；新4个协议节点覆盖主/side事件、原三参数适配、旧file不增加字段。原test_integ_engines整文件SHA与功能A源快照完全相同，三个旧断言未改。
- 证据v021-independent-review-repairs.json保存三轮原始SHA、逐节点正常生命周期、独立角色及功能A完整审计；Ruff/diff通过。
- Temp新增冻结result helper准备稿28例，含full/lite的中文/空/缺失/目录/类型改变/BMP长路径/emoji UTF-16长路径/未检查UNC/无效协议/额外argv，源/产品/三重临时profile及两个扩展路径文件显式SHA；仅准备，尚未构建或运行。
- 累计117新增预期60功能/57串行；重新干净收集应6927=6566功能+361串行，4个精确迁移保持。源/测试已更改，旧功能A不能作新候选通过门禁。
- 重新冻结完整双阶段、联合证据审计、干净归档/双构建/原生/冻结17旧case与旧卷根/新结果helper、ZIP交付后才完成0.21。
- 舍入、2TAIL和既有性能开放项保持；无真实账号/用户数据/平台/旧安装或依赖/推送改变。继续至0.30，不以定向绿色结案。


## 整次试运行模式与字节兼容

功能B完整6499P/3F/62skip/2xf，原普通已存在新增冗余字段破两条字节pins、保存签名末项破BT合同；旧测试未改，现保普通事件字节与BT末项。另实际整任务dry-run skip及选项晚变反例4F/1P，经出站选项快照隔离修复；扩大43P。独立架构代理只读复核最终小批无新可证实问题，尚待候选C整版门禁。

- existing_skip仅在解释不同于旧已存在消息时发skip_explanation，普通文件事件继续字节相同；删除/未知原因的新解释仍到结果清单，原status/msg/计数/side listing不变。
- _save_signature将ResultHistory放在BT xfer前，保其结构性dirty作用与原sig[-1]合同；仍不在GUI序列化历史JSON或读磁盘。
- _run完成slow/仍然继续调整后复制TaskSpec/options并固定实际发出的dry_run布尔值；新file和folder记录均按原attempt模式处理，既有State/Spec owner校验和原on_file接口行为保持。
- 功能B49aea83完整6566项6499P/3F/62skip/2xf/19warnings/218.27秒，外层218.750；11正常进程/三阶段/空trace及源/HEAD/依赖稳定，经准备的严格checker完整原始核验。原三失败测试文件SHA保持，断言不删不改。
- 真实gallery/CLI dry-run已有+删除记忆和2MiB大小上限skip，均不会写新媒体却原会进history；合成真实管道分别测试发送后live options翻转、file/folder模式，首轮4F/1P/3.33秒。
- 最终43P/16.79秒（外层17.266）：含上述5项、新事件/实际结果/改名/协议/历史及原完整v018字节对照函数、v016 X/TikTok pins、原暂停BT保存签名断言；Ruff/diff通过。
- 独立代理先确认生产链，再只读复核最终guard/选项快照、普通字节字段抑制和签名排列，没有运行测试或改文件；报告v021-independent-review.md追加，原件evidence/v021-dry-mode-and-byte-compatibility.json。
- 当前122新增预期60功能/62串行；新候选完整collect应6932=6566功能+366串行，632验证文件/17依赖。四精确KNOWN迁移保持；旧A/B均不可作最终通过门禁。
- 保存此候选后重新收集/功能C与同源串行，再联合证据审计/干净归档/双构建/原生/旧新helper冻结/ZIP交付0.21。
- 原舍入、两个TAIL及旧性能开放项保持，无真实用户数据/账号/平台/旧安装、依赖或推送改变；继续至0.30。


## 候选C冻结门禁

干净候选ea238af完整三次collect6932=6566功能+366串行，新122=60功能+62串行；旧6810仅四精确KNOWN迁移，阶段/旧skip契约保持。632文件/17依赖已固定，功能C以原10worker/180秒case运行；没有通过前不混用旧A/B或定向绿色。

- v021-collection-final3与evidence/v021-final-collection-summary.json绑定完整节点、四迁移、原始SHA、三个正常只收集进程与清楚新增分组。
- 冻结期间不改源码/测试/工具/HEAD；仅准备Temp冻结验收和追加未提交文档。下一版订阅链只读分析分配给独立架构代理，无测试/Qt/源码写入，与功能门禁并行。
- 候选ea238af7bc4497797143d4218a3bf8bb024a8e47，632验证文件map SHA6034d0e2ba4008ffb7ef540d33391b56bab982f664d1c43ccc943269a87ddae1，17依赖required==installed；all/function/timing无交集/缺选/重复，旧节点经精确映射与预声明新节点集合相等。
- 新模块单独预收集13个、122项，60功能62串行；正式collect不执行case，正常finish/unconfigure和空trace、源/依赖/HEAD稳定。收集/checker工具未改，沿用已负向验证的精确迁移checker。
- 冻结新结果helper准备稿SHA2cb56b7da179acd000bca6a61fb1b55830fb1dfc41a9beec8dda7764e719fc6c；仅自己创建的长路径/emoji/短夹具布局已验证，原件Temp/v021-frozen-helper-fixture-prep-01/receipt.json；未运行助手/冻结EXE，仍待真实构建。
- 功能C目录Temp/v021-functional-c，原case180/整体1800秒，不与其他Qt/测试/构建并跑。当前仍在执行，无完整C门禁结果。
- 继续观察功能C到正常结束，成功后同源串行366和联合原始证据审计；失败则保完整原件并修复重新冻结。
- 两阶段通过后独立归档/干净源审计/双构建/原生与旧冻结17节点/卷根助手及新结果助手28例/ZIP验收才交付0.21，再推进0.22–0.30。
- 保舍入/2TAIL/已披露性能开放项；不碰真实账号/用户数据/平台/旧安装，不安装依赖或推送。


## 旧问题详情线程收尾审计

功能C完整6501P/1F/62skip/2xf，原问题详情case在结果done与线程finished间提前宣告空闲，紧接读取被共享忙锁拒绝。原文件与v0.20交付源码SHA相同，真实QThread屏障2F/2P复现；按每worker结果/退出双条件及单次回收修复，相关47P。旧用例、断言、阶段与时限保持，尚待新完整门禁。

- ReceiptDetailsDialog捕获每worker状态；done/finished任意先后都保self及bulk槽至结果回调完成，finally统一清槽和release_once。实际工作线程未结束时不说空闲，不让下一次读取/分页误判忙碌。
- 关闭标abandoned并断结果，非阻塞回收一次但共享槽保留到原线程finished；finishing保护回调中close重入，异常仍finally清槽，可再次操作。原页面/原片段/导出/修正callback经独立只读核对无需立即重入本窗口_job。
- 新增6项真实QThread/SQLite边界测试，首次完整收集前仅追加新模块为串行；原失败case仍原功能阶段，不加等待、不减断言、不移串行。v022订阅链只读准备另存文档，无订阅源码实施。
- 功能C ea238af完整6566项6501P/1F/62skip/2xf/20warnings/282.94秒，外层283.485；11进程正常finish/unconfigure/全部原三阶段、空trace、源/HEAD/依赖稳定，严格inspect_phase核验保存v021-functional-c-audit.json。
- 原失败summary确为“正在处理本次操作，请等待或先取消；输入内容保留。”而非“完整”；receipt_details源SHA与v0.20源码Git blob相等，原test_v019_receipt_gui整文件SHA与C快照相等，不把它说成0.21新引入缺陷或掩盖为随机失败。
- 新屏障red2F/2P/0.95秒，明确done先到仍在run与finished先到结果迟投；关闭有/无done原边界为2P。修后相关45P/15.31秒，新增callback中close/ValueError、错误后再试与每worker单次release后47P/17.16秒（外层17.687），原GUI/实际工作进程E2E/收据core全保。
- 独立架构代理只读确认竞态与两阶段方案、任意次序及关闭/回调路径，无测试/改文件；其指出的callback内部close/throw覆盖缺口已由root加真实QThread两项测试通过。Ruff/diff通过，原件evidence/v021-receipt-worker-finish.json。
- 累计128新增预期60功能/68串行；新候选完整收集应6938=6566功能+372串行，633验证文件/17依赖。四精确KNOWN迁移保持；A/B/C失败完整保留，不能计最终通过。
- 保存干净候选后重收集/功能D及同源串行，严格联合证据审计，再归档/双构建/原生/冻结与旧新helper/ZIP交付0.21。
- 下一版v022-readonly-preparation为独立只读候选方案，先0.21交付；原舍入、两TAIL、性能开放项保留，不碰真实账号/用户数据/旧安装、真实平台或依赖/推送。

## 最终源码冻结与完整门禁（2026-11-13）

本节取代上面历史候选中的“正在跑C”和预测计数；失败原件保留。

- 最终验证 HEAD `500c367cdf6eb8d8134dda633aec1d49be829b7e`，643 验证文件 map `2c4308ff1606d1797e00f654573df0ced787879f62441947942bc2c37a75467f`，17 锁定依赖版本相符。
- 真实收集 7085 = 6662 功能 + 423 串行；新增 275 = 156 功能 + 119 串行。0.20 节点仅精确迁移原四个已修模型，其余节点/阶段不变，无交集/重复/遗漏。
- 功能 F 完整 6598P/62skip/2xf/20warnings/218.68秒（外层219.219）；串行 B 完整422P/1skip/6662deselected/4warnings/985.66秒（外层986.078）。合计7020P/63skip/2xf。
- 严格联合核验原raw summary、全部worker/master节点与阶段、正常finish/unconfigure、直接读取所有native trace为空；两个阶段及收集始终同HEAD/map/依赖。与0.20基线的原skip、精确四迁移和两TAIL分类一致。
- 联合报告 `evidence/v021-complete-source-gates.json` 与外部原件字节相同，SHA256 `710ac2382884d708717b44239e40f802ec7bf27949d5ceac476cbf3e9e5cac7e`。原件为 Temp/og/v021-complete-frozen-500c367.json。

### 后续审计实修范围

- 目录同名exe替换的默认处理器分派风险，用无效临时文件和观察器真实红2F；新入口改为独立后台进程的 Windows 专用选中接口。相关172P，最终两主题两缩放各23P、28PNG逐张查看；真实正向Explorer显示仍未执行。
- 串行A完整419P/2F/1skip：两个历史Flow当前侧混入新增结果字段。仅其Scheduler实例的历史producer严格投影，原9测试/340断言AST全保，保存35份raw/legacy对照、119个历史字段行；两个完整历史模块9P。
- 独立实际当前下载→真Git v0.13 GUI写盘→当前GUI恢复，不使用投影。完成任务核心JSON值/类型及两文件SHA保留，新历史被旧reader丢弃，新UI显示未知；规则+全部实际E2E37P，追加严格类型1P。仅覆盖该完成任务样本，不扩大为全状态回退保证。
- 功能E完整6585P/1F/62skip/2xf，BQ原文件与v0.20同源：同刻暂停原因反序。两个写入口共用原事务MAX+nextafter插入，无DDL，重复原值/返回语义保持；固定/倒退时钟、独立SQLite writers及双入口红10F/3P后，44P及扩展117P。既有旧并列记录无法还原历史顺序。
- 全部红轮/完整失败轮均保留，未以重跑或改变旧断言/时限/阶段掩盖。四模型精确迁移以独立manifest和tuple AST证明，未增加xfail或跳过。

### 发布候选与限制

源码已完成完整门禁；当前下一步是仅文档发布候选、干净源码独立归档、full/lite构建、Windows EXE原生组件及离屏GUI、原17冻结用例、10卷根/28结果元数据/42安全定位helper验收及ZIP逐文件核对。源码通过不等于这些后续步骤已完成，不提前创建发布tag或声称交付。

两TAIL、保留空间细小舍入、既有HTTP/BT吞吐/首次取数及百轮原始趋势继续开放；不宣称新吞吐/百轮通过或真实平台/账号可用性。下一0.22只有只读契约和harness准备，尚未实施。仍不接触真实用户数据/账号/平台/旧安装，不安装依赖或推送。

## 本地交付完成

源码tag `v0.21.0` 精确指向 `f13284ed947c65c3df9f68436db9e21552e0cf65`，annotated tag对象 `9b0f0e7cca3129be4c18b68fbe5f366971a752c9`。643验证文件与已通过500c367保持同一映射；发布提交仅11个文档/证据文件不同。

独立归档1195文件/584Python与1spec语法、双构建、两版Windows组件/离屏GUI启停、原17冻结(16P1网络skip)、10卷根/28元数据/42无动作安全定位helper及ZIP每entry CRC/SHA/大小均已实际通过。另经独立只读复核1195 Git blobs、180报告/stream引用、80helper与304程序ZIP条目，无可证实交付阻断。尚未测试的真实Explorer显示/原生读屏/新吞吐或百轮不因此变成通过。

交付目录 `C:/Users/lvgua/AppData/Local/Temp/og/OmniGrab-v0.21.0-delivery-20261113` 共7文件，全部SHA256SUMS复验；独立交付复验原件evidence/v021-delivery-independent.json，release manifest SHA `05d01e1e8bb40b9e402c020643628fb7d353fd8d3b62971737eb68bc0413bdbc`。

- full ZIP：239798500字节，`f413ee9dd4b85406c4443e1439c287baa08d1bab8d798bd17f5ad99c53df6885`。
- lite ZIP：130041147字节，`298b0a32611058ab40582e563ca18038122e8ce6b9a94f92647de67ad1469d87`。
- source ZIP：30601906字节，`fd2e23d2f78222542b48a7359b3a0d6e0e2d114d336f6d9a8966a3c8325263cb`。

未安装/推送、未修改旧程序或真实用户配置；先保存此交付断点，再进入v0.22实证与实施，继续目标v0.30。
