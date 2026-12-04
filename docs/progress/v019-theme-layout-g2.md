# 0.19 首轮诊断后的主题/行数独立复核

本轮来源：`Temp/og/v019-functional-a`，实际退出 exit1 / 499.094s，6417 selected；不是稳定发布门禁。root 已保存原始 trace、owned-worker-stop、owned-phase-stop 与源码变化说明。此处不复写或覆盖完整轮失败。

gw6-60364 原始 JSONL 实际先后：`test_v014_e2e_youtube` → `test_first_login_gate` → `test_v014_pins` → `test_gdl_media` → `test_v013_e2e_sched` → `test_v016_errata`，共 83 个 setup。最后只有 theme errata 的 call 开始，180s 原始栈为 `test_v016_errata.py:123 T.apply('dark')` → `theme.py:682 app.setStyleSheet(css)`。这不支持将其归为像素扫描循环。

两条旧行数原始失败：1280×800 得 13 行 <14；1180×760 得 11 行 <13。旧 `test_visible_task_rows` 的阈值与 golden/reference/rules 尚未更改。新常驻路径/摘要区域占用高度是可见差异，需实际最小对照、声明布局变化或恢复原可见行数，不能只把阈值下调。

下一步仅小型独立 Qt/native probe，明确 30s 父进程总界限，使用原 Popen 句柄终止并保存退出状态；faulthandler 只写 5s 栈、不 exit，避免重演 Windows 原生退场悬挂。比较少量真实主窗隐藏遗留与 shutdown/hide/deleteLater/flush 的差异，先报告实际红和根因后才请求 root 修改产品。没有扩大到全套或长负载。

## 实际对照与有限根因

Temp 原生 probe（每进程独立 30s 总上限，faulthandler exit=False）实际全退出 0，原 Popen handle 的 wait/poll 验证退出，没有按模糊进程名/PID杀其它进程。不是生产 GC 改动：probe 的 Qt 后禁 GC 仅复现本仓既有 pytest 配置。

| 主窗收尾 | 样本 | switch前 MW / widgets | dark / light调用秒 | 原生进程总秒 |
| --- | --- | --- | --- | --- |
| 旧 hide +停调度/indexer | 1 | 1 / 230 | 0.06950 / 0.06958 | 0.798 |
| 旧 hide +停调度/indexer | 10 | 10 / 2291 | 1.87483 / 1.80332 | 6.057 |
| 旧 hide +停调度/indexer | 15 | 15 / 3436 | 3.68051 / 3.54092 | 11.331 |
| _shutdown→hide→deleteLater→flush | 15 | 0 / 0 | 0.00225 / 0.00097 | 2.369 |

该对照支持遗留对象使全应用 QSS 重排成本累积；小样本会真正返回，不足以称确定死锁，也不把原完整前缀的 180s 全部耗时归为已精确解释。没有删除主题切换、修改 theme/绘图/GC 生产代码或扩大超时。

root 随后授权仅修 `tests/test_first_login_gate.py` 的实际生命周期；统一已有 close helper，并用于 fixture、显式重启 w2 和 takeover 独立主窗，共四处收尾路径。所有原断言保持。没有改旧 golden/reference/rules。

## 实际短前缀的反事实与修后验证

选 7 个原 first-login 场景（真实设置/精简登录/订阅/重启/托管）+ 完整原 errata 5 项，共12节点，字体移除/原主题往返/图标 clone 测试均保留。Temp 插件仅将 close helper 在运行内替回旧方式，作为有边界的旧收尾反事实，不修改原测试文件回滚证据。

- 旧方式：**12 passed / 17.45s**，原生 PID65832，30s预算内 exit0，theme前 **9 MW / 4149 widgets**，原 theme call **7.76199s**。目录 `Temp/og/v019-qt-prefix-91b84c9b10`。
- 正式 fixture 修后同节点：**12 passed / 8.62s**，PID30836，30s预算内 exit0，theme前 **0 MW / 7 widgets**，原 theme call **0.02006s**。目录 `Temp/og/v019-qt-prefix-cf9b8145ac`。

前缀原生程序及 inventory/trace/日志 SHA、每个源进程原句柄与实际退出在 [evidence/v019-theme-layout-g2-summary.json](evidence/v019-theme-layout-g2-summary.json)。这里不冒称重跑过完整41项 first-login 或完整原83节点前缀，也不把有限对照当新全套稳定门禁。

## 可见行数保留原要求

root 按空 rows、非 bulk、无历史 receipt、无 pending、帮助显式隐藏时收起完整 panel；新分析/receipt/pending/帮助均恢复，更多菜单提供真实“使用提示”入口，避免隐藏后不能重看。首次帮助展示时仍保留路径。此为产品显隐优化，不是降低旧行数标准。

本组独立复验原两节点 `size0-14` / `size1-13` + 本组四个尺寸/键盘/墨迹节点：**6 passed / 2.23s，exit0**；实际进程 PID14904，owned 30s界限内正常退出。`test_v016_g1_layout.py` 原 **14/13** 阈值未改，也未给新布局虚构另一套更低要求。记录 `Temp/og/v019-qt-prefix-a4e4690417`。相关测试 Ruff 通过。

