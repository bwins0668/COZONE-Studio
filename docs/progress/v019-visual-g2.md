# 0.19 独立视觉核查（指定矩阵完成）

本组只读 root 产品源码，使用真实 MainWindow、Qt offscreen、系统 Fonts。每个截图进程单独 APPDATA/LOCALAPPDATA/USERPROFILE，关闭 update/health/autostart/clipboard/system proxy/自动订阅/恢复，Python socket/worker/子进程入口均拒绝并计数。使用 Product Design audit 流程实际查看保存后的原图；没有用几何或机械截图代替人工看图。

以下保留首批反证、诊断及中间失败；最终 **8 当前流程图 + 8 旧状态栏 + 8 新状态栏** 已完成，并逐张使用 view_image 实际查看。具体来源/范围见末节。不能将请求尺寸代替实际截图尺寸，也不代表整版发布验收。Qt offscreen 不证明 native Windows 交互或屏幕阅读器实机表现。

## 1. 基线：固定 15e cleanC 状态栏

来源 `C:/Users/lvgua/AppData/Local/Temp/og/v018-clean-20261113-c/src`，manifest commit 为 `15e686db364319b1b6383dc3fe6941a7288007e0`；本轮对 manifest 中所有 omnigrab Python 文件逐字节核对 archive_sha256，具体数量及结果见 `Temp/og/v019-visual-baseline-source-check.json`。不是用当前工作树冒充旧版。

已拍并实际查看两主题 1000×600、DPR1 两图；源码前后无变化，network/worker 尝试 0，子进程 exit0。首个状态文字墨迹距状态栏左边均 **2 逻辑像素**，原 main-12 要求 ≥8，现已得到真实失败证据，而非继续当作“实现对应未验证”。测量为同几何 QLabel 原图与文字透明图差分（RGB delta≥3），检测范围严格限于 label 区域；保留文字、几何、DPR、像素数与完整原图。

![旧浅色状态栏原图](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-pilot-old-light/status-1000x600.png)

![旧深色状态栏原图](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-pilot-old-dark/status-1000x600.png)

## 2. 当前：问题详情与帮助展开的矮窗口

pilot 两主题 DPR1 请求 1000×480，实际被最小布局撑到 **1000×565**，所以两图是失败证据，不是 480 通过。开始、路径入口首屏可见；帮助和问题详情同时展开时，内部滚动首屏只有帮助/模式切换，问题表在其下方。原图完整保存，没有裁掉溢出部分来冒称符合窗口尺寸。

![当前浅色：请求480实际565](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-pilot-current-light/problems-1000x480.png)

![当前深色：请求480实际565](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-pilot-current-dark/problems-1000x480.png)

当前 pilot 状态文字同为 x=2px。已交 root 修状态 label 真实内边距，不改本组截图或测量阈值。

## 3. 键盘：真实按键而非槽函数冒充

pilot 中 Ctrl+Return 与小键盘 Ctrl+Enter 各创建 1 个正确 URL 的 queued 任务，队列始终暂停，worker 尝试 0；这里只证明显式接收快捷键，不冒称完成下载。Esc 从问题表收起详情、回输入、主窗仍可见，均成立。

Tab 80 步中，进入表后 65 步一直在 QTableView，currentIndex 按三行三列循环，始终到不了编辑/移除/复制；完整轨迹在 `Temp/og/v019-visual-layout-probe/result.json`。root 采用 `setTabKeyNavigation(False)` 后，独立正式 Qt 回归已证明 Tab 依次到编辑→移除→复制，Shift+Tab可逆，焦点按钮 visibleRegion 非空。

`tests/test_v019_visual_boundaries.py` 首轮 1 failed / 2 passed，1.77s。状态墨迹与键盘已在 root 最小修复后通过；矮窗口经两次 resize 后仍实际 1000×511，window minimumSizeHint 699×511，central 699×444，480 尚未通过。原始日志 `Temp/og/v019-visual-boundaries-first.log`。

## 4. 证据与下一步

