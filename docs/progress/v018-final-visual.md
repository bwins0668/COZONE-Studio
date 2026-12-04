# 0.18.0候选版最终全景视觉验收

状态：100%与150%全景及真实可见空闲hint补图均已完成。四进程严格顺序，产品／截图源码137文件四轮前后完全一致。只完成本视觉门禁，不代表其它完整测试或发布门禁通过。

**后续来源变更声明**：functional-A后真实对象清理反证揭露通知条晚回调，父代理授权将NoticeBar.showEvent单行改为QObject context绑定。所以下述274全景＋4hint为该修复前源码；其当时前后哈希一致的结论保留，不等于与当前源码完全同源。没有覆盖旧图。新源补图与清单见本文末节，完整先红后绿证据见`v018-full-g4.md`。

- 输出根：`C:/Users/lvgua/AppData/Local/Temp/og/v018-final-visual-20261112-234650`。
- 使用既有venv-test，Windows Qt原生字体；light/dark，全注册场景，不带only。
- 两倍率各有独立子进程、临时APPDATA／LOCALAPPDATA／USERPROFILE及输出目录；QT_QPA_FONTDIR固定`C:/Windows/Fonts`。截图脚本自身再为每主题隔离APPDATA、禁WebEngine／真实worker／真实更新检查。
- 临时wrapper只读取源码并启动既有截图脚本，分别保存source-before／after.json、environment.json、execution.json和完整render.log。哈希覆盖omnigrab全部Python源码、截图场景／脚本及qt_helpers；文档不计入产品快照。
- 100%先运行；完成退出／JSON／fatal检查与人工样图后，等待父代理明确放行再运行150%，未与另一倍率并行。
- 主hint另拍真实可见空闲主窗，不能把已有任务／sticky的主场景当作hint呈现。两个倍率各浅／深补图已完成。

## 100%实际结果

| 验证 | 结果 | 证据 |
| --- | --- | --- |
| Windows全景进程 | exit0，112.422s | native-100/execution.json、render.log |
| 注册场景 | 浅68／深68，共136PNG | checks.json与磁盘PNG逐项核对 |
| 自动检查 | 0 finding，0 missing，0尺寸mismatch | native-100/verification.json |
| 原生异常 | log无fatal／AV／timeout／QObject／QPainter匹配 | 原始render.log，未仅凭exit0 |
| 产品与截图源码 | 137文件前后完全一致 | source-before.json与source-after.json |
| 哈希清单SHA256 | 前后均8f7dd24479d8be0cf9813dec183c5836bd940fa4ba1f994f529f2a299d96a046 | 独立verification.json |

主hint补图是另一个独立Windows进程（hint-100），2.0s／exit0，浅／深各1PNG。保留原MainWindow的startup hooks，设置禁更新／自动订阅／健康探测、无任务且无tray；使用Qt真实show而非WA_DontShowOnScreen。每主题独立临时APPDATA，真实断言窗口与NoticeBar可见、当前文案确为四新平台、“查看平台”动作、无sticky、呈现前once不存在／呈现后存在。原始socket connect／connect_ex及worker入口设拒绝并累计，实际0次尝试；没有WebEngine或真实平台请求。hint-100/result.json与execution.json保存行为、DPR1.0和截图路径；137源文件前后同样未变。

### 100%人工抽查（与自动检查分开）

已实际查看7图：light/settings_platforms@default、dark/settings_platforms@default、light/maintenance_cleanup@default、dark/maintenance_cleanup@default、dark/main@1000x640、hint-100/light-idle-hint及dark-idle-hint。

- 平台页表头／徽标／胶囊可读，默认选中IG的完整详情可读，保存／取消可达；窄列允许省略，未把它误作完整路径全部可见。
- 维护页两主题的清理按钮、大小与说明可读；560px默认小窗保留垂直滚动，最后一项的部分行会在滚动区下方，符合小屏可滚动边界。本全景fixture不含四BT数据行，四BT行桌面无滚动／小屏可滚动由独立4项正式Qt回归支持，不能假称本图覆盖了四BT情形。
- 1000×640深色主窗的输入／状态筛选／平台筛选／任务表／通知动作／底栏可读，表允许垂直滚动；非全部任务同时展示。
- 浅／深真实空闲主hint四平台文案与“查看平台”按钮完整可读；截图时主窗无任务，未制造hint强抢已有反馈来换取画面。

