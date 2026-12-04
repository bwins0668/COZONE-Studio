# OmniGrab GUI / UX 审计（v0.5.0，git 2cbd5b0）

- 范围：`omnigrab/gui/*`（app / main_window / task_model / settings_dialog / login_dialog / subscriptions_dialog / update_dialog / library_dialog）、`core/settings.py`、`__main__.py`、`OmniGrab.spec`、`build.ps1`、`README.md`，以及 GUI 依赖的 `core/scheduler.py`、`core/library.py`、`core/subscriptions.py`、`core/updater.py` 的接口部分。
- 方法：通读源码 + `pyflakes` + 在 venv 中以 `QT_QPA_PLATFORM=offscreen`、`APPDATA` 重定向到 `%LOCALAPPDATA%\Temp\og\audit_*` 启动真实 `MainWindow` 做量测（状态栏/工具栏/设置对话框尺寸、驱动器缺失、`--tray` + 任务恢复、子串去重）。未登录任何平台，未触碰真实 `%APPDATA%\OmniGrab`。离屏平台没有中文字体，截图只用来看布局。
- 严重度：critical（无人值守场景下功能静默失效 / 数据损坏）、high（用户明显遇到且没有绕过办法）、medium（偶发或有绕过办法）、low（打磨项）。
- 行号均对应 v0.5.0 源码。

---

## 一、线程安全（Qt 线程模型）

| # | 严重度 | 位置 | 现象 / 风险 | 触发 | 一行修法 |
|---|---|---|---|---|---|
| A1 | low | `main_window.py:781`, `scheduler.py:394-397` | `TaskState` 对象在 worker 线程（`_log` 追加、`del st.logs[:1000]`）与 GUI 线程（`st.logs[-800:]`、`st.message`）之间无锁共享。CPython 下不会崩，但日志面板偶尔会显示截断/错位的一帧。 | 大量日志的任务 + 选中查看 | `on_change` 发送快照（`copy` logs 尾部）而不是活对象，或 GUI 读取时加 `sched._lock` |
| A2 | medium | `main_window.py:445-449`, `scheduler.py:333-338, 477-481` | `_shutdown` 杀掉子进程后，`_run` 线程继续走 `_finish → _write_log → on_change → bridge.changed.emit`；此时 `QApplication` 正在析构。从非 GUI 线程向正在销毁的 QObject 发信号是 PySide 退出期偶发崩溃/`QObject::~QObject: Timers cannot be stopped` 的常见来源。 | 下载进行中点退出 | `shutdown()` 里把 `self.on_change` 换成 no-op，并在 `_finish` 开头 `if self._stop: return` |
| A3 | low | `scheduler.py:690-694`（GUI 线程调用于 `cancel`/`remove`/`shutdown`） | `_kill_tree` 同步 `subprocess.run(taskkill)`；每个进程约 50–200 ms。取消 6 个任务或退出时 UI 冻结约 1 s。 | 多任务下载中点「取消」/「清除」/退出 | 在后台线程批量 taskkill，或 `proc.terminate()` 后由 `_run` 线程自行等待 |
| A4 | low | `library_dialog.py:397, 414` | `_scan_done` 在 GUI 线程 `t.wait(2000)`；`closeEvent` `wait(5000)`。扫描大目录时关窗最多卡 5 s。 | 重建索引进行中关闭窗口 | 取消后不 `wait`，用 `finished → deleteLater`，让扫描线程自然结束 |
| A5 | low | `library.py:583` | `AsyncIndexer` 为每个缺文案的媒体文件起一个 `threading.Timer` 线程重试；下载高峰每秒几十个短命线程。非 Qt 问题，但是资源浪费。 | 高并发下载 | 用单个延迟队列（`heapq` + 主循环 `get(timeout)`） |

**确认无问题**：三条非 GUI 线程通道（任务变化、更新检查结果、调度器通知）都经 `_Bridge` 信号 + `Qt.QueuedConnection`（`main_window.py:81-84`）；`_on_file_saved`（`:648`）只入队；`UpdateDialog._Worker` 与 `_ScanThread` 都是 QThread + 信号；全项目没有 `processEvents`；没有在非 GUI 线程创建 QTimer；`AsyncIndexer`/`updater.start_background_check` 都是纯 `threading`，回调只 emit 信号。