工具仅写 Temp：`C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-audit.py`。每轮 result.json 留全部产品 Python 文件 before/after SHA、源码导入路径/版本、环境、DPR、字体、真实尺寸、status 差分、控件矩形/可见像素、键盘轨迹、退出/清理异常。最初四个 pilot 前后源码均未变。`v019-visual-layout-before` 诊断轮恰遇 mw_input/settings 并发变化，已明确只作 minhint 诊断，不能并入最终同源矩阵。

该阶段 root 准备中央内容溢出滚动的几何方案，本组按协调暂停扩矩阵，等待嵌套滚动与键盘反证。没有修改产品源码、安装包或访问真实用户数据。

## 中间修复与帮助异步边界（尚非最终矩阵）

root 新增中央 body_scroll，toolbar/status/notice 固定在外；原详情保留内部有界滚动。独立三项复验 3 passed / 1.26s。随后本组将真实 Tab→edit/remove/copy、Shift+Tab、Esc 的可见像素检查明确参数化到 1000×480 和 1280×600，4 passed / 1.70s，日志 `Temp/og/v019-visual-boundaries-nested.log`。没有把未查看的中间截图当最终视觉通过。

root 随后四模块组合发现迟到 bulk summary→自动首次帮助判断会关闭手动帮助；本组收到后再次暂停，**完整 24 图矩阵此时尚未启动**。本组测试 problems 与 Temp 截图工具均已由直接 set_help_visible 改为真实 help_button.click（已有打开状态则先点关，再点开），最终须以真实手动帮助流程重新拍摄。此前 direct-help pilot 只保留作实际高度与 Tab 圈闭反证，不宣称覆盖手动帮助的晚到优先级。

## 5. 最终 24 图、键盘与来源结论

最终目录 **`C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-final-44cc3db3d7`**。12 个独立进程严格顺序，共 **19.1624s、全部实际 exit0**；24 张主窗原图外有 24 张 statusbar 辅助测量图，辅助图不混入主图计数。本组已逐张 view_image 看完全部 24 张主图，并检查各 result/原始 stderr；0 network/process/worker 尝试、0 fatal 匹配、0 清理异常。

范围内结论：当前八个问题/帮助流程均为请求的真实逻辑尺寸，开始与路径入口首屏可见，问题原因可读；1000×480 并不同时展示所有任务表/全部问题，使用明确的内外滚动承载后续内容。Tab 轨迹在两层滚动中实际到达开始、打开/修改/检查位置、编辑/移除/复制，并记录焦点控件的可见像素；Esc 收起详情后输入有焦点且真实可见。四个主题/倍率进程内，Ctrl+Return 与小键盘 Ctrl+Enter 分别各接收一个正确 queued URL，队列保持暂停，worker 为 0。本矩阵不把快捷键入队冒称下载完成。

独立正式 Qt 回归最终 **4 passed / 1.66s、exit0**，`Temp/og/v019-visual-boundaries-final.log`；已改用真实帮助按钮，并在两种尺寸下反证 Tab/ShiftTab/Esc 的可见像素。root 在组合中另发现并修复 Esc 仅改焦点却未把输入滚回可见范围，最终 matrix 的八个 Esc 检查均为 input_focused/input_visible_pixels/details_collapsed/window_visible 全 true。Ruff 通过。

