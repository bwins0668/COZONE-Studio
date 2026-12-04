# v0.18 输入身份独立复核（input-1）

## 授权与边界

主代理先授权仅修改 `gui/bulk_input.py`，真实主窗反证后追加授权 `gui/mw_input.py`。保留冻结的 Route.key、task_state._url_key、运行中同账号互斥和相同已完成URL重贴复用行为；不改引擎、短链目标平台规则或其它组门禁。所有测试使用隔离profile，调度暂停，无真实账号、平台请求或包安装。

## 逐步反证与修复

1. 新建正式可收集 `tests/test_v018_paste_identity_review.py`：空编辑框先贴第一个URL，再在末尾贴第二个。X likes→真正profile、YT videos→shorts、IG reels→profile、IG tagged→profile 四例都被旧账号身份吞掉第二个，先 **4 failed / 8.47 s**。新增纯 `paste_key`，由原 link_key 加明确 page 后缀构成，仅编辑器去重使用。`route.tab/section` 保留；IG profile 的第二段 reels/tagged/saved 保留；不同路径不泛化为任意新身份。重复同页仍去重。
2. 补真实 MainWindow 两例，发现只修编辑器仍不够：拒绝的 X likes 先占 seen 导致真正profile被吞；IG tagged占账号任务时profile被当作普通重复清掉。先 **2 failed / 4.30 s**。拒绝页在 seen/active 之前处理；不同paste_key但同账号忙时留原URL，提示完成后再加。已有YT子页忙提示保留。阶段性新旧五文件 **64 passed / 22.02 s**。
3. 主代理指出 DONE 接缝，追加 YT videos完成→shorts 与 IG reels完成→profile。确实重试了原任务旧URL，先 **2 failed, 6 passed / 11.17 s**。将 `_past_task` 的完成缓存构建与查询都改用 paste_key，未改调度冻结身份。不同完成子页创建请求URL的新任务，旧行仍DONE；相同URL按原功能复用已完成行。
4. 最终定向五文件（新身份、paste_shapes、repaste、v017_paste、v017_input）**66 passed / 11.22 s**。首次同矩阵进程完成输出未回收到当前上下文，未据此宣传通过；上述数字为再次实际观察的完整结束结果。
5. 两个产品文件与新测试以 Ruff isolated E/F/W/B、120列检查，**All checks passed**。仅缩短新增测试函数名以满足120列，无产品语义再变。

## 精确行为声明与交接

- 空框依序 `paste_at_end(first)`、`paste_at_end(second)`，四组URL均按原顺序完整保留；文本为 first、换行、second、换行。第三次贴second返回dup=1。没有更改Route.key的返回值。
- MainWindow中拒绝页原文保留，不占真正主页账号任务；不同页已有活跃任务时原文保留并显示忙提示。
- 完成缓存仅同paste_key复用。新页不会通过retry误用原spec.url；原有同URL重贴恢复本次选项、复用原行、移到手动队尾的回归全部通过。
- 完整规则、四组URL与DONE两例已发G1，供窄行为pin声明；未修改其 `tests/tools/v018_pin_rules.py` 或大型模型。
- 最终产品 SHA256：`mw_input.py=07da38c3474e9d58c76b2708d04decc36e67606521d59296b11fa33f8990c8ea`；`bulk_input.py=5e3b1776aaf5ef94b1a69c6290d13ef734cde15e23879604a24abb344936c152`。已通知G2以此快照跑E1–E8，主代理可开始整体门禁。

## 原78项对账

另建 `v018-audit-ledger.md` 逐条审查，不把原审计存在当成当前仍坏，也不把有源码实现当成本轮已独立复现关闭。脚本解析原JSON与Markdown表，得到 **78行、78唯一id、missing=[]、extra=[]、duplicate=[]**。当前分类归并为：34项有本轮闭环证据（含共享根因/仅当前版的明确限制）、27项有实现与专用验证、1项部分闭环、2项未复现、14项仍缺专项或整体证据；同根ID不重复宣传独立修复数。

G2的data-8/dialogs-8/dialogs-11及共享input-6已按其真实5失败→修复、最终101通过证据更新。input-2/3/4/8/10/11等尚未用正式本轮场景反证的只记录源码线索；lifecycle-6明确区分Run注册与Windows Startup-apps许可，不读写用户注册表。gates-1/2/4保留给主代理整体运行证据，未以定向通过代替全套。

账内提供5个v0.19完整用户流程建议，仅规划，没有开始新版本实现。父代理全套期间本组不继续修改稳定产品或运行大型门禁；若独立调查确认实际缺陷，先通知其暂停快照再协调最小修。