---

## 二、阻塞 UI / 同步 IO / 模态陷阱

| # | 严重度 | 位置 | 现象 / 风险 | 触发 | 一行修法 |
|---|---|---|---|---|---|
| B1 | high | `main_window.py:841, 845` | 下载目录所在驱动器不存在时 `Path(...).mkdir()` 抛 `FileNotFoundError [WinError 3]`（实测），槽函数异常未捕获。冻结版无控制台 → 点「打开下载目录」/双击任务**毫无反应**。 | 下载目录设在移动硬盘/网络盘后拔掉 | try/except → `statusBar().showMessage("下载目录不可用：…，请到设置里修改")` |
| B2 | high | `main_window.py:586-615`（不校验 `out_dir`）, `scheduler.py:506-535, 59` | 根目录不可用时任务照常入队；worker 的 `OSError` 文本不含 `_NO_RETRY` 关键词 → 被当作网络错误自动重试 20/60/180 s；同平台 3 个任务同类失败后触发「疑似平台改版：自动更新内核后重试」—为一块拔掉的硬盘去 PyPI 下载 gallery-dl/yt-dlp。 | 同上，多任务 | `_add_tasks` 先 `os.makedirs(out_dir)` 失败即提示；`scheduler._finish` 把 `WinError`/`PermissionError`/`No such file` 归为本地错误：不重试、不计入 `_failures` |
| B3 | medium | `engines/douyin_engine.py:184`, `scheduler.py:59` | 精简版抖音主页任务 `RuntimeError(LITE_HINT)` 同样不在 `_NO_RETRY` → 自动重试、随后「自动更新内核」。用户先看到「失败，20 秒后自动重试」「疑似平台改版」，真正的提示「需要完整版」被覆盖。 | 精简版粘贴 ≥3 个抖音主页 | `_NO_RETRY` 加「精简版」；或 worker 用独立 `t:error, permanent:true` 上报 |
| B4 | medium | `core/settings.py:118-120`, `main_window.py:951` | `settings.json` 与 `tasks.json` 直接 `write_text`，非原子。崩溃/断电/OneDrive 正在同步时写到一半 → `Settings.load()` 静默吞异常回到**全部默认**（下载目录、Cookie 方式、代理、时段全丢）；`tasks.json` 损坏则任务记录静默清空。`subscriptions.py:92-100` 与 updater stamp 已经是 tmp+`os.replace`，三处不一致。 | 低概率但后果大；`_auto_update_tick` 每小时重写一次 settings 放大窗口 | 与 subscriptions 一样 tmp + `os.replace`；`load()` 失败时备份坏文件并提示 |
| B5 | medium | `library_dialog.py:273-311, 323-327` | `refresh()` 在 GUI 线程同步跑 `search`+`count`+`stats` 并重建最多 500 行 `QTableWidget`；下载中 `lib.revision` 持续变化 → `_poll_changes` 每 3 s 整表重建 + `reload_filters()`（两次 `DISTINCT` 查询）。几万条作品时窗口开着就卡。 | 已下载内容窗口开着 + 下载中 | 查询放 QThread；poll 只在窗口 `isActiveWindow()` 时刷新，且用 `QTableView`+模型做增量更新 |
| B6 | medium | `update_dialog.py:121-122, 133-141, 275-279` | 对话框模态（`exec`）+ 打开即自动「检查」+ 检查期间禁用「关闭」且 `closeEvent` 拒绝关闭。`updater.check()` 最多 多镜像 × 10 s 超时 × 2 包 → 断网时用户被锁在模态框里可达一分钟。 | 断网/代理失效时点「内核更新」 | 只在 apply 阶段拒绝关闭；检查阶段允许关闭并让线程自然结束 |
| B7 | low–medium | `app.py:100-103` | 完整版每次启动 `import PySide6.QtWebEngineWidgets`，即使从不登录。源码环境已缓存时 0.03 s，冻结包冷启动要加载 `Qt6WebEngineCore.dll`（百余 MB）。Qt 6 只要求 `QApplication.setAttribute(Qt.AA_ShareOpenGLContexts)` 在创建 app 之前，模块本身可以延迟到 `webengine_available()` 再导入。 | 每次启动 | 先设 attribute，去掉启动期导入；需在冻结包上验证登录窗口仍正常 |
| B8 | low | `main_window.py:452-460`, `engines/dy_service.py:750-769` | `_shutdown` 同步 `stop_service(timeout=5, wait=3)`：socket 连接 + 轮询状态文件，退出最多卡 8 s 且无任何提示。 | 用过抖音主页后退出 | `wait` 缩到 1 s，或退出时只发 shutdown 不等待 |
| B9 | low | `main_window.py:998-1002` | `closeEvent` 的 `QMessageBox.question` 期间 `_auto_timer`/`_save_timer` 继续触发；订阅自动更新可能恰好在确认退出时加入任务，随后被 `_shutdown` 立即杀掉并记为「上次未完成」。 | 退出确认框停留超过一分钟 | 弹框前 `_auto_timer.stop()`，取消退出再 `start()` |
| B10 | low | `settings_dialog.py:57` | 构造时 `system_proxy()` 读注册表两次。微小。 | 打开设置 | 读一次存变量 |

