# 0.18原78项审计最终收尾准备（建议案）

状态：**只读建议，不修改共享ledger，不宣布第二轮完成或发布完成。** 收证截止为父代理本次交办：functional-D＋timing-B首完整同源轮已成功；functional-E→timing-C仍待整链结果。以下只写本文件，不改产品／测试／工具，不执行新测试或截图。

## 原始身份、严重度和判断规则

原始来源为`docs/progress/reference/audit017_confirmed.json`，78个ID逐项保留，包括原顺序里input-7的位置，以及没有lifecycle-7这一事实。下表直接复制原JSON两个字段，**不合并或重评级**：severity=4 high／22 medium／52 low；verified_severity=1 high／18 medium／59 low。原始JSON SHA256为`b6a2f8bb32f58d7913d579af64a531b236be46d863f478ffee7de1346e76e46e`。

共享ledger本次只读快照为：34闭环、27实现已验、2未复现、1部分闭环、14待证据，共78。证据强度标签与风险是否仍存在分开：实现已验不等于仍未修，但没有本轮同场景修前失败就不改写成“本轮独立复现关闭”；整轮绿也不能代替一个从未覆盖的原精确样例。

- **可按边界关闭**：已有本轮具体反证→修复→专项通过，首完整轮没有回归。关闭只及被证明的行为，真实平台／真实用户环境不在内。
- **维持实现已验**：源码和专用通过支持实际能力；整轮仅增加回归证据，不补造修前失败。
- **维持未复现／部分闭环**：不以相邻修复或数据无法推断的情况伪装全面关闭。
- **待证据**：原14项仍逐个列出；其中4项自然得到首整轮／框架新证据，另外10项不得因全套绿直接关。

## 首完整轮证据（不是第二轮）

已只读核对`v018-release-runs.md`、`evidence/v018-release4-collection.json`、functional-D／timing-B结构化汇总与相关raw worker行：

- 收集6334＝functional6196＋timing138，交集0、遗漏0。
- functional-D：6128 passed／62 skipped／6 xfailed／294.02s，6196均有teardown、10worker与master成功、trace空，源码／依赖未变。
- timing-B：137 passed／1 skipped／425.44s，138均有teardown、exit0、无timeout；与D完整558文件映射／依赖／HEAD一致。
- timing唯一skip为既有`OG_YT_BENCH=1`的2.2GB吞吐项目；不能当作吞吐已验。功能62skip／6xfail仍按父代理分类保留，不把它们说成执行通过。
- raw timing实际记录原v014 upgrade U1 passed／13.871s；BT stop全部5节点passed，含三个t3（暂停恢复11.367s、正常退出续传12.019s、杀worker后重试12.547s）。
- raw功能D记录`test_v018_validation_crash::test_two_workers_fail_without_restart_and_expose_unexecuted_cases` call passed／1.022s；这是真实两个临时worker的fail-fast发布策略反证，不是崩溃重派支持证明。

## 78项逐项建议

“证据索引”沿共享ledger已有专项文档，并结合本文后半的精确新增证据。表格为收尾建议副本，不是共享账本状态变更；同根ID不能相加宣传为多个独立修复。

