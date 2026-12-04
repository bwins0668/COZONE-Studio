# v0.22 订阅更新意图、逐项结果与持久化反馈（已本地交付）

本轮在 v0.21 已交付的源码断点 `120f487` 后继续。当前源码版本 `0.22.0`，冻结 d965d6c 的同源完整功能/时序门禁及联合校验通过；发布源码 `98443c948217ff8b99e15c41c70a9de012b603c4` 固定本地标签 `v0.22.0`（tag object `d2bbd64158415facc0afe2942223391a4b7b94c9`）。源码归档、full/lite 构建、17 冻结、80 helper 和 ZIP 逐文件验收实际通过，七文件本地交付已生成。v0.21 标签与旧交付不变，总目标继续至 v0.30。

## 具体行为与接口

- 订阅窗口新增可选「检查本次更新」和「本次更新详情」。检查入口固定选中、显示或全部订阅的原顺序，并显示原链接和本次下载内容；旧直接更新按钮和 `(added, skipped)` 返回契约保留。
- 检查阶段不创建任务，不调用站点 matcher、登录期限检查、Cookie 获取、gate 恢复或保存检查时间。提交时使用原 Store、原 Subscription 对象、原 URL/key 与原订阅下载选择进行复核；构造窗口期间发生变化也重新验证。
- 图片/视频、最多条数和文案为本次下载意图。全局主窗口复选框稍后变化不会改写已经提交的意图。下载目录、代理、Cookie、画质/体积/预留空间、连接及速度等仍遵循原执行时刷新策略。
- 冷站点通过真实 FnWorker 在后台准备。每一等待行有独立 token、operation ID 和 row token；旧回调只能清理自己的 pending。删除后同链接重建、切换 Store、改原订阅选项、取消或关闭窗口都会拒绝旧请求。
- 较新的手动下载意图可替换尚未提交的旧意图；已有同内容检查不会被重复启动。快 worker 即使已先写入共享缓存，也只由其所属的排队回调创建任务，避免 inline/回调争抢状态。
- 逐项结果区分已加入、重复、站点准备、其它检查、暂停、失败退避、登录/验证等待、小号 gate、只读、原订阅变化、暂不支持、取消与错误。真实任务 ID 只连到当前 Scheduler 中同一个 TaskState，不按 ID 字符串接管替代对象。
- 手动单项与全部/托盘/定时入口的优先级、暂停处理、退避、登录、gate 和标记新内容策略保持各自原行为；输入框一次性选项不进入订阅任务。
- 只读拦截发生在手动、托盘、定时入口的 gate/凭据/匹配及时间写入之前。界面和托盘给出只读原因，不把站点准备或错误说成「都已在队列」。
- `SubscriptionStore.last_run_write` 与单调 `save_serial` 是运行期回执，不是 Subscription 字段，不改变 JSON 格式。record_run 原返回值与事实变更规则保留；只有主文件实际保存成功才增加 serial。是否包含某项运行事实，另用成功主保存的同一成员、URL/key 和冻结事实快照证明，不能仅由序号增加推断。
- 完成记录只针对原成员，`_sub_done` 仍防重复应用。写入失败会提示「未保存」及重启所见限制；「重试保存」仅调用当前 Store.save，不重新下载、不再次 record_run、不再次累计失败次数。普通改名等成功保存如果已经包含结果，也会清除待保存状态。
- 删除/重建或切换 Store 后不重放旧事实；新完成事实替代旧待保存事实。关闭后迟到保存、任务详情及完成记录回调均被拦截。
- 预览被替换时封口，取消终态不被迟到完成覆盖。窗口 finished 时立刻解除控制器引用，延迟 destroyed 只清理同一对象；构造重入只保留较新的窗口。
- 同操作同范围的表格复用现有 item，仅更新实际变化文字；当前列、选区、双向滚动和焦点保持。相同当前详情不重建文档，长说明阅读和选择不被 250ms 状态轮询打断。

## 失败路径的实际红转绿

原始日志均在本机隔离目录 `C:/Users/lvgua/AppData/Local/Temp/og/`，不覆盖失败记录。