| 主题 / DPR | 当前问题 1000×480 | 当前问题 1280×600 | 旧状态 1000×600 | 旧状态 1280×600 | 新状态 1000×600 | 新状态 1280×600 |
| --- | --- | --- | --- | --- | --- | --- |
| 浅 / 1 | [图](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-final-44cc3db3d7/current-problems-1-light/problems-1000x480.png) | [图](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-final-44cc3db3d7/current-problems-1-light/problems-1280x600.png) | [图](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-final-44cc3db3d7/old-status-1-light/status-1000x600.png) | [图](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-final-44cc3db3d7/old-status-1-light/status-1280x600.png) | [图](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-final-44cc3db3d7/current-status-1-light/status-1000x600.png) | [图](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-final-44cc3db3d7/current-status-1-light/status-1280x600.png) |
| 深 / 1 | [图](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-final-44cc3db3d7/current-problems-1-dark/problems-1000x480.png) | [图](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-final-44cc3db3d7/current-problems-1-dark/problems-1280x600.png) | [图](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-final-44cc3db3d7/old-status-1-dark/status-1000x600.png) | [图](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-final-44cc3db3d7/old-status-1-dark/status-1280x600.png) | [图](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-final-44cc3db3d7/current-status-1-dark/status-1000x600.png) | [图](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-final-44cc3db3d7/current-status-1-dark/status-1280x600.png) |
| 浅 / 1.5 | [图](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-final-44cc3db3d7/current-problems-1.5-light/problems-1000x480.png) | [图](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-final-44cc3db3d7/current-problems-1.5-light/problems-1280x600.png) | [图](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-final-44cc3db3d7/old-status-1.5-light/status-1000x600.png) | [图](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-final-44cc3db3d7/old-status-1.5-light/status-1280x600.png) | [图](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-final-44cc3db3d7/current-status-1.5-light/status-1000x600.png) | [图](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-final-44cc3db3d7/current-status-1.5-light/status-1280x600.png) |
| 深 / 1.5 | [图](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-final-44cc3db3d7/current-problems-1.5-dark/problems-1000x480.png) | [图](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-final-44cc3db3d7/current-problems-1.5-dark/problems-1280x600.png) | [图](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-final-44cc3db3d7/old-status-1.5-dark/status-1000x600.png) | [图](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-final-44cc3db3d7/old-status-1.5-dark/status-1280x600.png) | [图](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-final-44cc3db3d7/current-status-1.5-dark/status-1000x600.png) | [图](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-final-44cc3db3d7/current-status-1.5-dark/status-1280x600.png) |

![最终浅色1000×480](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-final-44cc3db3d7/current-problems-1-light/problems-1000x480.png)

![最终深色150%1000×480](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-final-44cc3db3d7/current-problems-1.5-dark/problems-1000x480.png)

状态栏精确结论：旧 15e 八图均 **2px、未达原≥8要求**；新八图均 **10px、达到≥8要求**，当前问题八图同样为 10px。DPR1.5 的像素图真实为 1500×720 / 1920×900，按 1.5 换回逻辑像素测量，未把设备像素冒作逻辑像素。

来源：旧版 117 个产品 Python 文件、新版 130 个，整段与每子进程 before/after 完全相同。规范映射摘要分别 `0a5b55c65e6ef1400847cc0e12c834eb16722e3a126c0941932408f1b9e664d3` / `ea1f57a9e03b2f4121c4acb5584605e04e773055bb630da4dba1bcf68e61ac27`。机器可审核索引在 [evidence/v019-visual-g2-summary.json](evidence/v019-visual-g2-summary.json)，含每张 PNG/raw JSON SHA、环境来源、实际尺寸、像素、DPR、键盘结果、独立日志 SHA 与人工查看范围。

保留两项来源/验收限制：**main-12 只完成“首墨边距”半项，“长总结行动尾部被截”没有在空队列状态图中复验，不能整项关闭。**root 在本矩阵结束后通知将补 BT-only/mixed 实际保存根上下文；原 24 图仅代表上述当时字节，不改标签冒称后来版本同源，后续应由 root 声明精确差异并做小 BT 场景补证，无需本组重复全矩阵。没有新增本组视觉阻塞问题；整版全套/发布门禁仍独立执行。

## 冻结违例与 BT 补证暂停