---

## 三、流程 / UX

| # | 严重度 | 位置 | 现象 / 风险 | 触发 | 一行修法 |
|---|---|---|---|---|---|
| C1 | **critical** | `main_window.py:969-981, 467-482`, `app.py:124-125` | `--tray` 开机自启 + 「保留任务列表」：上次有未完成任务 → `_restore_tasks` **自动暂停队列**，提示只在状态栏显示 15 s 而窗口是隐藏的；`_auto_update_tick` 照常把订阅更新任务加进**暂停的**队列（实测：tick ran=True, queued=2, paused=True），`_check_auto_batch` 永不触发、托盘不报任何消息 → **无人值守模式静默失效**，直到用户某天打开窗口点「继续队列」。README 宣传的「开机自启 + 订阅自动更新 = 无人值守」在最常见的情况（上次关机时有任务）下不成立。 | 自启 + 上次退出时有排队/下载中的任务 | `start_in_tray`（或 `s.autostart`）时不暂停；或只给恢复的任务设 `not_before`，并在自动更新时若 `sched.paused` 则托盘气泡「队列已暂停，订阅更新未开始」 |
| C2 | high | `main_window.py:140-166, 882` | 工具栏 9 个纯文字动作 sizeHint **1245 px** > 默认窗口 1180 px → 「⬆ 内核更新」被挤进右侧 `»` 溢出按钮（实测 `qt_toolbar_ext_button` 可见、`['⬆ 内核更新']` 隐藏）。`_on_update_info` 把「（有新版本）」写在这个看不见的按钮上。窗口再窄一点「📝 日志文件夹」也消失。 | 默认窗口尺寸即触发 | 缩短文字（「日志」「更新」）、次要动作收进「更多」菜单、或改 `ToolButtonTextUnderIcon`+真实图标；并把「有新版本」同时写进状态栏永久标签 |
| C3 | high | `main_window.py:119-120, 916-938` | 状态栏永久 `QLabel` 全部片段同时出现时宽 **2028 px**（实测字符串：`运行中 1 · 排队 1 · 已下载文件 0 · 并发上限 6 · 2.4MB/s · 队列已暂停 · 1 个任务需要登录（右键任务可登录后重试） · 订阅自动更新：即将开始 · 等待下载时段 02:00–07:00（1 个任务） · X / Twitter 限流中，300 秒后恢复 · 限速 500 KB/s`）。标签被裁剪，且它从 x=2 开始 → **临时消息区域宽度为 0**：「恢复了 N 个任务」「跳过 N 个重复链接」「订阅更新：已加入 N 个任务」「平台多次失败」等所有 `showMessage` 通知完全不可见。 | 开了限速 + 时段 + 自动订阅，再有一个需登录任务 | 永久标签只放 `运行/排队/速度`，其余放 tooltip 或用 `QFontMetrics.elidedText`；重要通知改走 `_tray_message` 或日志面板 |
| C4 | high | 全局（无 `QLockFile`/`QLocalServer`） | 没有单实例保护。`--tray` 后台运行、托盘图标被 Windows 收进 `^` 溢出区后，用户再双击 exe 会得到第二个实例：两个 Scheduler 共用 `settings.json`/`tasks.json`/`library.db`/cookies，`_save_timer` 互相覆盖 tasks.json，订阅自动更新重复下载。 | 自启后再手动打开 | `QLockFile` + `QLocalServer`：第二实例向第一实例发 "show" 后退出 |
| C5 | medium | `main_window.py:611-614, 716-718, 973-978, 906-910, 830-835` | `spec.out_dir`/`proxy` 固化在 TaskSpec。改下载目录后：已排队任务、恢复的任务（实测仍指向 `E:\old_root`）、「重试失败」、「登录后重试」都写到**旧目录**（或因旧盘不在而失败→B2）。只有 cookies 在恢复/重试时刷新。 | 改过下载目录或代理 | 恢复/重试时统一 `st.spec.out_dir = self.s.out_dir; st.spec.proxy = self.s.effective_proxy()` |
| C6 | medium | `main_window.py:513` | `_append_input` 用**子串**去重：输入框已有 `…/nasa/p/ABC/` 时，拖入/剪贴板添加主页 `…/nasa/` 被当作重复丢弃（实测 added=0），状态栏还提示「没有支持的链接」。 | 剪贴板监听 / 拖放 | 按行集合或 `scheduler._url_key` 比较 |
| C7 | medium | `main_window.py:906-910` | 「🔁 重试失败」把 NEED_LOGIN 任务一起重试但不登录 → 必然再失败；而状态栏同时在说「右键任务可登录后重试」。 | 有需登录任务时点重试失败 | 跳过 NEED_LOGIN，或先弹「登录管理」 |
| C8 | medium | `main_window.py:837-842` | 任务文件夹被删后，双击/「打开文件夹」静默回退到下载根目录，用户以为打开的是该任务目录。 | 手动清理过下载目录 | 提示「该任务的文件夹已不存在，已打开下载根目录」 |
| C9 | medium | `main_window.py:884, 893-897` | `UPDATE_HINT` 用 `showMessage(…, 0)` 永久占用临时消息区，任何 4–6 s 的通知都会顶掉它且不恢复；叠加 C2/C3 → 「内核有新版本」没有可靠的提示通道。`_open_update_dialog` 无论是否更新都重置按钮文字。 | 启动检查到新版本后出现任意通知 | 「有新版本」作为永久标签的一段或工具栏角标，关闭对话框后按 `dlg.changed` 决定是否清除 |
| C10 | medium | `main_window.py:78, 332`（无 `saveGeometry`） | 窗口几何、分栏比例、列宽、「显示详细日志」、筛选都不记忆；`resize(1180, 760)` 在 1366×768 笔记本上超出可用高度（任务栏）。 | 每次启动 | `QSettings` `saveGeometry/restoreGeometry` + `splitter.saveState`，首启尺寸按 `screen().availableGeometry()` 收敛 |
| C11 | low | `main_window.py:291-303, 213, 215` | 任务表不能排序（未 `setSortingEnabled`）；列宽硬编码且不随内容；没有 Delete 删除任务、没有暂停快捷键、Esc 不清输入；`go.setDefault(True)` 在 QMainWindow 里无效（只有 Ctrl+Return 生效）。工具栏动作除「内核更新」外没有 tooltip（快捷键不可发现）。 | 日常 | 开启排序、`QAction.setToolTip` 带快捷键、加 `Delete` 快捷键 |
| C12 | low | `settings_dialog.py:27, 43-118`（实测 sizeHint 878×477，常规页 852 px） | `resize(720, 560)` 被最小尺寸覆盖成 878 px：常规页 13 行、复选框长句（「启动时检查下载内核（gallery-dl / yt-dlp）是否有新版本，有则在状态栏提示」）撑宽；再加 2–3 项就超出 150% DPI 的 1080p 屏。 | 打开设置 | 复选框只留短句、说明放 tooltip；常规页按主题分组（下载 / 外观 / 无人值守）或拆第四页「无人值守」 |
| C13 | low | 多处 | 中文用语不一致：工具栏「内核更新」/ 对话框标题「更新下载引擎」/ 设置「下载内核」；订阅窗「全部更新」vs 更新窗「更新全部」；筛选「已暂停/取消」实际只匹配 CANCELED（任务没有单独暂停态）；筛选「已完成」vs 状态列「完成」；「登录管理」/「设置 Cookie」/「登录 / Cookie」三个名字；引号混用 “” 与 「」（settings_dialog 两种都有）；README「X / Twitter」vs 界面「X(Twitter)」。 | — | 统一术语表：内核、全部更新、登录状态；引号统一「」 |
| C14 | low | `main_window.py:616-620` | 日期范围、保存文案、只补新内容、最多条数只在点「开始下载」时写入设置；单独勾选后关闭程序不保存——与设置对话框「立即保存」行为不一致；日期范围永不保存（合理，但没说明）。 | 勾选后直接关闭 | `toggled` 时即写 `self.s.*`（可延迟到 `_save_timer`） |
| C15 | low | `main_window.py:77`, `login_dialog.py:295-300` | 精简版界面没有任何地方标明「精简版」；用户只在登录或抖音主页失败时才得知。 | 精简版 | 标题加「精简版」，状态栏 tooltip 说明差异 |
| C16 | low | `main_window.py:352-353` | 托盘图标常驻（只要系统有托盘），即使「最小化到托盘」关闭；没有隐藏选项。 | 所有用户 | 仅在 `minimize_to_tray` 或 `start_hidden` 时 `tray.show()`，或加开关 |
| C17 | low | `main_window.py:383-386, 505-506, 426-433` | `tray_notify` 关闭 + 窗口隐藏时，「平台多次失败」与「订阅更新完成」只写进看不见的状态栏 → 通知丢失。 | 关闭气泡 + 托盘运行 | 把通知追加到一个持久的「通知」列表/日志面板 |
| C18 | low | `main_window.py:621, 628-629` | 「部分链接无法识别」在任务已加入、输入框已清空之后才弹，无法识别的行随之消失，用户没法修正重试。 | 混贴了不支持的链接 | 先弹再清，或把无法识别的行留在输入框 |
| C19 | low | `login_dialog.py:329-334` | 「退出登录」只删 cookies 文件；mode=file/browser 的平台状态显示「使用 cookies.txt」但按钮是「登录」，没有「停用」入口。 | 用 cookies.txt 的平台 | 按钮按 mode 显示「停用登录状态」→ 设 mode=none |
| C20 | low | `main_window.py:154-158` | 「📂 打开下载目录」放第一位且与「⚙ 设置」同级；最常用的「暂停/重试/清除」在分隔线之后。工具栏视觉层级与使用频率不符。 | — | 顺序：开始相关 → 队列操作 → 订阅/库 → 设置/更新 |