| id | severity | verified_severity | 共享ledger只读状态 | 本次收尾建议 | 证据索引／约束 |
| --- | --- | --- | --- | --- | --- |
| ig-1 | high | high | 实现已验 | 维持实现已验；不补造修前复现 | G2安全专项／G4R／Sites逐跳／集成；首D/B仅补回归 |
| ig-2 | medium | medium | 实现已验 | 维持实现已验；不补造修前复现 | G2安全专项／G4R／Sites逐跳／集成；首D/B仅补回归 |
| ig-3 | low | low | 实现已验 | 维持实现已验；不补造修前复现 | G2安全专项／G4R／Sites逐跳／集成；首D/B仅补回归 |
| ig-4 | low | low | 闭环 | 可按已有反证边界关闭 | G2安全专项／G4R／Sites逐跳／集成；首D/B仅补回归 |
| ig-5 | low | low | 闭环 | 可按已有反证边界关闭 | G2安全专项／G4R／Sites逐跳／集成；首D/B仅补回归 |
| ig-6 | low | low | 闭环 | 可按已有反证边界关闭 | G2安全专项／G4R／Sites逐跳／集成；首D/B仅补回归 |
| ig-7 | low | low | 实现已验 | 维持实现已验；不补造修前复现 | G2安全专项／G4R／Sites逐跳／集成；首D/B仅补回归 |
| bulk-1 | medium | low | 闭环 | 可按已有反证边界关闭 | 批量R／G3专项／timing-G3；原M1–M6首B完整通过 |
| bulk-2 | medium | medium | 闭环 | 可按已有反证边界关闭 | 批量R／G3专项／timing-G3；原M1–M6首B完整通过 |
| bulk-3 | medium | medium | 闭环 | 可按已有反证边界关闭 | 批量R／G3专项／timing-G3；原M1–M6首B完整通过 |
| bulk-4 | medium | medium | 实现已验 | 维持实现已验；不补造修前复现 | 批量R／G3专项／timing-G3；原M1–M6首B完整通过 |
| bulk-5 | low | low | 闭环 | 可按已有反证边界关闭 | 批量R／G3专项／timing-G3；原M1–M6首B完整通过 |
| bulk-6 | low | low | 闭环（当前版） | 可按已有反证边界关闭 | 批量R／G3专项／timing-G3；原M1–M6首B完整通过 |
| bulk-7 | low | low | 闭环 | 可按已有反证边界关闭 | 批量R／G3专项／timing-G3；原M1–M6首B完整通过 |
| bulk-8 | low | low | 闭环 | 可按已有反证边界关闭 | 批量R／G3专项／timing-G3；原M1–M6首B完整通过 |
| main-1 | medium | medium | 闭环 | 可按已有反证边界关闭 | G4R／summary专项／集成／最终视觉；精确像素不足不补成已测 |
| main-2 | low | low | 未复现 | 维持未复现；不算本轮修复 | G4R／summary专项／集成／最终视觉；精确像素不足不补成已测 |
| main-3 | low | low | 闭环 | 可按已有反证边界关闭 | G4R／summary专项／集成／最终视觉；精确像素不足不补成已测 |
| main-4 | low | low | 实现已验 | 维持实现已验；不补造修前复现 | G4R／summary专项／集成／最终视觉；精确像素不足不补成已测 |
| main-5 | low | low | 未复现（相邻缺陷已修） | 维持未复现；不算本轮修复 | G4R／summary专项／集成／最终视觉；精确像素不足不补成已测 |
| main-6 | low | low | 闭环 | 可按已有反证边界关闭 | G4R／summary专项／集成／最终视觉；精确像素不足不补成已测 |
| main-7 | low | low | 闭环 | 可按已有反证边界关闭 | G4R／summary专项／集成／最终视觉；精确像素不足不补成已测 |
| main-8 | low | low | 待验证 | 仍待原精确证据；见14项承接表 | G4R／summary专项／集成／最终视觉；精确像素不足不补成已测 |
| main-9 | low | low | 实现已验 | 维持实现已验；不补造修前复现 | timing-G3新增真实flush重读count1；仍不补造本轮修前失败 |
| main-10 | low | low | 实现已验（独立运行） | 维持实现已验；不补造修前复现 | G4R／summary专项／集成／最终视觉；精确像素不足不补成已测 |
| main-11 | low | low | 闭环 | 可按已有反证边界关闭 | G4R／summary专项／集成／最终视觉；精确像素不足不补成已测 |
| main-12 | low | low | 待验证 | 仍待原精确证据；见14项承接表 | G4R／summary专项／集成／最终视觉；精确像素不足不补成已测 |
| input-1 | medium | medium | 闭环 | 可按已有反证边界关闭 | G1输入／G3 paste identity／G4R；指定待证样例不由全套代替 |
| input-2 | medium | low | 待验证（有旧模式线索） | 仍待原精确证据；见14项承接表 | G1输入／G3 paste identity／G4R；指定待证样例不由全套代替 |
| input-7 | medium | low | 闭环 | 可按已有反证边界关闭 | G1输入／G3 paste identity／G4R；指定待证样例不由全套代替 |
| input-3 | low | low | 待验证（部分实现） | 仍待原精确证据；见14项承接表 | G1输入／G3 paste identity／G4R；指定待证样例不由全套代替 |
| input-4 | low | low | 待验证 | 仍待原精确证据；见14项承接表 | G1输入／G3 paste identity／G4R；指定待证样例不由全套代替 |
| input-5 | low | low | 实现已验 | 维持实现已验；不补造修前复现 | G1输入／G3 paste identity／G4R；指定待证样例不由全套代替 |
| input-6 | low | low | 闭环（同dialogs-8根因） | 可按已有反证边界关闭 | G1输入／G3 paste identity／G4R；指定待证样例不由全套代替 |
| input-9 | low | low | 实现已验 | 维持实现已验；不补造修前复现 | G1输入／G3 paste identity／G4R；指定待证样例不由全套代替 |
| input-10 | low | low | 待验证（旧模式线索） | 仍待原精确证据；见14项承接表 | G1输入／G3 paste identity／G4R；指定待证样例不由全套代替 |
| input-11 | low | low | 待验证（旧模式线索） | 仍待原精确证据；见14项承接表 | G1输入／G3 paste identity／G4R；指定待证样例不由全套代替 |
| input-8 | low | low | 待验证（旧模式线索） | 仍待原精确证据；见14项承接表 | G1输入／G3 paste identity／G4R；指定待证样例不由全套代替 |
| data-1 | high | medium | 闭环 | 可按已有反证边界关闭 | guard/settings/durable／G4R／集成E3/E5/E6 |
| data-2 | high | medium | 闭环 | 可按已有反证边界关闭 | guard/settings/durable／G4R／集成E3/E5/E6 |
| data-3 | medium | low | 实现已验 | 维持实现已验；不补造修前复现 | guard/settings/durable／G4R／集成E3/E5/E6 |
| data-4 | medium | medium | 闭环 | 可按已有反证边界关闭 | guard/settings/durable／G4R／集成E3/E5/E6 |
| data-5 | medium | low | 部分闭环 | 保留部分闭环与不可恢复信息边界 | guard/settings/durable／G4R／集成E3/E5/E6 |
| data-6 | low | low | 闭环 | 可按已有反证边界关闭 | guard/settings/durable／G4R／集成E3/E5/E6 |
| data-7 | low | low | 闭环 | 可按已有反证边界关闭 | guard/settings/durable／G4R／集成E3/E5/E6 |
| data-8 | low | low | 闭环 | 可按已有反证边界关闭 | guard/settings/durable／G4R／集成E3/E5/E6 |
| platforms-1 | medium | medium | 实现已验 | 维持实现已验；不补造修前复现 | G1 Sites/flags/network与E2E；真平台请求未授权 |
| platforms-2 | medium | medium | 实现已验 | 维持实现已验；不补造修前复现 | G1 Sites/flags/network与E2E；真平台请求未授权 |
| platforms-3 | medium | medium | 实现已验 | 维持实现已验；不补造修前复现 | G1 Sites/flags/network与E2E；真平台请求未授权 |
| platforms-4 | medium | medium | 实现已验 | 维持实现已验；不补造修前复现 | G1 Sites/flags/network与E2E；真平台请求未授权 |
| platforms-5 | medium | medium | 实现已验 | 维持实现已验；不补造修前复现 | G1 Sites/flags/network与E2E；真平台请求未授权 |
| platforms-6 | low | low | 实现已验 | 维持实现已验；不补造修前复现 | G1 Sites/flags/network与E2E；真平台请求未授权 |
| platforms-7 | low | low | 待验证 | 仍待原精确证据；见14项承接表 | G1 Sites/flags/network与E2E；真平台请求未授权 |
| platforms-8 | low | low | 实现已验 | 维持实现已验；不补造修前复现 | G1 Sites/flags/network与E2E；真平台请求未授权 |
| dialogs-1 | high | medium | 闭环 | 可按已有反证边界关闭 | G4R／login-check／G4旁支／integration；逐分支限定 |
| dialogs-2 | medium | medium | 实现已验 | 维持实现已验；不补造修前复现 | G4R／login-check／G4旁支／integration；逐分支限定 |
| dialogs-3 | medium | low | 闭环 | 可按已有反证边界关闭 | G4R／login-check／G4旁支／integration；逐分支限定 |
| dialogs-4 | low | low | 闭环 | 可按已有反证边界关闭 | G4R／login-check／G4旁支／integration；逐分支限定 |
| dialogs-5 | medium | low | 闭环 | 可按已有反证边界关闭 | 已验添加/输入保留与durable；撤销反馈仅边界，见补充R1 |
| dialogs-6 | low | low | 闭环 | 可按已有反证边界关闭 | G4R／login-check／G4旁支／integration；逐分支限定 |
| dialogs-7 | low | low | 实现已验 | 维持实现已验；不补造修前复现 | G4R／login-check／G4旁支／integration；逐分支限定 |
| dialogs-8 | low | low | 闭环 | 可按已有反证边界关闭 | G4R／login-check／G4旁支／integration；逐分支限定 |
| dialogs-9 | low | low | 实现已验 | 维持实现已验；不补造修前复现 | G4R／login-check／G4旁支／integration；逐分支限定 |
| dialogs-10 | low | low | 实现已验 | 维持实现已验；不补造修前复现 | G4R／login-check／G4旁支／integration；逐分支限定 |
| dialogs-11 | low | low | 闭环 | 可按已有反证边界关闭 | G4R／login-check／G4旁支／integration；逐分支限定 |
| lifecycle-1 | medium | medium | 实现已验 | 维持实现已验；不补造修前复现 | 生命周期专项／真实自有HWND／首D/B |
| lifecycle-2 | low | low | 实现已验（真实消息链） | 维持实现已验；不补造修前复现 | 生命周期专项／真实自有HWND／首D/B |
| lifecycle-3 | low | low | 实现已验 | 维持实现已验；不补造修前复现 | 生命周期专项／真实自有HWND／首D/B |
| lifecycle-4 | low | low | 实现已验 | 维持实现已验；不补造修前复现 | 生命周期专项／真实自有HWND／首D/B |
| lifecycle-5 | low | low | 实现已验 | 维持实现已验；不补造修前复现 | 生命周期专项／真实自有HWND／首D/B |
| lifecycle-6 | low | low | 待验证（明确源码差距） | 仍待原精确证据；见14项承接表 | 生命周期专项／真实自有HWND／首D/B |
| lifecycle-8 | low | low | 实现仅源码 | 建议升为执行已验；第二轮稳定性待收证 | 生命周期专项／真实自有HWND／首D/B |
| gates-1 | medium | medium | 待整体验证 | 受限发布策略已验；不声称支持崩溃重派 | pins/收集证明／验证框架专项／首D/B；第二轮未完成 |
| gates-2 | low | low | 待整体验证 | 原精确E2E首整轮未复现；待第二轮 | pins/收集证明／验证框架专项／首D/B；第二轮未完成 |
| gates-3 | low | low | 闭环 | 可按已有反证边界关闭 | pins/收集证明／验证框架专项／首D/B；第二轮未完成 |
| gates-4 | low | low | 待整体验证 | 已有首整轮；仍待第二同源整轮 | pins/收集证明／验证框架专项／首D/B；第二轮未完成 |
| gates-5 | low | low | 闭环 | 可按已有反证边界关闭 | pins/收集证明／验证框架专项／首D/B；第二轮未完成 |
| gates-6 | low | low | 闭环 | 可按已有反证边界关闭 | pins/收集证明／验证框架专项／首D/B；第二轮未完成 |

