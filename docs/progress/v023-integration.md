# v0.23 资料库固定范围整理与预览恢复

从 v0.22 交付断点 `d8a2c13` 开始。冻结源码 `578b02c` 已完成定向回归、两主题两档缩放的视觉验证和全部 7268 个节点的同源验证。当前正在准备发布源码归档与双变体便携包。

## 实质范围与分工

- 核心组：真实SQLite触发器复现现有标签编辑两次提交；固定原Library/数据库/作品身份的不可变范围，单次捕获全部匹配，标签增删、收藏和范围已看同事务，失败或提交前取消整批回滚。原标签规范化、非共有项、旧API与schema保持。
- 查询组：真实search完成与revision读取之间的写入屏障，复现旧结果冒用新revision；连续筛选时有限运行查询与一个最新等待意图，保留分页、位置及关闭回收。
- 预览组：真实PNG同路径替换和坏图修复，复现内存图与失败缓存不更新；来源版本/尺寸及迟到结果校验、显式重试、失败项容量与持续磁盘限额。
- Root：整合非模态范围整理/非破坏文件核对入口、固定所见筛选、清楚区分选中/已加载/全部匹配、进度/取消/失败反馈；真实完整流程、键盘和两主题/DPI布局证据；全套门禁与便携包交付。

各组先只写自己的新测试和进度文档，不运行测试或更改旧实现。Root统一冻结全部源码/测试/工具/HEAD后串行执行红例，保留正常失败原件，再分配独立文件修复。禁止测试/构建期间改代码或提交；不通过删断言、增加豁免、放宽时限或改原节点迁移掩盖问题。

## 必须保留的行为

已有组合搜索、FTS/LIKE、keyset分页、收藏/标签、新内容/来源、打开即已看、搬动与重复作品交接、元数据导出恢复、400图缓存和单后台缩略图线程不重复记为新增。新核对只读已索引文件，不调用scan或清理暂不可用根的记录。

范围不因筛选变化或后来下载新增而扩大；选中/已加载不能仅凭ID重新认领同ID替身。原数据库或作品身份改变整批拒绝；普通标签、收藏、新内容变化不作为替身身份。实际SQLite锁定、拒写和旧schema能力不足须反馈失败，无虚构统一read_only属性。

完整流程将覆盖超过一页组合筛选→固定全部匹配整理→SQL故障回滚→重开元数据→缺失核对→修复与预览重试→取消/关闭迟回不接管。功能通过不替代两主题100%/150%短窗口截图、完整同源门禁、归档、双构建与冻结/ZIP验收。既有TAIL/舍入/性能与历史T7未知项继续公开。

## 实际原件与当前结论