---

## 四、持久化正确性

| # | 严重度 | 位置 | 现象 / 风险 | 触发 | 一行修法 |
|---|---|---|---|---|---|
| D1 | medium | → B4 | settings.json / tasks.json 非原子写。 | | tmp + `os.replace` |
| D2 | medium | `core/settings.py:104-111` | `load()` 对 JSON 值不做类型校验：`"limits": []`、`"sleep": null`、`"cookies": "x"` 都会被 `setattr`，随后 `_task_options` 的 `self.s.sleep.get` 抛 AttributeError → 「开始下载」毫无反应（槽异常被吞）。 | 手改配置 / 半截文件 | 按 dataclass 默认值 `isinstance` 校验，不匹配回退默认 |
| D3 | low | `core/models.py:90-93`, `main_window.py:964-967` | `TaskSpec(**d)` / `TaskOptions(**d)` 对多余键抛 TypeError → 新版本写的 tasks.json 被旧版本读、或将来删掉一个选项字段时，**全部任务静默丢弃**（`except: continue`）。`subscriptions.py:60-61` 已按 `fields()` 过滤，三处不一致。 | 版本回退 / 字段删除 | 同 subscriptions：`{k: v for k in fields()}` |
| D4 | low | `app.py:34-43` | `check.svg`（复选框勾）写进 `%APPDATA%\OmniGrab`：UI 资源放用户数据目录；APPDATA 只读/被同步工具锁住时复选框没有勾。 | 受限账户 | 放 `assets/` 并 `url(...)` 指向 `_MEIPASS`，或 base64 `data:` URL |
| D5 | low | `main_window.py:475-479` | `sub_last_auto_run` 通过整份 settings.json 重写，每小时一次；与设置对话框共用同一对象所以不会互相覆盖，但放大了 B4 的损坏窗口。 | 自动订阅 | 单独写 `state.json`，或与 D1 一起原子化 |
| D6 | ok | `core/settings.py:112-115`, `subscriptions.py:92-100` | 新键/新平台自动补默认值；订阅原子写；`TaskState.from_dict` 对旧字段容错（`retries`/`auto_updated`）。做得好。 | | |