1. `v022-member-readonly-durability-red-01`：9 例 **7F2P**，10.64 秒。实际 Store、MainWindow、FnWorker、Win32 占用复现成员重建误接管、全局内容变化、只读入口以及保存失败无提示。
2. `v022-store-ui-components-01`：73 例 **68P5F**，9.51 秒。1 例 golden 文件生产者错误忽略 Windows CRLF，4 例 CtrlEnd 未到尾；保留字节/键盘/几何断言后修正生产者及选择交互。没有把静态修改算通过。
3. `v022-first-mw-integration-refresh-red-01`：84 例 **82P2F**，33.69 秒。原 7 个问题和上述组件用例均通过；新详情刷新反例确认 position/anchor 归零、选区丢失、滚动归顶。
4. `v022-intent-callback-persistence-red-02`：35 个 call **24P11F**，另有 2 个 teardown ERROR，22.22 秒。确认隐藏预览仍可提交、立即重开复用待删窗口、快缓存竞争、旧等待状态滞留、线程启动及 route/admission 异常清理、关闭后仍写盘和长表滚动/当前列重置。
5. `v022-owned-intent-all-components-green-01`：旧订阅 45 例及当时全部新增用例，共 **121P**，43.03 秒。正常结束，源码/HEAD/17 依赖前后稳定。
6. 独立复审提出混合提交故障：cold 行已报 error，但 token 未清理仍可迟到入队。`v022-mixed-terminal-row-red-03` 两个原反例 **2F**，1.15 秒，分别错误创建 1/2 个任务；修复仅改控制器，测试不变。
7. `v022-mixed-terminal-row-green-02`：意图、保存、刷新边界 **41P**，8.07 秒；混合故障在未受理/已部分受理两分支均拒绝 cold 行，已经真实创建的 builtin 任务保留。此为子集，不能替代最终完整门禁。
8. `v022-real-subscription-loopback-e2e-01`：**2P**，3.34 秒。真实 Qt 检查/提交、Scheduler、gallery-dl 子进程、仅 loopback HTTP、2 个实际图片字节、主文件真实拒绝 replace、仅保存重试和新窗口恢复串联通过；另一例下载进行中删除重加，旧任务正常完成而新订阅结果与文件不被写入。
9. `v022-subscription-policy-lifecycle-regression-a`：**221P**，108.00 秒，源码/HEAD/依赖前后稳定。覆盖既有订阅、小号 gate、站点订阅、订阅审查、生命周期、托盘恢复/过滤及当时全部 80 个新增用例。
10. 独立界面审查发现 tooltip 仍可能按 Qt 富文本解释原文。`v022-tooltip-literal-red-01`：**2F**，0.58 秒，实际 QTextDocument 渲染丢失 b/img 原标签和原因换行。只在提示显示边界转义，原表格/详情/复制/缓存不改；`v022-ui-tooltip-refresh-green-01`：**23P**，1.26 秒，测试不变，源码/HEAD/依赖稳定。
11. `v022-collection-final1` 正式三次收集 **7167=6676F+491T**，旧 7085 及原分区全部保留。`v022-functional-a` **6612P/62skip/2既有TAIL/20warnings**，288.46 秒，11 进程完整正常结束、逐节点阶段与空 trace 校验通过。此时发现新的撤销删除边界，后续源码已修，故该功能门禁明确作为旧候选证据保留，不能与新源码的时序阶段拼接成最终验收。
12. `v022-undo-fact-inclusion-red-01`：**3F1P**，1.49 秒。真实记录写入失败后，删除成功保存会增加全局 serial，但主文件已排除原成员；同对象撤销删除又保存失败时，旧逻辑误清待保存状态。若删除后界面已刷新，则纯整数 abandoned 状态无法重新重试，成功撤销后也不能清除过时提示。测试明确检查主文件，未声称备份也没有事实。
13. 修复用实际主保存成员/URL/key/9 项运行事实快照证明包含关系；失败/备份不更新证明，GUI 保留原待写身份并动态区分离开成员。`v022-undo-fact-inclusion-all-green-02`：旧订阅与全部新增共 **131P**，48.28 秒，源/HEAD/依赖稳定。原 4 个 undo 断言不变，保存重试禁止再次 record_run。随后需重新冻结和完整两阶段。
14. `v022-collection-final2` 重收 **7171=6676F+495T**，原 .21 和 final1 节点及分区均完整保留。d0f18bd 下 `v022-functional-b` **6612P62skip2TAIL**，235.99 秒；`v022-timing-a` **493P1F1skip**，1051.94 秒，正常完整结束、空 trace、655 文件/17 依赖稳定。唯一失败为旧 T7：60 秒时仍 metadata、未到 2MB，尚未执行改目录后半段；不能联合标绿。
15. 两路只读诊断确认旧 BT 测试、引擎、session、scheduler 等 11 个关键文件/17 依赖与 .21 相同，无已证实的 .22 直接影响链。原 T-a 没有 worker announce/返回 peer/握手细节，临时配置也已按 fixture 清理，不能由不足原件追认原因或称为环境偶发。
16. 不改仓库/原测试，外部被动 observer 记录实际 HTTP bytes 和只读 seeder 状态。`v022-bt-t7-observed-baseline-01` 原 T7 **P15.011 秒**；`v022-bt-module-observed-baseline-02` 原模块 **3P**，T7 **14.343 秒**。两次源/HEAD/依赖/观察脚本稳定，原断言、tracker 路径和时限不变，无 direct peers、force announce 或额外 pop_alerts。首次 10 条 HTTP 响应逐字节核验均 200，X/Y 各得正确 seed 端口，最终 8MB+2MB。工具 causal_valid 只指观察完整有效，不证明过去失败原因。
17. 单独证实了测试 MiniTracker 的并发缺陷：HTTP 请求 B 迭代 peer dict 时另一个真实请求 C 增删端口，触发 RuntimeError 并让 B 无 HTTP 响应。`v022-tracker-race-red-01` 两个普通 HTTP oracle 均失败，1.375 秒；guards/cleanup 为空，无原测试或 native BT 执行。永久回归 `v022-tracker-regression-red-02` **2F**，1.42 秒，完整正常收尾。
18. 只修 tests/bt_local.py：小锁内变更 counter/registry 并取不可变端口 tuple，IPv4 编码、bencode 和网络写在锁外。原回归不改；同一外部脚本 `v022-tracker-race-green-03` 两 vector 全过、server 异常消失且线程正常回收。独立审计确认脚本/oracle 不变；完整 map 相比外部 red 多了新 test/conftest 两路径，实际 HTTP 调用链仅 fixture 变化，不能说整个 source map 只变一个文件。
19. 标准 pytest 无 observer 的 `v022-tracker-integrity-original-bt-green-04`：新 2 HTTP 回归加原 BT 模块 3 用例，共 **5P**，33.74 秒，源码/HEAD/依赖稳定。新增 fixture 线程安全修复的因果明确；原 T-a 单次 metadata 超时的具体原因仍未确认，不能借这个修复自动追认。后续完整门禁须再冻结并从同源完整执行。
20. `v022-collection-final3` **7173=6676F+497T**，新增88=14F+74T；额外核原 .21/final1/final2 全部节点及分区保留，final2 仅多两条 tracker 回归。598 tracked Python/spec AST、21 改动 Python Ruff 通过。
21. 冻结 **d965d6c3c1b5cb5415676f696818f56d912bcaec**，656 文件 map **8c51d1653d481581ba8b4a3e024a40c4f7819af157dcbaaa05f448a7d33db63d**、17 依赖，`v022-functional-c` **6612P62skip2TAIL/21warnings**，247.62 秒；`v022-timing-b` **496P1skip/4warnings**，1005.43 秒。普通时序不插 observer，仅 --showlocals 加失败报告信息，原断言/路线/180秒逐例与1800秒整阶段保持。原 T7 标准 call **13.980 秒**通过。
22. 实际运行只读联合 verifier，`v022-complete-frozen-d965d6c.json` **SHA8051dfb3746dff6ab9a5422d9c3b4c0b6aee3f5d368beb71c7d234628be74032**，共 **7108P63skip2TAIL/7173**，12 进程完整阶段/正常结束/空 trace、同源 map/HEAD/deps、原 skip ID 和 strict TAIL 通过；复制原字节至 docs/progress/evidence/v022-complete-source-gates.json。安全组重新从原始证据重构联合字段，与当前656文件逐字节一致；未用旧失败 T-a 或旧 F-b 拼接。