1. `v023-library-boundaries-red-01`：原产品下9F，1.30秒，FTS/LIKE标签部分提交、旧rows冒用新revision/12并发query、真实PNG旧图/坏图/迟回均复现。额外`v023-library-close-red-02`1F，0.73秒，已删除窗口上的迟到autofetch。两次正常失败、完整阶段、空faulthandler trace、源/HEAD/17依赖稳定；stderr有已证实Qt回调异常，不以空trace掩盖。
2. 实现汇合`f648186`：`v023-library-components-green-attempt-01`69P，3.27秒；原7个失败test函数（10参数化case）AST保留。仅为组件子集。
3. 独立交叉审计补真实8红：`v023-library-ownership-cache-audit-red-03`8F，2.75秒。旧scope晚于_conn核身份，三API先创建missing库或把外来DELETE库头01/01改02/02；旧缓存缺完整版本仍给新来源返旧红像素；默认32次维护漏单次生成idle尾部。保原断言后分别修pre-connect guard、拒旧缓存、锁外idle补一次维护。
4. `ab0649f`：`v023-library-ui-and-audit-green-attempt-02`86P2F，6.11秒。原8audit已转绿；整窗8条流程全过。剩余两例是实际worker已运行/完成后注入start异常，旧错误分支清busy、丢回执并允许第二worker；这是明确故障注入，不宣称默认Qt.start自然曾如此失败。
5. 只改组织窗口5行，保留isRunning或isFinished的原worker及queued完成信号。`13309bf`：`v023-library-ui-and-audit-green-03`88P，5.77秒，原fault整模块字节与红轮一致；跨轮唯一本次源码变化为组织窗口5行。88节点各264个report精确配对，全部setup/teardown/trace/退出与源672文件/17依赖稳定。三路独立审计分别复算原件及因果，未发现该范围阻断。
6. 实际整窗流程包括：230个过滤匹配超过已加载200、换筛选和后添匹配不扩大原scope、保存后重开；选中/已加载各自整理；真实SQLite触发失败整批回滚后同scope重试；缺失/坏图核对、实际修复后force重试和重开metadata不变；真正SQL写入中取消回滚及commit后取消仍回真实成功；旧capture关闭迟回不接管新窗口。
7. `v023-legacy-library-regression-01`旧11模块：203P2F1既有skip，70.14秒。仅2个exact-menu黄金列表仍是旧UI，新增范围入口使完整列表不同；其余真实功能通过。仅在这两条预期列表中加入新入口，保留旧条目顺序和原完整比较；另加3个真实菜单action固定选中/加载/全匹配的用例。此调整尚待重跑，不把旧golden失败说成整批已绿。
8. `v023-library-visual-attempt-01`四主题/DPR组合均在CtrlEnd处真实失败；`v023-library-visual-keyboard-diagnostic-02`最小单例重现flags1、tabFalse、正确焦点和活动窗口但cursor0/4634。显式键盘选择和Tab两行修复后`v023-library-visual-green-03`4P1.94秒。Root逐张看8图发现form添加行会随键盘遍历滚出，补完整field/label可见oracle，`v023-library-form-visibility-red-04`单例在720宽也真实失败；仅一行最小完整form高度修复后`v023-library-visual-form-green-05`4P1.96秒。最终8图经Root和独立组审阅，四表单行及label/按钮/详情尾部完整，真实DPR1/1.5几何及原worker/进程清理通过；不把中间4P图当最终验收。
9. `v023-library-compatibility-green-02`301节点实际299P1F1既有skip，82.60秒，剩余是同一旧grid测试后半段的无作者菜单分支仍缺新入口。最终旧模块只添加3个预期常量，整模块归一AST与13309bf完全一致，assert数不变，无node迁移；`v023-legacy-menu-and-actions-green-03`两完整旧函数和3个真实menu action共5P2.70秒。
10. 源码候选`852a61873051e99b75a7b4130e765e7797d126bf`版本0.23.0，`v023-final-library-regression-03`实际300P1既有skip，80.37秒，包含全部95新增节点；902个report逐节点阶段精确、正常退出0/unconfigure/空trace，674文件map `6dfbb7a53d90eb6a9850d6bd80441688bb27de22a2013de74b6bc1a51190dc51`及17锁依赖前后一致。新增重试状态按实际已加载请求数报告；其余异常需加载后再试。原件见evidence/v023-final-candidate-regression.json，最终菜单AST证明见v023-menu-golden-final.json，视觉五轮原链见v023-visual-summary.json。Ruff所有改动/新增Python与162个产品及本轮test AST通过，原11失败函数AST（18参数化节点）保持。现在进入全项目正式collect及完整同源双阶段，尚无发布完成结论。

前置身份核对不提供外部文件替换的原子租约；文件版本是stat身份元组，任意同stats内容改写仍不能承诺自动识别，显式force可绕缓存。磁盘缓存为周期/空闲尽力收敛，不能声称任何瞬间严格不超限。固定scope、操作回执、预览generation均为本次运行内存状态，无新schema或跨重启恢复承诺。

## 同源全套验证

冻结提交 `578b02cc7310d5973372d844fd5f588dd16c0f6b`。正式收集保留 v0.22 的 7173 个节点及其分区。新增的 95 个节点分布在 12 个模块，53 个归入功能阶段，42 个归入时序阶段。

| 阶段 | 运行方式 | 通过 | 跳过 | 已知预期失败 | pytest 耗时 |
| --- | --- | ---: | ---: | ---: | ---: |
| 功能 | 10 个 worker | 6665 | 62 | 2 | 227.67 秒 |
| 时序 | 单进程 | 538 | 1 | 0 | 828.23 秒 |