收到 root 的 BT 上下文只读审查任务后，本组发现未锁住的 membership/getitem 竞态，并错误把“产品冻结”理解为仍可追加自有测试。实际在 `tests/test_v019_experience_review.py` 追加 1 个节点，UTC `2026-11-12T19:53:25.4972196Z`（JST 04:53:25），SHA `58AD64FB475E3FD9C845013CC95C91B4952DFDAC12A93B1AB4C478FDA260C08A`；紧接单节点运行得到 **1 failed / 1.17s、exit1**，日志 `Temp/og/v019-path-context-race-red.log`，mtime UTC `19:53:27.4237036Z`。真实 TaskMap membership 返回 True 后，后台使用原子 withdraw 摘掉同一任务，GUI 继续 getitem 触发 `input_experience.py:125 KeyError`。

已立即完整报告 root，停止写入/测试/截图，没有暗回滚该测试。functional-A 因该测试文件变化必须保留 source_changed，不能当作最终同源通过；本组未修改产品，原 24 图与其固定哈希证据不变。root 此轮结束后使用现有纯内存 peek_wait_snapshot DTO 修正该 GUI 竞态。BT-only/实际 pinned/混合三态的 6 张补图尚未执行，须等待 root 明确重新授权；不能把计划补图写成通过。

## 后续明确授权下的 BT 六图补证

在 functional-A 退出、主题/行数小对照完成、root 明确重新授权后执行；不与上段暂停时刻混淆。最终新目录 `C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-bt-aca97cad3a`，六独立顺序进程、**7.58346s、全 exit0**，1280×600、DPR1、浅深两主题。全部六张已实际 view_image 逐张查看。

| 场景 | 画面/元数据观察 | 浅 / 深 |
| --- | --- | --- |
| BT-only 配置预览 | 位置是配置 BT 根，明确续传服从实际任务根，未冒用网页根；未知权限说明保留 | [浅](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-bt-aca97cad3a/bt-config-light/bt-config-1280x600.png) / [深](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-bt-aca97cad3a/bt-config-dark/bt-config-1280x600.png) |
| 已接收实际 pinned | 真实 TaskSpec.out_dir 与配置 BT 根不同，字段显示实际续传 pinned 根，修改入口上下文为 BT | [浅](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-bt-aca97cad3a/bt-pinned-light/bt-pinned-1280x600.png) / [深](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-bt-aca97cad3a/bt-pinned-dark/bt-pinned-1280x600.png) |
| BT + 网页两个实际根 | 说明完整列实际 pinned 与网页根，两行可读；接收为2，未写成同一个位置或已经下载 | [浅](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-bt-aca97cad3a/bt-mixed-light/bt-mixed-1280x600.png) / [深](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-bt-aca97cad3a/bt-mixed-dark/bt-mixed-1280x600.png) |

![混合两个实际根](C:/Users/lvgua/AppData/Local/Temp/og/v019-visual-bt-aca97cad3a/bt-mixed-light/bt-mixed-1280x600.png)

六进程均临时三 profile，0 网络/worker/路径 helper 启动，前后产品源码完全相同；这是保存位置显示证明，不冒称实际 BT 下载/续传或写权限验证。只读核对 root 使用 `peek_wait_snapshot(...).tasks` 的 out_dir/platform，从已存在内存 DTO 得实际根；默认预览无目录探测。原 membership/getitem 竞态不再存在于该分支。

相对原 24 图，实际哈希差异为六文件：`core/input_analysis.py`、`gui/input_details.py`、`gui/input_experience.py`、`gui/mw_bulk.py`、`gui/mw_input.py`、`gui/mw_layout.py`。完整旧→新 SHA 在 [evidence/v019-bt-visual-g2-summary.json](evidence/v019-bt-visual-g2-summary.json)；不说成“只有 BT 一行”，也不把原24图改标为后来字节。后续 receipt_details 键盘专项另由 G3 负责，未在本组截图中覆盖该对话框。

首个 BT Temp 工具在 `v019-visual-bt-eefbb226aa` 把场景初始化错误插入两次，第二次 try_add 查重返回 None 后访问 id，产生脚本失败；是本组夹具错误，不是产品反证。失败产物与 preparation-failure.json 原样保留，纠正工具后使用新目录完整重拍六图，无覆盖旧失败。新增补证未揭示本组产品视觉阻塞问题。