F-c 比前一 F-b 多的一条 warning 是旧 urllib3 SSL 弃用提示，同条在 F-a 也出现；类别未新增，未过滤或当作新增缺陷修复。最终 T-b 四张 PNG 的字节大小与前定向 UI 相同，架构组实际逐张查看，按钮/提示完整、长表与详情可滚动；只证明 offscreen DPR1 本机布局。

观察工具中的细耗时 `0.0` 不代表零扰动：现 Python 3.12.10 的 monotonic 为 GetTickCount64，分辨率 15.625ms；独立读回的事件时间也有同样量化。perf_counter 为 QPC、分辨率 1e-7s。未据此改变原测试时钟或给出性能达标声明。

最后一轮生成 light/dark × 420/720 宽、480 高的四张 offscreen PNG，Root 已逐张查看：主要按钮完整可见，长表有水平滚动，完整详情可滚动。实际 CtrlEnd/Tab/Esc、几何和选区保持断言通过。图片在该轮 runtime-images 子目录，DPR=1；不据此宣称高 DPI 或系统辅助技术验收通过。

安全组已独立读回第 5–7 轮原始进程/逐节点阶段/空 trace/快照，确认每轮正常完整结束且依赖锁一致；红转绿仅控制器变化、两原反例未变。其报告明确：这些子集尚不能等同最终全项目同源门禁。