## 原14项待证据：本次能补什么，什么仍不能关闭

此表保留原14个ID。verified_severity仅gates-1为medium，其余13为low；input-2原severity仍medium，不能因此改写其原字段。四项门禁类得到自然证据不意味着另外十项精确产品／UI反证也跑过。

| id | 本次可建议的状态 | 具体承接流程／版本 | 仍需的精确验收；未执行不写通过 |
| --- | --- | --- | --- |
| main-8 | 仍待证据 | 0.26窄窗工具栏→溢出菜单→同一动作；0.19先保留现有可操作入口 | 700×600真实扩展按钮可见；浅／深切换前后icon pixmap与当前主题more一致，键盘可打开及执行。150%半屏截图看见溢出入口，不等于该700px像素比较。 |
| main-12 | 仍待精确像素／行动尾部证据 | 0.19接收／等待原因→修复动作；0.20运行总结→继续准确平台；0.26像素复验 | 1000／1280逻辑宽、DPR1／1.5、浅／深，首文本像素离左边≥8px；长总结的真实主动作可操作，全文可访问。已看截图可读但没有逐像素8px测量，不能以省略tooltip代替行动可达。 |
| input-2 | 仍待原文件／多注释场景 | 0.19流程二：TXT／CSV／drop→真实接收数→问题来源→只重导修正项 | 120链接含表头／姓名CSV、150链接＋100注释TXT各首次／重复；300行仅5URL窗口drop。输入与回执按链接数，重复不增长，保留Sites；读取／取消不丢原文。 |
| input-3 | 仍待三种真实QMimeData反馈 | 0.19流程一：浏览器拖入→同次去重→查看接收结果 | text+同URL的urls、新urls-only均只新增1且不假重复；已在框中的URL明确报重复，不再被“无支持链接”覆盖；检查真实history/current而非只验文本。 |
| input-4 | 仍待字符边界同口径 | 0.19流程一／二：输入摘要→开始分流→批量接收 | 一URL且多行的65536／65537 ASCII、Python长度未超而UTF16超限的emoji：预览与开始是否bulk一致；不能用≥200链接混淆字符阈值。 |
| input-8 | 仍待清空后剪贴板事件 | 0.19流程一：用户已开启监控→接收→清空／开始→复制同链接 | fake clipboard首次收、未清空重复不收、clear后及开始清空后可重收；关闭监控／应用自己复制不收。不读真实剪贴板、不默认开启监控。 |
| input-10 | 仍待bulk分支偏好落盘 | 0.19流程四：改本次选项→明确开始→下次使用；0.22区分订阅默认 | 200合成URL，视频关／文案切换／max7，接收成功后新Settings.load严格对应；取消／忙拒绝是否保存先写清合同，不能用batch快照或内存代替盘面。 |
| input-11 | 仍待一次drop对应一次undo | 0.19流程二：多文件拖入→部分取消→撤销本次输入 | 两个不同有效torrent，以及torrent+URL一次真实drop，一次Ctrl+Z恢复原输入；坏文件不吞好项，撤销不删除已有任务／下载文件。 |
| platforms-7 | 仍待服务区别的真实文案 | 0.19流程一：不支持原因→有效修复；0.24平台支持范围声明 | bilibili.tv／biliintl.com不得暗示直接换bilibili.com可获得同内容；与真正可映射镜像对照。不改变Route.key、账号归属或猜目标域。 |
| lifecycle-6 | 仍待系统开关证据；源码差距已明确 | 0.27自助诊断“开机没启动”→应用注册与系统允许分开→用户打开Windows设置；0.29重启链复验 | FakeWinreg分别模拟Run与StartupApproved，03／07禁用、02／missing允许、异常unknown；真实设置UI准确提示，全过程不写StartupApproved。不操作用户真实注册表来补证据。 |
| lifecycle-8 | 可从“仅源码”升为首轮执行已验 | 0.18当前发布门禁先收第二轮；0.29长期保留BT时序隔离 | 首D/B实际收集且运行BT stop原5项，三个t3均passed；不是只名单存在。等第二同源timing完整结束后，才可按新串行阶段合同归档稳定性；不说已证明BT重派调度。 |
| gates-1 | 当前发布fail-fast策略已验，保留原重派未支持限制 | 0.18有界失败／未执行记账；如未来支持重派，0.29做真实自定义调度器微型工程、0.30再验 | 独立两worker合成崩溃用例在D中setup/call/teardown通过，子测试明确exit1、无replacement、未执行不能算passed；超时dump／外层时限也有专项。它不运行“崩溃后replacement继续工作”的合同，不能写成该合同已修。 |
| gates-2 | 原精确E2E首轮未复现；不新增“本轮复现修复” | 0.18先收第二轮原U1；0.20继续业务结果／通知优先级流程 | timing-B原v014 upgrade U1已实际passed13.871s，G1完整模块亦已4P；旧失败历史保留。UI查看更新badge/history及完成结果，不强绑current永不被替换；相关新hint或自动订阅修复不冒充原问题复现。 |
| gates-4 | 仍待第二完整同源轮，是当前未完成门槛 | 0.18 release首先满足；0.30最终重复全部门禁 | D/B已完整且同源成功；E/C尚待。必须两轮相同6334并集、每项结果／teardown、进程退出、source/dependencies、skip清单全部收齐，不能用定向或旧B成功拼接连绿。 |