---

## 五、精简版 vs 完整版

| # | 严重度 | 位置 | 现象 / 风险 | 一行修法 |
|---|---|---|---|---|
| E1 | ok | `app.py:100-103`, `login_dialog.py:57-67, 73, 140-141`, `main_window.py:452-455`, `dy_sign.py`/`dy_service.py`（worker 进程） | 所有 QtWebEngine 导入都是惰性 + try/except；`LoginBrowser` 工厂按 `webengine_available()` 切换；`ManualLoginDialog` 的步骤文案具体（扩展名、Netscape 格式、Firefox 备选、直达设置页）。做得好。 | |
| E2 | medium | → B3 | `LITE_HINT` 被当作可重试错误，还会触发「自动更新内核」。 | `_NO_RETRY` 加「精简版」 |
| E3 | low | `main_window.py:886-891` | `_open_update_dialog` 的 `ImportError` 分支永远不会走到（update_dialog 不依赖 WebEngine），提示「此版本没有包含内核更新组件」是误导性死代码。 | 删除或改成真正的 lite 判断 |
| E4 | low | `README.md:81-82` | 「在弹出的内置浏览器里正常登录」未区分精简版；精简版用户按 README 操作会找不到浏览器。 | 加一句「精简版：选择 cookies.txt 或读取 Firefox」 |
| E5 | low | `OmniGrab.spec:18-23, 35-37`, `tests/gui_scripts/gui_lite.py` | `excludes` 与 `LITE_DROP` 两份清单需手工同步；精简包里 `webengine_available()` 是否真为 False 只靠 `sys.modules[...] = None` 模拟，没有对打包产物的冒烟检查。 | build.ps1 末尾对 lite 产物跑 `OmniGrab.exe --cli` 级别的 import 探针 |
| E6 | low | → C15 | 界面不标明精简版。 | 标题加「精简版」 |