## B 轮慢尾与生命周期所有权的独立反证

B 轮已由 root 实际收口：exit1 / 977.734s，6433 selected，6343 call passed / 3 failed / 6 call skip，62 setup skip；19 个 visual 节点没有 started/teardown。HEAD、源码和依赖未变化。此轮是未完整完成的诊断，不是完整门禁通过。慢尾观察是 dark setup/teardown 44–52s，像素 call 仍毫秒；不能因此将所有历史 native 卡点说成确定死锁。

root 在 B 冻结期间明确授予 Temp 隔离生命周期实验例外；仓库源码/测试/HEAD未修改。五个顺序、独立、三 profile 隔离的原生进程，各保留原 Popen handle，30s 总界限。socket/DNS/Popen 拒绝器实际 attempts=[]，无网络/worker；各 trace 为空，全部正常 exit0，无超时或终止。counterfactual 仅继承原 `_ExperienceKeys`，使用 window property setter 存 weakref；原 __init__/eventFilter 分支不复制。

| 场景 | 丢局部引用后 | 显式 GC / events 后 | PID / 实际进程秒 | Temp/og 原始目录 |
| --- | --- | --- | --- | --- |
| plain QMainWindow + current Keys | 1 widget，window/Keys C++ valid | GC 收4，destroyed 两者，0 widget | 39396 / 0.353 | v019-keys-lifetime-plain-current-80135dcc |
| plain + weak Keys | 立即 destroyed，0 widget | GC 收0，保持0 | 63164 / 0.340 | v019-keys-lifetime-plain-weak-69f369b2 |
| 真实 MW，停后台、不删除，current | 1 MW / 229 widgets | GC 收0；events 后仍1 MW / 227 widgets | 47732 / 0.640 | v019-keys-lifetime-real-current-addf488a |
| 真实 MW，停后台、不删除，weak | 同样1 MW / 229 widgets | GC 收0；events 后仍1 MW / 227 widgets | 50812 / 0.649 | v019-keys-lifetime-real-weak-5595c9b5 |
| 真实 MW，显式 deleteLater + flush | window/Keys destroyed，0 MW / 0 widget | Python wrapper 因其它引用仍存，但 C++ invalid；保持0 widget | 65740 / 0.654 | v019-keys-lifetime-real-delete-877de4f0 |

这些结果证明 plain 强引用构成可 GC 的环，不能称 QApplication filter 永久强根；weak 在 plain 可避免环，但真实 MW 还有其它引用或绑定链，**weak alone 不是真实主窗保留的修复**。显式 C++ 删除能移除 QSS 的目标控件，但不能据此全局删除旧测试窗体：`conftest.quiesce_leaked_windows` 明文保留它们，避免 parentless、仍在运行的 QThread 随 GC 析构产生 qFatal。没有修改产品 weakref、GC、绘图或全局删除策略，也没有宣称所有泄漏已修。

Temp 工具：`v019-keys-lifetime.py`、`v019-keys-lifetime-launch.py`；每个目录有 events.jsonl / trace.log，旁边保存 native.log / execution.json。真实 MW 试验停 scheduler、bulk、indexer、所有 QTimer，并关闭 input/path controller，不以 `_shutdown` 自动移除 filter 改变 A/B 条件。

## 像素模块完整隔离的事实与限制

root 已将完整 `tests/visual/test_visual_theme.py` 的 38 节点移入现有 SERIAL_VALIDATION_MODULES。原像素用例、参数、断言、对比度/尺寸阈值不变；fresh 独立 pytest 进程实际 **38 passed / 1.12s**，本组只读核对 `Temp/og/v019-isolated-pixels.log` 原始结尾。该单模块不创建 MainWindow，原每例 theme_name setup/teardown 对全应用切换主题，与前序旧窗体保留存在资源耦合；隔离旨在恢复像素测试的独立性，不是产品主题性能修复。

`pytest_collection_modifyitems` 对同一个 item.path.stem 使用互补的 phase 判定，因此需要后续实际 collection 证明 functional∪timing 等于 all、交集为空、38节点恰迁移；还需完整 serial 阶段验证前序实际没有再次污染。目前的单文件通过不代替这两项，也不抹去 B 的失败和未执行节点。

## 真实新配置日志抽屉几何反证

解除冻结后 root 仅授权本组做隔离几何 probe；本组未改产品或旧阈值。`Settings.load()` 真实新 profile，`onboarding_state=pending`，1000×640、Qt offscreen，启动首次帮助按真实时序自动出现。记录：

1. 一次 processEvents 后关闭状态 split 总高471、sizes=[437,30]，coach/panel 隐藏，记忆 `_log_h=135`。
2. 点击日志的即时结果成功 sizes=[332,135]。
3. 下一次 processEvents 帮助显现，panel 高159；split 总高骤缩到304，sizes=[210,90]，原严格条件 `90 > 30+60` 真实失败。drawer floor90，而其当前 minimumSizeHint112。
4. 120ms 正常事件周转后，body 从527长到711，外滚动 max184，split 高488、sizes=[344,140]，原严格条件自然恢复满足；晚重施135得到[349,135]。