建议主代理收第二轮后再决定其中四项门禁类的新标签；**本文件没有自行把14改成10或把gates-1重评级为low**。其余十项仍严格待证据：main-8／12，input-2／3／4／8／10／11，platforms-7，lifecycle-6。

## 已闭环／实现已验仍必须保留的真实限制

1. **data-5的恢复信息边界**：完全抹除且备份也没有的原平台键无法推断；当前只保全／恢复仍可识别的真实保持，不承诺恢复不存在的信息。维持部分闭环，不能写绝对“never fewer”。
2. **bulk-1的跨进程操作边界**：尚未完成的后续平台重试请求存在需用户重发的限制；不能把当前串行mark不互删宣传成所有未来操作意图都已持久化。0.25如扩展持久队列须另做取消／重启原子性。
3. **bulk-6／data-6／data-7的旧版边界**：已发布旧版不认识新平台、site cooldown或新确认sidecar。三旧GUI暂停往返证明数据可带回，不证明旧版能安全自动续跑新平台；回退必须保持暂停并说明当前版保护标记。
4. **data-8的进程终止边界**：dirty在成功前保留、解锁自动重试有真实证据；进程被强制结束后尚未落盘的内容不能被承诺恢复。
5. **ig／Sites及登录边界**：验证均使用合成Cookie、真实内核的伪响应和loopback，保护分类／逐跳目标0请求有证据；没有真实账号／平台试下。此为本任务授权边界，不是可以擅自联网填掉的“最后一项测试”。
6. **lifecycle-2／4边界**：实际向测试自身HWND发送系统结束消息、真实自有文件锁与轮转有证据；没有触发用户系统真实注销或在用户机器诱发原生崩溃，不冒称做过。
7. **视觉证据来源边界**：274全景＋原4hint及之后单行NoticeBar补4hint分别有各自源码清单；后续G3 subscriptions／mw_bulk产品修复发生在该全景之后。图集在各自运行时前后稳定，不代表最新候选全部逐字节重拍；以`v018-final-visual.md`与manifest分阶段引用。
8. **性能／浸泡边界**：首轮完整门禁没有执行2.2GB opt-in吞吐，也不等于容量／带宽／长时间浸泡已经完成。两完整阶段连绿与后续独立benchmark、包／安装／隐私／交付各是不同证据，不能相互替代。