## 验证范围和剩余工作

- 新增测试先分类：Store 回执为 functional；真实 Qt/worker/文件占用/完整链路模块为 timing。最终 collection 必须保留 v0.21 的全部 7085 个节点及既有分区，不引入新的 xfail 或豁免。
- 当前新增行为与回执是本次会话状态，不承诺跨重启恢复尚未保存的内存事实、逐项操作历史或原对象引用。恢复旧格式任务仍遵循历史 URL 关联规则；本轮不声称新增了跨重启的订阅身份协议。
- 最终源码独立复审、完整同源两阶段、源码归档、full/lite 构建、冻结程序/辅助协议与 ZIP 逐文件校验和七文件交付已通过。打包仅使用发布提交对 d965d6c 的10个 README/docs 差异，不改变656个验证文件。交付后记录仍仅文档，标签不移动。
- 原两项 TAIL、舍入边界及吞吐/RSS/首行性能开放项保留。本轮未宣称新的全量 soak、吞吐、真实平台、真实账号、真实 Explorer、屏幕阅读器或真实 UNC 验收。
- 测试仅自己的临时配置、图片、SQLite、文件句柄、进程和本机假站点；不安装包、不推送、不操作真实用户配置、Cookie、旧程序、快捷方式或注册表。

## 便携包与本地交付

`C:/Users/lvgua/AppData/Local/Temp/og/OmniGrab-v0.22.0-delivery-20261113` 精确七文件：full/lite/source ZIP、source-manifest、release-manifest、delivery-receipt、SHA256SUMS。源码 ZIP 为1232文件/56059184字节；完整包170文件/570261284字节，精简包136文件/306343120字节。ZIP压缩大小分别239835442和130076744字节，逐entry CRC/SHA/大小/安全路径及当前构建树均一致。

两版 selfcheck 为0.22.0，BT各实际64MiB本机传输、JS deno/ejs探针通过；隔离GUI offscreen --tray/--quit均观察原handle正常退出、DB quick_check=ok。原17冻结精确16P1既有联网skip，正常结束、逐阶段完整及空trace；volume10/metadata28/reveal42检查全部通过。两路独立审计重构实际记录、源1232/产物362前后map及17依赖，未发现交付阻断。reveal仅bindings-only或无动作/拒绝分支，未请求真实Explorer显示。

release-manifest SHA `76e939c62be7560f3840172f2dede4c4f3735bcb210d21169cddeb3ad7a0e3cf`；root独立七文件与tag审计报告SHA `1225a7da2a60f4ac2e92e6ca37caa73e79d46573d0f4dfeac3f4bc50e89f3d3f`。原字节回执与来源见 evidence/v022-release-manifest.json、v022-delivery-receipt.json、v022-packaging-verification.json、v022-delivery-independent.json。下一保存全引用bundle及外部checkpoint后进入v0.23。