两个阶段的原始进程均以 0 退出，全部 12 个 pytest 主进程与 worker 完成正常收尾。功能阶段 19 条警告，时序阶段 4 条。时序日志中的 BT T7 标准用例本轮通过，用时约 13.75 秒。v0.22 早前一次超时的原因仍未知。674 个验证文件、17 个锁定依赖和 HEAD 前后一致。联合报告绑定每份原始报告的路径与 SHA-256，包括实际执行的校验器。见[源码验证结果](evidence/v023-complete-source-gates.json)、[收集独立复核](evidence/v023-collection-independent.json)和[功能阶段独立复核](evidence/v023-functional-independent.json)。

按用户的长期协作偏好，各轮最多拆分 64 项可独立验收的工作，已就绪的事项同时委派，空位立即补派。本轮的三个子代理席位分别承担联合原件及能力声明、发布工具及扩展模板、内核检查及界面验证。主代理负责源归档、集成、交接及最终核验。版本标签依赖真实构建预检，发布回执依赖实际交付文件。


## 本地交付完成

发布源码 5fd0b8a 的完整包、精简包和源码已完成本地交付。源码归档、双构建、本机原生组件、隔离 GUI、17 项冻结用例及 80 项辅助检查通过对应验收，全部交付 ZIP 成员经独立核对。

同源完整 7268 节点为 7203P、63skip、2 既有 TAIL。674 验证文件和 17 依赖保持原始映射。源码归档 1279 文件、56976399 字节，615 Python 和 1 spec AST；1273 Git blob 原字节及 6 显式 EOL 转换独立核验。

full 171 文件、570306038 字节，lite 137 文件、306387874 字节。两版 selfcheck 版本均为 0.23.0，各完成 67108864 字节 BT 和 JS 检查，GUI 正常 exit0，库 quick_check=ok。

冻结用例 17=16P+1 既有联网 skip。10 路径、28 文件状态、42 定位协议检查全部通过。定位检查覆盖绑定和拒绝分支。源与程序产物前后相同。

full ZIP SHA 0a78893bff8cd44033a9e4acc6ab29e334c32392f8e11f3627b3a87e3ab7aa8f；lite ZIP SHA 7926697c0af33dadeac1fa41c1330ee9e5317801b222e8aab5264de6de6d31a0。

发布预检 SHA 6ab668e306bb48b3ad0e3e5c49e24572a58e5d062a95ec5b3f60630ecffd6fcc，交付独立审计 SHA 5f108fac93b93b6975d8f53ae5a01084a2cd11efee8ce778ce79d8a5eb77bb82。全部七文件的大小与 SHA、三个 ZIP 的成员/CRC/大小、来源和标签均对应。

联合独立审计原件 CRLF SHA 7995088cfb096f8451bd4352db674b5fc878b107b505b47c0eeb54e0da9a080d，归档 LF SHA 2dcc65dd10337205ec742d58e5eb360a3a99f7193abf2d28da2c31f185d754b4。JSON 内容相同，变化仅为 Git 声明的行尾转换。


## 桌面入口

用户指出最新版桌面快捷方式遗漏。已把已交付完整版复制到固定的按版本命名目录，逐文件核对后创建 OmniGrab v0.23.0 快捷方式并重新读取目标。

固定目录为 `C:\Users\lvgua\AppData\Local\Programs\OmniGrab-v0.23.0`，桌面入口为 `OmniGrab v0.23.0`。171 个文件已逐项核验，快捷方式已读回确认。


## 完整恢复断点

完整 Git bundle 与 checkpoint 已保存并通过实际校验。断点包含交付、独立复核及用户要求的安装和桌面快捷方式记录，接续点为 f95fde5168be8f23d34108221125541c63871104。

恢复目录 C:\Users\lvgua\AppData\Local\Temp\og\v023-delivered-checkpoint-20261113-2011-b。repository.bundle 为 44053378 字节，SHA-256 98edb9a537e143e4cb64149b4ea041a0b3fd07e78b3b58b4e41b03b9e32c73a0。

checkpoint.json 为 39879 字节，SHA-256 c1c97aad87275d432ac6f16f744b3767e8248606ffc35cdd7de195f35f89b190。本事件记录先前已验证的断点，不把本事件声称包含在该 bundle 内。