27项“实现已验”可作为已实现能力归档，但本次不把它们一概改成34项那种红→绿闭环。main-9因timing-G3真实NoticeBar.flush重读增加明确证据，仍保留没有本轮修前失败的事实；ig-1虽为唯一verified high，已有实际gallery-dl隐藏401／429／checkpoint及匿名Cookie边界专用通过，不应把“实现已验”误读成高风险尚未处理。

main-2与main-5原场景维持未复现：main-5的相邻硬截断已修，不替代原1.5x特定撑宽条件；main-2当前恢复回归通过，不倒写成这轮曾重新复现。

## 独立审查的补充边界如何挂账

### R1：失败undo的GUI反馈

主题与原dialogs-5“订阅写失败仍说成功”相邻；最新正式核心测试只证明undo内存可恢复、save_failed可见且主／专用bak字节安全。静态GUI.undo_remove之后写UNDO_DONE，没有在此分支拼_save_warning，但本代理没有做真实失败写入窗口反证。

因此建议原dialogs-5只按**已反证的添加／保留输入、durable写入保障**关闭，不把它扩大宣传为“所有订阅修改分支的失败反馈均完备”。把撤销／移除／重命名失败反馈作为该ID的补充覆盖边界，承接0.19订阅导入与未落盘修改处理、0.22批量编辑流程；未复现前不新建已确认漏洞、不升级严重度。将来实测确定已有产品缺陷，先协调当期维护修复，不为凑后续版本保留它。