---

## 六、GUI 层代码健康

| # | 严重度 | 位置 | 问题 | 一行修法 |
|---|---|---|---|---|
| F1 | medium | `main_window.py`（1007 行） | `MainWindow` 同时负责：工具栏、输入框/预览、筛选行、任务表、日志面板、托盘、订阅、已下载内容胶水、内核更新检查、tasks.json 持久化、调度策略钩子、剪贴板、拖放、退出清理——典型 god object；`_update_status` 一处拼 8 段文案。 | 拆 `TrayController`、`TaskPersistence`、`SubscriptionController`、`InputPanel`（各 100–200 行），`MainWindow` 只做装配 |
| F2 | medium | `main_window.py:849, 857, 895, 831`, `login_dialog.py:333`, `main_window.py:796` | 以 `self` 为 parent 的模态对话框 `exec()` 后从不 `deleteLater`：`SettingsDialog`、`LoginManager`、`UpdateDialog`、`LoginBrowser` 每次打开都留在内存；`WebLoginBrowser` 带一个 `QWebEngineView`（Chromium 渲染进程）——**每登录一次泄漏一个浏览器视图**。`_context_menu` 的 `QMenu(self)` 每次右键泄漏一个菜单。 | `dlg.setAttribute(Qt.WA_DeleteOnClose)` 或 `exec()` 后 `deleteLater()`；菜单同理 |
| F3 | low | `main_window.py:580-583` | `getattr(TaskOptions, "__dataclass_fields__")` 检查的是本仓库自己的字段，是死的兼容层。 | 直接传参 |
| F4 | low | `main_window.py:568-584`, `:716-718`, `__main__.py:42-47` | 选项管道三份：GUI `_task_options`、订阅 `update_subscriptions`、CLI `_cli`（缺 `chunks`/`speed_limit_kb`/`sleep`，`stop_on_existing` 默认不同）。 | `TaskOptions.from_settings(settings, **overrides)` 一处构造 |
| F5 | low | `task_model.py:48-59`, `subscriptions_dialog.py:25-36`, `library_dialog.py:31-34` | `_label_platform`/`_label_kind` 复制三份；日期范围控件（复选框 + 两个 QDateEdit + 起/止）在 main_window 与 library_dialog 各写一遍。 | 放到 `core/models.py` / `gui/widgets.py` |
| F6 | low | `main_window.py:853` | 访问私有 `self.sched._wake.set()`。 | `Scheduler.poke()` |
| F7 | low | `settings_dialog.py:215` | `fl.mousePressEvent = lambda …` 猴补 QLineEdit 实例方法：右键也弹文件框、无法手动粘贴路径、键盘用户无法触发。 | 只读 QLineEdit + 「选择…」按钮 |
| F8 | low | `main_window.py:78, 174-178, 301, 332`, `subscriptions_dialog.py:52, 65, 80`, `library_dialog.py:77, 139` | 硬编码像素：`resize(1180,760)`、`setFixedHeight(96)`（150% DPI 下三行占位文字被裁）、列宽、分栏尺寸。 | 按 `fontMetrics().height()*N` 计算；列宽 `ResizeToContents` + 最后一列 Stretch |
| F9 | low | `task_model.py:72`, `settings_dialog.py:19, 32`, `main_window.py:344-347, 215` | 死/冗余：`_fmt_bytes = fmt_bytes` 别名；`TABS` + `tab` 参数 int/str 双形态；`tray_*_act`/`input_shortcut` 仅为测试保存引用。 | 清理 |
| F10 | low | `main_window.py:896-897` | 关闭内核更新对话框后无条件把按钮文字重置为「内核更新」，即使没更新。 | 按 `dlg.changed`/`_update_info` 决定 |
| F11 | ok | `pyflakes omnigrab/gui omnigrab/__main__.py` | 只有 `app.py:101`、`login_dialog.py:63` 两个带 `noqa: F401` 的探测导入，**无真实问题**。 | |