因此可观测机制是 late coach 与外层 QScrollArea 几何传播之间的瞬态压缩，证据不支持稳定空间不足或原 setSizes 一开始即算错。为 root 提供的方向是让外滚动承担必要内容高度，并在合适布局阶段保持期望日志尺寸；不建议 floor90→91、放宽 `>`、生产 processEvents 重入或只延长测试等待。probe 尾部最小高度实验在布局已稳定后做，不构成修复已验证。

目录 `Temp/og/v019-logpane-geometry-1bf8fae2df`，geometry.jsonl 保存各时刻 table_box/split/drawer/head/log/body/viewport/shell/panel/coach 的尺寸、hint/min/max/margins、scroll 与 helper attempts。PID23668，原 handle 440，30s界限内 **exit0 / 0.805s**，attempts=[]，trace空；工具为 `v019-logpane-geometry.py` / `v019-logpane-geometry-launch.py`。root 独占后续 mw_layout 修复，本组不修改旧 drawer 断言。

## 自然内容最小高度修复后的独立复验

root 最小产品修复将展开 drawer 最小高度设为 `max(closed_h+60, drawer.minimumSizeHint().height())`；没有加1、降低旧严格条件、生产 processEvents 重入或强占记忆135。root 原整个 layout 文件12P4.89s是其提供证据，本组另复用上述真实 fresh/late-coach 原生 probe 一轮，保留原先失败时序：

- 关闭仍[437,30]，点击立即[332,135]；下一 events 首次帮助出现后 **[188,112]**，drawer height112=其自然 minHint112，log height76，原严格 **112>30+60** 为真；此时 log visibleRegion 非空。原压到90的失效已被真实内容最小高度阻止。
- 正常事件周转后[344,140]；手调日志230、保存 UI 状态，再创建真实新 MainWindow，`_log_h==230`、`_log_open=True`、log 未隐藏，保存恢复反证通过。
- 实际进程 PID50836 / 原 handle436，30s预算内 **exit0 / 0.955s**，trace空、网络/DNS/worker attempts=[]。目录 `Temp/og/v019-logpane-geometry-fixed-24928eccaf` 保存 geometry.jsonl、PNG 与旁边 execution/native；Temp工具固定副本为 `v019-logpane-geometry-fixed.py` / `v019-logpane-geometry-fixed-launch.py`。

本组已通过 view_image 实际查看 `log-open-1000x640.png`，必须保留一个不同于尺寸断言的边界：首次帮助稳定后 body711 > viewport527，外 scroll 值0/max184，日志在当前视口下方（该时刻 log visibleRegion 高0），首屏截图只有上部输入/帮助/任务表和固定通知/状态栏，不能称“点击后稳定首屏即可见日志内容”。日志处于可滚动的 body 中，需要外滚到下方；本轮只证明最小内容高度和保存恢复修复，不把截图几何等同于无需滚动可见。该事实与图片已发 root，是否需打开后自动 ensureWidgetVisible 由 root 判断；本组不再追加测试/截图或改产品。Qt offscreen 不是 native Windows/屏幕阅读器验证。

## 聚焦日志与晚布局后可见性的最终小复验

root 随后最小调整为打开日志时聚焦 log，并由既有 `_Follow` 监听 Show/Resize，在 log 仍聚焦且展开时下一事件轮 ensureWidgetVisible；回调对关闭/改焦点不滚动。本组没有改该产品实现或测试，只按再次明确授权复用原 fresh/late-coach probe 一轮。

实际 `Temp/og/v019-logpane-visible-8aba2cf25e`：PID4408 / 原 handle452，30s总限内 **exit0 / 0.9768s**，trace空，socket/DNS/worker attempts=[]。下一次事件轮展开仍保持自然最低112，原 `112>30+60` 成立；晚帮助布局稳定后外 scroll 自动从0到98（max184），日志 `visible_log_height=29>0` 且 `QApplication.focusWidget() is w.log`，未手动滚动。保存用户调整230，再真实新主窗 `_log_h==230`、open=True、log未隐藏。

已实际 view_image 查看该目录 `log-open-1000x640.png`：日志标题、任务提示和内容提示行进入当前视口，固定通知与状态栏仍存在；可见高度29是实际值，日志总高104没有全部进入视口，不夸大为全高可见。输入区随外滚动位于上方，此次操作明确聚焦日志。先前“日志完全在外滚下方”的截图与证据保留，作为真实红→绿，不覆盖成最终源截图。此项只对该 Qt offscreen、1000×640、首次帮助场景的授权单轮负责，不代替完整 serial/functional 或 native Windows 验证。

本组到此停止所有仓库写入和 Qt/测试/截图运行，等待 root 新 collection、commit 与 C/serial；不继续扩大审查。