### R2：resume后旧startup快照迟到

与bulk-8“启动保持数量与刷新”共享界面／状态链；目前完整签名去重、partial resume与empty→新已有正式证据及raw E2E。新增12例未单独制造用户resume后旧快照才送达，当前无generation拒旧机制，但没有复现错误再保持／错误动作。

保留为bulk-8的补充异步时序边界，可在0.20准确恢复与0.25批量状态公平流程做定向；不将它改写成已存在的绕过保护或新medium问题，也不推翻已有闭环。

### 78项以外的已记录发现（单列，不凑原ID数量）

- **新增版本hint抢关键动作**：真实6例红→最小修＋9新例／12原失败节点及完整阶段通过。它与gates-2通知竞争同类，但并非原v014 U1，记录在`v018-new-platform-hint.md`，不挪用其证据关闭原ID。
- **NoticeBar销毁后迟到布局回调**：真实销毁→flush→processEvents先红，再context singleShot单行修复；原70＋新2共72P／8.69s、无RuntimeError，四fixture从23遗留主窗降至0。属新增生命周期／测试隔离发现，见`v018-full-g4.md`，不是原lifecycle-3异常风暴。
- **viewer FFmpeg捕获HANDLE污染临时库**：有物理页与原生输出证据，由G1修测试捕获边界；按其专项和完整阶段记录，不归咎真实用户库或伪造为原data-2 JSON锁问题。
- **timing新回归**：专用移除前bak被普通save覆盖、同startup快照双发已先红后修；对data-2／dialogs-5、bulk-8／main-9的合同有补充证据，但仍保留其具体timing原失败与恢复过程，不当成新增原始ID。