未声称全部138张逐图人工验收，也未以0 finding代表完整键盘／屏幕阅读器验收。全景主要使用WA_DontShowOnScreen的Windows原生渲染；真实onscreen可见性只在hint补充场景验证。

## 150%实际结果

父代理明确放行后启动独立150%进程，和100%顺序运行，profile隔离目录为native-150-profile。

| 验证 | 结果 | 证据 |
| --- | --- | --- |
| Windows全景进程 | exit0，111.25s | native-150/execution.json、render.log |
| 注册场景 | 浅69／深69，共138PNG；每主题比100%多一张853×1019半屏主窗 | checks@150.json |
| 自动检查 | 0 finding，0 missing，0尺寸mismatch | native-150/verification.json |
| 原生异常 | log无fatal／AV／timeout／QObject／QPainter匹配 | 原始render.log |
| 产品与截图源码 | 137文件前后完全一致，清单SHA与100%相同 | source-before.json与source-after.json |
| 真正可见空闲hint | 两主题各1PNG，1.969s／exit0，实际DPR1.5 | hint-150/result.json、execution.json |
| hint网络／worker入口 | 0次尝试 | result.json的network_attempts空列表 |
| 实际字体 | Segoe UI Variable Text，9.5pt；QTextLayout中文字形rawFont为Microsoft YaHei UI | hint-150/result.json；并非只凭FONTDIR环境变量猜测 |

150%另实际查看7图：light/dark各自的settings_platforms@default@150、maintenance_cleanup@default@150；dark/main@853x1019@150；hint-150/light-idle-hint与dark-idle-hint。

平台页默认图1080×986，表格／详情／保存取消可读；维护默认1170×840仍以滚动区承载超长清理项；半屏主窗工具栏溢出入口与平台`+2`菜单可见、筛选不会遮住任务表，信息列按剩余宽度省略；两主题空闲hint完整呈现，按钮可见。未对所有138张逐图人工验收，也未通过截图证明键盘激活行为或屏幕阅读器实机表现。

## 汇总与交接

- 新全景为136＋138＝274PNG，另有hint补图2＋2＝4PNG，共278；和旧的设置等子集60×2数字完全分开。
- 四轮source清单哈希均为`8f7dd24479d8be0cf9813dec183c5836bd940fa4ba1f994f529f2a299d96a046`；无产品改动、无图像修饰、无自动finding删除或断言放宽。
- 人工抽查两个倍率各7，共14图；完整PNG／JSON／日志保存在临时输出根，父代理已收到6张100%与6张150%重点图的绝对路径，供独立抽查。
- 最后hint进程退出后立即通知父代理可启动完整矩阵。本代理不再运行图形任务。源码未发布，后续整套、格式／打包及真实部署仍由父代理分别验收。

## 后续单行生命周期修复的新源hint补图

在父代理随后单独授权NoticeBar真实晚回调修复后，以同样隔离／字体／真实可见空闲场景顺序运行两个补充进程，输出到**新目录**，原138／136全景及原hint不覆盖：

- `hint-context-100`：2PNG，2.297s，exit0，DPR1.0。
- `hint-context-150`：2PNG，2.062s，exit0，DPR1.5。
- 两者网络尝试0，原始render.log无RuntimeError／Traceback／fatal／timeout；显示前once不存在、真实bar可见后once存在，动作“查看平台”，非sticky。
- 新137文件清单前后相同，SHA为`818d242ba5aab3f5ee4ca404c19d989d54ff37ce6ce1a8ffcc32dcb2dbe3a169`。与旧全景137清单逐项比较，仅`omnigrab/gui/notice_bar.py`变化；产品实际一行context参数变更，不改样式／布局／字体。
- 已实际查看新100%浅hint、150%深hint，文字与动作均可读；不声称其它两张新hint或274张旧全景都经过新源逐图人工验收。

这4张作为单点修复后的独立视觉补证，不重新归并成旧全景“新源码全部重拍”的统计。下一轮完整门禁仍需父代理使用新的候选源码快照。