`lambda` 捕获：`login_dialog.py:326`（`pp=p`）、`settings_dialog.py:215`（`le=fl`）都用默认参数正确绑定；`_context_menu` 的 lambda 捕获的是非循环变量 `sel`/`p`——无问题。`QDesktopServices.openUrl` 对本地路径全部用 `QUrl.fromLocalFile`——正确。

---

## 七、做得好的地方

1. **线程桥接**：`_Bridge` 三个信号 + 显式 `QueuedConnection`，调度器/更新器/索引器都只通过回调 emit，GUI 层没有 `processEvents`、没有跨线程 QTimer。
2. **非模态窗口生命周期**：订阅、已下载内容窗口单例复用、`finished → deleteLater`、`raise_/activateWindow` 一致。
3. **`TaskFilterProxy`**：兼容 Qt 6.10 的 `beginFilterChange/endFilterChange`，过滤后保留选中行；筛选计数信号接法注释清楚。
4. **托盘流程**：首次隐藏气泡说明、`--tray` 启动气泡、`quit_app` 与 × 走同一 `closeEvent` 保证清理一致、无托盘时自动退化为真正退出。
5. **精简版登录引导**：`ManualLoginDialog` 文案给出具体扩展名、格式、备选方案和直达设置页；`LoginManager` 按构建类型切换文案与按钮。
6. **持久化基础**：订阅与更新戳原子写；`Settings.load` 对新键/新平台补默认；`TaskState.from_dict` 对旧 tasks.json 容错；RUNNING 恢复为 QUEUED 并标注「上次未完成」。
7. **日志面板**：保持滚动到底判断、`setMaximumBlockCount(4000)`、详细日志开关、历史任务提示「详细日志见日志文件夹」。
8. **内核更新对话框**：QThread + 进度 + 日志去重（同一步只记一次）、失败回滚、「恢复内置版本」二次确认。
9. **测试基建**：offscreen + APPDATA 重定向 + `os._exit` 硬退出模式、`gui_lite.py` 用 `sys.modules[...] = None` 模拟精简版，GUI 行为可回归。
10. **视觉**：状态/平台颜色、进度条 busy 指示、主色 `#2f6fde` 贯穿、深浅色调色板完整。