这些补充不更改78条身份、严重度或当前账本统计。源明确定义的边界与已运行失败是两种不同证据。

## 0.19–0.30承接的完整流程与交付标准（规划）

| 版本／流程 | 主要承接 | 具体交付和验收 |
| --- | --- | --- |
| 0.19看懂输入→问题行→开始→真实回执 | input-2／3／4／8／10／11、platforms-7；R1补充反馈 | 按`v019-brief`四流程及`v019-ux-acceptance-plan`24场景，正常单链接无必过确认；无交互预览0网络／0Cookie；取消／晚到不丢原文；数量、偏好盘面、一次undo和支持服务身份逐项一致。先复验旧低项，真失败先维护修复。 |
| 0.20等待／总结→精确恢复→验证剩余原因 | main-12、gates-2后续稳态、R2事件顺序 | 真实Qt／调度中本机等待、用户暂停与账号保持同时存在，动作只解除正确范围；长总结主动作在窄窗可达；同tick通知／resume／旧快照均有行为证据。 |
| 0.21文件位置；0.22订阅；0.23资料库 | data-5／6旧版限制、R1；不捏造新原ID | 合成媒体真实字节／收藏标签随修改、失败回滚和只读保存保持；真实下载目录才给打开入口；订阅每种编辑失败都说未保存，取消不清唯一原文。各版本独立完整流程，不把当前保护回归当成新功能交付。 |
| 0.24能力范围；0.25调度／批量稳定 | platforms-7支持声明、bulk-1持久操作限制、R2 | 服务身份与支持范围准确；若扩展重试意图持久化或事件版本，单独声明格式与旧版忽略策略，测部分完成／重启／取消，不旁路账号／域名冷却。 |
| 0.26键盘／缩放／窄屏 | main-8／12 | 溢出图标和动作、8px像素、焦点及可访问名称真实验证；480逻辑高与物理屏幕边界明确，DPR1／1.5、浅深，动作可操作而不是只看截图无finding。 |
| 0.27启动故障自助；0.28恢复／搬迁 | lifecycle-6、data-5／6／7真实限制 | 仅读系统开关、准确区分unknown；导出／恢复预览说明来源年龄、不可恢复内容与旧版未知sidecar；合成锁／损坏／取消两阶段验证，不写用户注册表或搬真实下载目录。 |
| 0.29长跑／进程；0.30完整交付 | gates-1发布受限策略、lifecycle-8、gates-4延续 | 当前发布禁重派是明确合同；若新增replacement支持，真实自定义调度器微型崩溃后余项执行才能宣称；容量／吞吐／浸泡、双变体包／安装／回退／两轮全门禁分别收证，不能靠提高版本号或调大deadline完成。 |

上述均是承接建议，不表示本轮已实施；后续发现确定缺陷时按实际影响优先修，不为了路线图把它留到指定版本。

## 交给主代理的最终更新清单

1. 等E/C整链真实结束后，检查与D/B同一558源文件／依赖／HEAD、6334并集、实际teardown、各进程exit／trace、skip／xfail及原始告警；只有它们都满足，才更新gates-4和“连绿两轮”。
2. 对lifecycle-8／gates-2加入原nodeid及两轮raw结果，分别选择“执行已验／未复现”标签，不补造修前失败。对gates-1说明验证的是禁重派fail-fast＋未执行记账，原replacement合同不作通过声明。
3. 其余10个未证低项继续逐项保留，不以视觉样图／父模块全过代替专门边界；main-2／5与data-5标签也不吞进“全部已修”。
4. 以本表保留的两个严重度字段对账；闭环只及证据范围，R1／R2及新增发现单列／关联，原78不重复、不遗漏、不重编号。
5. 当前文档只作建议。第二轮、剩余benchmark／打包／安装／交付及0.18发布结果由主代理收证后另写，本代理没有执行它们。