---

## 八、Top-10（按修复优先级）

| 排名 | 编号 | 严重度 | 一句话 |
|---|---|---|---|
| 1 | C1 | critical | `--tray` 自启 + 上次有未完成任务 → 队列被自动暂停，订阅自动更新任务全部堆在暂停队列里且无任何提示，无人值守静默失效。`main_window.py:969-972` |
| 2 | C4 | high | 没有单实例保护：托盘运行时再双击 exe 会起第二个实例，两个调度器互相覆盖 tasks.json、重复下载订阅。 |
| 3 | B2 + B1 | high | 下载根目录不可用（拔盘）：任务自动重试并触发「自动更新内核」；「打开下载目录」/双击任务抛未捕获 `FileNotFoundError`、无任何反应。`main_window.py:841,845`, `scheduler.py:59,533` |
| 4 | C3 | high | 状态栏永久标签最长 2028 px（实测），把临时消息区挤到 0 宽 → 恢复提示、重复跳过、订阅结果、平台失败通知全部不可见。`main_window.py:916-938` |
| 5 | C2 + C9 | high | 默认窗口宽度下工具栏溢出，「⬆ 内核更新（有新版本）」藏在 `»` 里；状态栏的 `UPDATE_HINT` 又会被任何通知顶掉 → 新版本提示没有可靠通道。`main_window.py:140-166, 882-884` |
| 6 | B4 / D1 | medium | `settings.json` 与 `tasks.json` 非原子写；写坏后静默回到全部默认设置 / 清空任务。`settings.py:118-120`, `main_window.py:951` |
| 7 | C5 | medium | 改下载目录/代理后，排队、恢复、重试、登录后重试的任务仍用 TaskSpec 里固化的旧 `out_dir`/`proxy`。`main_window.py:973-978, 906-910, 830-835` |
| 8 | B3 / E2 | medium | 精简版抖音主页的 `LITE_HINT` 被当成可重试错误：自动重试 + 触发内核自动更新，真正的「需要完整版」提示被覆盖。`douyin_engine.py:184`, `scheduler.py:59` |
| 9 | F2 | medium | 模态对话框与右键菜单从不释放：每次登录泄漏一个 `QWebEngineView`，每次右键泄漏一个 `QMenu`。`main_window.py:796, 831, 849, 857, 895` |
| 10 | B5 + B6 | medium | 已下载内容窗口在 GUI 线程查询并每 3 s 整表重建；内核更新对话框模态且检查期间不许关闭（断网可锁一分钟）。`library_dialog.py:273-327`, `update_dialog.py:133-141, 275-279` |

其余值得顺手做的：C6（子串去重丢链接）、C7（重试失败连需登录的一起重试）、C10（记忆窗口几何）、C12（设置页瘦身）、C13（术语统一）、D2（设置类型校验）、D3（tasks.json 多余键容错）、B7（延迟导入 WebEngine）。

---

## 附：量测记录（offscreen，venv PySide6 6.12）

```
window size 1180x760, minimumSizeHint 670
status label sizeHint width 2028 ; statusbar minimumSizeHint 2054 ; label geometry x=2 (temporary message area = 0 px)
toolbar sizeHint 1245 > 1180 ; extension button visible ; hidden actions: ['⬆ 内核更新']
settings dialog: resize(720,560) -> actual 878x560 ; sizeHint 878x477 ; 常规 tab 852x340
_open_out_dir on Q:\ -> FileNotFoundError [WinError 3]
_append_input('https://www.instagram.com/nasa/') with '…/nasa/p/ABC123/' present -> added 0
--tray + restore(1 queued) -> paused True ; _auto_update_tick -> ran True, queued 2, paused True ; restored out_dir 'E:\old_root'
pyflakes omnigrab/gui omnigrab/__main__.py -> only 2 intentional `noqa: F401` imports
```

探针脚本：`%LOCALAPPDATA%\Temp\og\audit_scripts\audit_probe.py`、`audit_probe2.py`（APPDATA 指向 `%LOCALAPPDATA%\Temp\og\audit_*`）。
