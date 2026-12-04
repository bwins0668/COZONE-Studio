# OmniGrab GUI 审计 第二轮（v0.7.0，git b3efd28）

- 范围：v0.6 / v0.7 新增的 GUI 代码及其接线：`gui/main_window.py`（任务右键菜单、「更多」批量操作、`_save_tasks` 归档、订阅退避、平台探测接线、对话框生命周期、托盘、`--quit`）、`gui/task_model.py`、`gui/library_dialog.py`（分页 `_TableModel` / `_GridModel` / `_ThumbDelegate`）、`gui/thumbs.py`、`gui/maintenance_dialog.py`、`gui/cookie_dialog.py`、`gui/health_dialog.py`、`gui/subscriptions_dialog.py`、`gui/settings_dialog.py`、`gui/app.py`、`gui/notice_bar.py`。只审行为，不审视觉（视觉项见 `docs/screenshots/README.md`，另有人在改）。
- 方法：通读源码并追踪信号 / 槽路径；在 venv（PySide6 6.12.0，Qt 6.12.0，Python 3.12）里以 `QT_QPA_PLATFORM=offscreen`、`APPDATA` 重定向到 `%LOCALAPPDATA%\Temp\og\audit2\<probe>` 启动真实 `MainWindow` / 各对话框做量测：2500 个任务下的 `_save_tasks`、5000 行归档、2000 任务恢复、5000 条合成索引（`tests/test_scale.build_library`）上的快速输入 / 静默刷新 / 分页、QThread 析构场景（每个场景单独子进程，读退出码）、真实退出路径（模拟 `run_gui`：窗口与 QApplication 为局部变量，事件循环内 `quit_app`，函数返回后 `sys.exit`）。未登录、未联网、未碰真实 `%APPDATA%\OmniGrab`。
- 严重度：严重（用户常规操作直接崩溃 / 数据丢失）、高（明确可触发的崩溃或功能失效，有条件）、中（偶发、可绕过，或明显卡顿）、低（打磨项）。「疑似」= 机制已由代码 / 探针确认，但真实环境中的触发频率未量化。
- 行号对应 v0.7.0 快照（`main_window.py` 正在被拆分：每条同时给出方法名，拆分后按方法名定位）。
- 探针脚本：`%LOCALAPPDATA%\Temp\og\audit2\probe_crash.py`（QThread 析构，按场景名运行）、`probe_exit.py`（真实退出路径）、`probe_main.py`（主窗口量测）、`probe_lib.py`（已下载内容分页）、`probe_misc.py`、`probe_affinity.py`。

---

## 总表

| 编号 | 严重度 | 位置（file:line / 方法） | 问题 | 影响 | 建议 |
|---|---|---|---|---|---|
| A1 | **严重** | `library_dialog.py:1053-1063` `LibraryDialog.closeEvent`；`:549` `ThumbLoader(self)`、`thumbs.py:289` `_Worker(self)`；`main_window.py:1138-1141` `_lib_closed` | 清理（`loader.shutdown()`、停扫描线程、等查询线程）只写在 `closeEvent` 里，而 **Esc / `reject()` 不经过 `closeEvent`**（探针：`reject()` 后 `closeEvent calls: 0`，之后再 `close()` 也不再触发）。`_lib_closed` 随即 `deleteLater()`，对话框连同子对象一起析构：缩略图 `_Worker` QThread 一旦被网格视图启动就一直运行到 `stop()`，于是 `~QThread` 命中 `qFatal("QThread: Destroyed while thread '' is still running")` → 进程 **abort（退出码 0xC0000409）**。 | 只要在「已下载内容」里切到过网格并显示过任意一张缩略图，按 Esc 就让整个 OmniGrab 立刻崩溃（任务进度、正在下载的 worker 由 Job Object 一并杀掉；tasks.json 以最近一次 3 s 保存为准）。Esc 时若有查询线程（锁库 / 慢盘）或「重建索引」在跑，同样崩溃。 | 把清理放到 `done()`（覆写 `def done(self, r): self._teardown(); super().done(r)`）或 `hideEvent` 里，`closeEvent` 只调同一个 `_teardown`；线程不要以对话框为 parent（见「修复计划」里的统一线程生命周期方案）。 |
| A2 | 高 | `library_dialog.py:1056` → `thumbs.py:328-332` `ThumbLoader.shutdown(wait_ms=2000)`；`library_dialog.py:1059,1062` `_scan.wait(1500)` / `t.wait(1500)`；`thumbs.py:40` `FFMPEG_TIMEOUT = 25`、`:108-128` `video_frame` | 关闭（×/「关闭」、或程序退出时 Qt `quit()` 关闭所有窗口）走的是 `closeEvent`，但它对线程只是**限时 `wait` 然后照样 `deleteLater`**：一张视频缩略图在 ffmpeg 里可以跑到 25 s，`wait(2000)` 超时返回后对话框析构 → 同一处 qFatal。探针：6 s 的 `get_thumbnail` 桩，`close()` 耗时 2.01 s 后进程 0xC0000409。查询线程被锁库拖住（`sqlite3.connect(timeout=10)`）或扫描卡在慢文件上同理。 | 网格里正在为一个大视频 / 网络盘上的视频取帧时点关闭或退出 → 崩溃。 | 不要 `wait` 后删除：`worker.stop()` + `worker.finished.connect(worker.deleteLater)` + `worker.setParent(None)`，对话框立即可删，线程自然结束；ffmpeg 子进程用 `Popen` 记录句柄以便 `stop()` 时直接 kill。 |
| A3 | 高 | `maintenance_dialog.py:195` `_run` → `_Worker(fn, self)`；`:226-229` `closeEvent`（`w.wait(3000)`）；`main_window.py:365-369` `_maintenance_closed`；`:190-191` 打开即 `refresh_storage()` + `rescan()`；`core/cleanup.py:204` `scan` 对下载根目录 `os.walk`；`maintenance_dialog.py:57-92` `usage_fallback` 同样 `os.walk` | 与 A1/A2 同一模式：打开「维护」就有两个 worker 在走整个下载目录（清理扫描总是；无索引时存储占用也是），几万个文件在机械盘上要跑好几秒。此时 Esc（无 `closeEvent`）→ 立刻 abort；点关闭 → `wait(3000)` 超时后 abort；**程序退出**时 Qt 的 `quit()` 先关所有窗口 → 维护窗 `closeEvent` 等 3 s → `deleteLater` → **在 `app.exec()` 返回之前就崩**（探针 `probe_exit.py maint`：先打印 `QThread: Destroyed`，再无 `app.exec() returned`，退出码 0xC0000409）。 | 刚打开维护窗就按 Esc、或在统计未完成时退出程序 → 崩溃（退出场景下 `_shutdown` 已保存 tasks.json，但 Windows 会记一次程序崩溃 / 弹 WER）。 | 同 A1/A2；`_Worker` 不以对话框为 parent，`done` 之后 `deleteLater`；对话框析构只置「忽略结果」标志。 |
| A4 | 中（疑似） | `main_window.py:795-806` `_shutdown`（`t.cancel(); t.wait(3000)`）；`:917` `HealthWorker(..., self)` | 探测线程以主窗口为 parent。`cancel()` 后若 3 s 内没结束（`busy_wait` 轮询 `time.sleep(1)`、`taskkill` 两个 worker 进程被杀软拖慢、`cleanup_probe_dir` 删目录），`_shutdown` 继续、`app.exec()` 返回、`run_gui` 返回 → 主窗口析构 → qFatal。探针 `probe_exit.py health`（8 s 桩）：`app.exec() returned 0 after 3.59s` → `run_gui returned` → `QThread: Destroyed` → 0xC0000409。机制确定，真实频率未测。 | 退出时偶发崩溃（数据已保存）。 | `wait` 失败时 `t.setParent(None)` 并 `t.finished.connect(t.deleteLater)`，让它随进程结束；或 `_make_health_probe` 的 `busy_wait` 在退出时置 0。 |
| B1 | 中 | `main_window.py:1256-1258` `_on_task_changed`（每个变化事件都 `self._selected()`）；`:1260-1263` `_selected`；`:347,1407-1409` 「更多 → 全选」 | `_selected()` 把**全部选中行**经 proxy 映射回源模型；下载时每个运行任务每 0.3 s 发一个变化事件。量测：2500 行全选时一次 `_on_task_changed` 50.6 ms（未选中 0.0 ms）。6 个任务同时下载 ≈ 18 事件/s ≈ 0.9 s/s 的 GUI 时间。 | 用「全选」（v0.7 新功能）之后只要在下载，界面几乎卡死，直到用户点掉选区。 | 只取第一个选中行：`idx = sm.selectedRows()[:1]`，或缓存「当前显示日志的任务 id」，事件里比较 id 即可。 |
| B2 | 中 | `main_window.py:582` `search.textChanged → proxy.set_text`（无防抖）；`task_model.py:272-287` `filterAcceptsRow`（每行 6 列 `src.data()`，列 2 走 `_target` → `classify(url)` 正则）；`:68-72` | 搜索框每个按键都对全部任务跑一遍正则分类。量测：2500 任务 121 ms / 键（已下载内容窗口有 200 ms 防抖，主窗口没有）。 | 任务多时在主窗口搜索一个词，输入过程一卡一卡。 | `TaskState` 上缓存 `target`（`classify` 一次），搜索框加 200 ms `QTimer` 防抖（与 `library_dialog.SEARCH_DELAY_MS` 一致）。 |
| B3 | 低 | `main_window.py:1247-1251` `_on_task_changed`（`need_login_hint` → `cookie_status` → 解析 cookies.txt）；`cookie_dialog.py:74,82` `refresh` → `all_cookie_status` 同步解析 7 个文件 | 需要登录的任务每来一个变化事件就在 GUI 线程解析一次 cookies.txt（启动恢复 N 个 NEED_LOGIN 任务 = N 次解析）；Cookie 状态对话框打开 / 刷新同步读所有文件。文件通常只有几十 KB，仅在 cookies.txt 放在网络盘时会卡。 | 轻微。 | 只在状态**变为** NEED_LOGIN 时取一次提示并写进 `st.message`；对话框读文件可以放到 `QThread`（已有 `_Worker` 模式）。 |
| B4 | 低 | `main_window.py:1253` `_tasks_dirty = True`（任何事件）；`:1636-1649` `_save_tasks`（3 s 定时） | 进度事件（每 0.3 s）也置脏 → 下载期间每 3 s 整份 tasks.json 重写一次；2000 条时 1.5 MB（量测），耗时本身只有 16–36 ms。 | 不卡，但长时间下载 = 每天 ~40 GB 的无意义写入（SSD、实时杀软扫描、备份软件）。 | 只在状态 / 顺序 / 计数变化时置脏，字节进度不置脏；或进度类变化最多每 30 s 保存一次。 |
| C1 | 中 | `task_model.py:185-190` `remove_ids`、`:192-202` `set_order`（都用 `beginResetModel`）；`main_window.py:1644-1646` `_save_tasks` 归档 → `_forget`；`:1585-1593` `_clear_finished`；`:1379-1389` `_reselect` | 归档 / 清除 / 置顶都整模型重置。量测：`archive_keep=100`、150 条已完成 + 10 条排队，选中一条**不会被归档**的排队任务，3 s 后 `_save_tasks` 归档 50 条 → 选中 1 → 0，但日志面板仍显示那条任务的日志（`selectionChanged` 不随重置发出，`_show_log` 没被调）；置顶后 `currentIndex().row() == -1`（滚动位置和选区由 `_reselect` 救回，键盘焦点丢了）。用户把设置里的「最多保留 N 条」调小，下一次保存就无声地从表里抽掉几十行。 | 用户正看着的任务突然取消选中、日志面板停在过时内容；键盘导航从头开始；归档没有任何提示。 | `remove_ids` 改成按连续区间 `beginRemoveRows`（或至少保存 / 恢复选区和 currentIndex，像 `_reselect` 那样）；归档发生时 `notify("已把 N 条历史任务移入归档")`；`set_order` 用 `layoutAboutToBeChanged/layoutChanged` + `changePersistentIndexList` 保留 current。 |
| C2 | 中 | `main_window.py:785-793` `quit_app`、`:1706-1710` `closeEvent`（`QMessageBox.question`）；`app.py:342-347` `request_quit`、`:96-101` `_read`；`README.md:52` | `OmniGrab.exe --quit` 被宣传为「让脚本能优雅退出正在运行的实例」。有任务在下载时 `quit_app → close()` 弹出模态「还有任务在下载，确定退出吗？」，而 `request_quit` 早已返回 0；再发一次 `--quit` 会在第一层模态上再弹一层（量测：两次 `quit_app` → 2 个提问框，`sched._stop` 仍为 False）。 | 升级脚本 / 计划任务里的 `--quit` 在有下载时永远等不到实例退出，退出码 0 还会误导脚本继续覆盖文件。 | `--quit`（`_quitting` 为程序触发时）跳过确认直接 `_shutdown`（任务本来就会重排队），或 `--quit` 带 `--force`；`quit_app` 里若已有提问框打开则直接返回。 |
| C3 | 中 | `settings_dialog.py:316` `_save`（`s.proxy = self.proxy.text().strip()`）对比 `:300-303` `invalid_proxy_rows`；`core/settings.py:25-45` `normalize_proxy_url`、`:222-228` `load` 只做类型强制、`:283-288` `effective_proxy` | v0.7 给按平台自定义代理加了校验，**全局代理没有**：`127.0.0.1:7890`（无 scheme）、`http://127.0.0.1:7890 extra`、`socks5://host:abc`、全角 `ｈttp://` 都被原样保存并由 `effective_proxy()` 原样交给 gallery-dl / yt-dlp（量测四例全部 `result 1`）。 | 「跟随全局」的所有平台任务全部失败，错误文本来自引擎，用户看不出是代理地址写错。 | `_save` 对全局代理同样 `normalize_proxy_url`，无效则留在网络页提示；`Settings.load` 对 `proxy` 做同样校验并记入 `load_errors`。 |
| C4 | 低 | `main_window.py:40` `MAX_SAVED_TASKS = 2000`、`:1440-1441` `_archive_split`（`limit = min(keep_n, room)`）；`settings_dialog.py:94` `archive_keep.setRange(100, 100_000)`；`core/scheduler.py:450-452` `cancel`（排队中取消不设 `ended`）| 设置允许 100 000，实际被硬上限 2000 无声截断（量测：keep=100000、3000 条已结束 → 归档 1000）。排队中被取消的任务 `ended == started == 0`，`when()` 为 0 → 按天数永不归档（量测：400 天后 archived = 0），只能靠条数上限挤出去。 | 设置项与行为不一致；取消的任务长期留在列表。 | 把 spin 的上限改为 `MAX_SAVED_TASKS`（或让 `MAX_SAVED_TASKS` 跟随设置）；`cancel` 时设 `ended`，或 `when()` 回退到 `archived_at`/当前时间。 |
| C5 | 低 | `notice_bar.py:78-98` `push`、`:130-133` `_expire` | 通知条只显示「最新一条」：一条持久警告（平台探测失败、订阅连续失败、设置文件有误、内核有新版本）之后来一条 4 s 的临时通知（剪贴板添加链接、已暂停 N 个），到期后 `_expire` 把整条隐藏 —— 持久通知不恢复（量测：`current == ''`，bar 隐藏，仅历史里有）。 | 重要警告被最平常的操作顶掉。 | `_expire` 时若历史里还有未被关闭的持久通知则回显它（维护一个「当前持久通知」栏位），或临时通知叠在持久通知之上显示。 |
| C6 | 低 | `maintenance_dialog.py:436-438` `apply_selected`（`if ... or self.busy(): return`）；`:209-210` `busy()` 包含存储统计 worker | 存储统计（无索引时 `os.walk` 整个下载目录，可达数分钟）在跑时点「清理所选」毫无反应（量测：无新 worker、状态文本不变）。 | 用户以为按钮坏了。 | 只检查清理自身的 worker，或点击时 `clean_status.setText("正在统计存储占用，请稍候…")`。 |
| C7 | 低 | `main_window.py:1314-1319` `_context_menu`（置顶 / 移到队尾 / 重试）；`:1391-1405` `_move_front/_move_back`；`core/scheduler.py:518-523,460-463` | 混合选区里置顶 / 移到队尾只作用于排队中的任务，其余被静默忽略；「重试」对排队中 / 下载中任务是空操作，菜单却总显示。 | 轻微困惑。 | 菜单文字带数量「置顶（3 个排队中）」；非 FAILED/NEED_LOGIN/CANCELED/PAUSED 时禁用「重试」。 |
| C8 | 低 | `thumbs.py:64-70` `source_key`（`mtime_ns|size`）；`:307-316` `cancel_all/_on_ready`；`library_dialog.py:259-267` `set_rows` → `cancel_all`、`:931-936` `_poll_changes` | ① 同尺寸、同 mtime 的替换文件不会刷新缩略图（量测：1 ms 内两次写入 key 相同；现实场景是备份还原 / 同步工具保留 mtime）。② 下载进行中索引每 3 s 变化一次 → `set_rows` → `cancel_all` 丢弃正在生成的那一张，随后同一格再请求一次：量测一个格子 `get_thumbnail` 被调 2 次、交付 1 次（视频格 = 多跑一次 ffmpeg）。 | ① 极少见，显示旧图；② 下载期间网格的视频缩略图反复重算。 | ① key 里加入文件头 CRC（前 64 KB）或接受现状并写在文档里；② `cancel_all` 只清队列不作废正在处理的那一项（按 key 比对而不是按代数作废）。 |
| C9 | 低 | `library_dialog.py:1053-1056` `closeEvent`（`_poll.stop()`、`_save_ui_state()`） | Esc 关闭时（A1 的非崩溃部分）窗口几何不保存、轮询定时器不停（对象被删后无害）。 | 用 Esc 关窗的人每次打开都是默认大小。 | 随 A1 一并移到 `done()`。 |
| D1 | 低 | `main_window.py:334-351` `_fill_more_menu`、`:1305-1316` `_context_menu`（约 15 处 `action.setToolTip`）；`notice_bar.py:144` | `QMenu.toolTipsVisible` 默认 False（量测：`more_menu`、`tray_menu`、通知历史菜单全为 False）→ 这些解释「暂停保留续传点」「归档不丢弃」的 tooltip **从未显示过**。 | 写了说明用户看不到。 | 每个 `QMenu` 建好后 `setToolTipsVisible(True)`（一行）。 |
| D2 | 低 | `main_window.py:316-328` 「更多」按钮（`focusPolicy == NoFocus`，无快捷键）；`:305-312` 工具栏动作；`:615-631` 任务表无 `QAction` | 批量操作、归档、Cookie 状态、维护只能用鼠标（量测：更多按钮 NoFocus；无快捷键的工具栏动作 9 个；表格 0 个快捷键）；右键菜单项无快捷键提示；通知历史菜单项 `setEnabled(False)`（`notice_bar.py:145`）→ 灰字、不可复制、读屏软件跳过。 | 键盘 / 辅助功能用户无法使用 v0.7 的新功能。 | 「更多」加 `Alt+M`/`F10`；表格加 `Delete`（删除任务）、`Space`（暂停/继续）、`Ctrl+Up/Down`（置顶/队尾）；历史菜单项改为可点击（点击 = 复制文本）。 |

统计：严重 1、高 2、中 6、低 11，共 20 条。

---

## 严重 / 高 项的证据

### A1 · Esc 关闭「已下载内容」= 崩溃（library_dialog.py）

路径：`QDialog.keyPressEvent(Esc)` → `reject()` → `done(Rejected)` → `hide()` + `finished` → `MainWindow._lib_closed`（`main_window.py:1138-1141`）→ `deleteLater()` → 下一轮事件循环析构 `LibraryDialog` → 子对象 `ThumbLoader`（`library_dialog.py:549`）→ 子对象 `_Worker(QThread)`（`thumbs.py:289`）→ `QThread::~QThread` 发现 `running && !finished` → `qFatal`。`_Worker.run`（`thumbs.py:256-276`）是 `while True: cv.wait(0.5)` 的常驻循环，只有 `stop()` 能结束它，而 `stop()` 只在 `closeEvent`（`:1056`）里调用。

探针（`probe_crash.py`，每个场景独立进程，`QT_FORCE_STDERR_LOGGING=1`）：

```
lib_esc_idle_worker    worker running: True requested: 3 / after reject: worker running: True
                       QThread: Destroyed while thread '' is still running     exit 0xC0000409
lib_esc_query_running  queries running: 1 -> reject()                           exit 0xC0000409
lib_esc_scan_running   scan running: True -> reject()                           exit 0xC0000409
lib_close_idle_worker  (对照：close()) after close: worker running: False  SURVIVED  exit 0
probe_lib.py           after reject(): closeEvent calls: 0 | poll timer active: True | worker running: True
                       after close():  closeEvent calls: 0 | worker running: True   -> 0xC0000409
```

为什么现有 668 个测试没发现：`tests/test_library_dialog.py` 全部用 `dlg.close()`，没有一处走 `reject()`；而且 `tests/qt_helpers.py:6-9,46` 以 `os._exit` 结束会话，**任何析构期的 qFatal 都被跳过**。

### A2 · 关闭 / 退出时缩略图仍在生成 = 崩溃（thumbs.py + library_dialog.py）

`ThumbLoader.shutdown(wait_ms=2000)`（`thumbs.py:328-332`）：`cancel_all(); _worker.stop(); _worker.wait(2000)`——返回值被忽略。`video_frame`（`:108-128`）用 `subprocess.run(timeout=25)` 同步跑 ffmpeg，一个大视频 / 网络盘视频的首帧提取轻松超过 2 s。随后 `_lib_closed → deleteLater` → 同 A1 的析构。真实退出时 Qt 6 的 `QCoreApplication::quit()` 先 `tryCloseAllWindows()`，走的也是这条 `closeEvent` 路。

探针 `lib_close_busy_worker`（`get_thumbnail` 桩 6 s）：`close() took 2.01s; worker running: True` → `QThread: Destroyed …` → 0xC0000409。同文件 `:1059` `_scan.wait(1500)`、`:1062` `t.wait(1500)`（查询线程；`Library` 连接 `timeout=10` 秒锁等待）是同一模式。

### A3 · 维护窗 Esc / 统计未完成时退出 = 崩溃（maintenance_dialog.py）

`_run`（`:194-207`）把 `_Worker(fn, self)` 挂在对话框下；`closeEvent`（`:226-229`）只是 `wait(3000)`；没有 `done()` / `reject()` 处理。对话框一打开就起两个 worker：`rescan()` → `core.cleanup.scan` 对下载根目录 `os.walk`（`cleanup.py:204`，找过期 `.part`）；`refresh_storage()` 在没有索引时 → `usage_fallback` 再 `os.walk` 一遍（`maintenance_dialog.py:74`）。

探针：

```
maint_esc_busy_worker    workers: 1 busy: True -> reject()           QThread: Destroyed …  0xC0000409
maint_close_busy_worker  close() took 3.00s; busy: True              QThread: Destroyed …  0xC0000409
probe_exit.py maint      maintenance worker busy: True -> quit_app()  QThread: Destroyed …  0xC0000409
                         （没有 "app.exec() returned"：崩在事件循环内部，_shutdown 已跑完、tasks.json 已保存）
```

对照 `probe_exit.py baseline / grid_closed / grid` 全部退出码 0（网格 worker 空闲时 `closeEvent` 能在 0.5 s 内停掉它，所以单纯开着已下载内容退出不崩——A2 的条件是「正在生成」）。

### A4 · 退出时探测线程未在 3 s 内结束（main_window.py `_shutdown`）

```
probe_exit.py health   health probe running: True -> quit_app()
                       app.exec() returned 0 after 3.59s / run_gui returned; interpreter exiting
                       QThread: Destroyed while thread '' is still running      exit 0xC0000409
```

桩探测 8 s；真实 `HealthProbe.cancel()` 后还要等 `_one` 的 `time.sleep(1)` 轮询、`taskkill /T /F` 两个 worker、`ThreadPoolExecutor` 收尾、`cleanup_probe_dir` 的 `rmtree`，通常 < 3 s，因此标「疑似」。

---

## 确认无问题（本轮专门验证过）

1. **跨线程信号**：`_Bridge` 三条信号、`HealthWorker.results_ready/progress`、`_health_finished` 都显式 `QueuedConnection`；`thumbs._Worker.ready → ThumbLoader._on_ready`、`_QueryThread.done → _apply_results`、维护 `_Worker.done → finished` 闭包虽是 AutoConnection，但 PySide6 对 lambda / 闭包 / 绑定方法都以连接线程为接收上下文——探针 `probe_affinity.py`：从 QThread 发出的信号，闭包 / lambda / `finished` lambda 全部在 `MainThread` 执行。`HealthProbe.progress` 从 `ThreadPoolExecutor` 线程 emit 也因显式 Queued 而安全。没有任何 widget / model 在非 GUI 线程被触碰。
2. **调度器回调**：`on_change` 只 emit；`on_file` 只 `indexer.push`；`refresh_spec` / `_health_can_start` / `proxy_for` 在调度器 / 探测线程读 `Settings`（dict 读、`os.stat`），设置对话框在 GUI 线程整项赋值，CPython 下原子，未见问题。
3. **`_save_tasks` 规模**：2500 任务（250 排队 + 2250 完成）`_save_tasks(force)` 16–36 ms（`snapshot` 14 ms、`_archive_split` 1 ms、`json.dumps` 5 ms），写出 1.5 MB；超出 `MAX_SAVED_TASKS` 的 500 条正确进入归档且表里移除。
4. **归档对话框规模**：5000 行（5.0 MB jsonl）打开 115 ms，每键 `_apply_filter` 14–17 ms，「刷新」133 ms；`tail_lines` 从尾部按块读，不会读整个文件。
5. **恢复 2000 任务**：`MainWindow()` 63 ms，2000 个排队的 `on_change` 事件 42 ms 消化完；可见启动自动暂停队列，`--tray` 不暂停（v0.5 C1 已修）；PAUSED 恢复为 PAUSED。
6. **已下载内容分页**：5000 条索引上 30 ms 间隔连打 6 个字 → 只发 1 次查询（200 ms 防抖）；慢打 2 键 → 2 发 2 应；旧结果按 `seq` 丢弃；加载到 1200 行后静默刷新（`revision` 变化 → `refresh(keep=True)`）仍是 1200 行，表格和网格的滚动位置、按 id 的选区都保留；`reload_filters` 在 5k 行只 1.1 ms；`fetchMore` 只在可见视图、非 busy 时触发。
7. **缩略图**：`QImageReader.allocationLimit()` = 256 MB（超大图解码直接失败 → 「✕」占位，不会撑爆内存）；带 alpha 的 PNG 压平到白底再存 JPEG；`setAutoTransform(True)` 处理 EXIF 方向；ffmpeg 超时由 `subprocess.run` 杀掉子进程且 `TimeoutExpired` 直接 `return False`（不会再试 `-ss 0`）；`CREATE_NO_WINDOW`；大小写不同的路径只是两份缓存，不是冲突。
8. **任务簿记**：`_forget` 同时清 `_sub_skip / _sub_done / _auto_batch`；`_save_tasks` 先 `append_archive` 成功再 `_forget` 再写 tasks.json，中途失败不丢数据；`_on_task_changed` 丢弃已被遗忘任务的排队事件；右键菜单的 lambda 捕获的是 `TaskState` 对象，菜单打开期间任务被归档也只是空操作。
9. **对话框生命周期**：平台状态 / 订阅 / 归档 / 维护 / 已下载内容单例 + `finished → deleteLater` + 以主窗口为 parent；Cookie 状态 `exec()` 后 `deleteLater`；右键菜单 `exec()` 后 `deleteLater`（v0.5 F2 已修）。`_health_finished` 只在「仍是当前线程」时清引用，避免新一轮探测被误清。
10. **置顶 / 移到队尾**：`_reselect` 救回选区，滚动位置不变（量测 399 → 399）。
11. **退出路径**：`show_initial` / `closeEvent` 的 `setQuitOnLastWindowClosed(False)` + `app.quit()`；Qt 6 的 `quit()` 会先关闭所有窗口，所以仍开着的已下载内容 / 维护窗会走 `closeEvent`（这也是 A2/A3 的退出变体成立的原因）。

---

## 测试缺口（对应上表）

| 缺口 | 建议测试 |
|---|---|
| A1–A3 任何一条 | `tests/gui_scripts/` 里新增**子进程**脚本：开网格 → `dlg.reject()` → 跑 300 ms 事件循环 → 退出码必须为 0；同样覆盖 `MaintenanceDialog.reject()`（打桩慢 `query_usage`）和 `close()` + 慢 `get_thumbnail`。进程内 `qt_helpers` 的 `os._exit` 会掩盖这类崩溃，必须在子进程里验证。 |
| A4 | `probe_exit.py health` 的子进程版：慢探测桩 + `quit_app` → 退出码 0。 |
| B1 / B2 | `test_scale` 风格：2000 任务全选时一次 `_on_task_changed` < 5 ms；搜索一键 < 20 ms。 |
| C1 | `archive_keep=100`、150 已完成 + 选中排队行 → `_save_tasks` 后选区与 `currentIndex` 保留、通知条有「移入归档」文本。 |
| C2 | `quit_app()` 在 `_quitting` 时不弹 `QMessageBox`（打桩 `question` 断言未调用）；连续两次 `quit_app` 只触发一次 `_shutdown`。 |
| C3 | `SettingsDialog._save` 对 `127.0.0.1:7890` / 带空格 / 全角 scheme 拒绝保存并停留在网络页；`Settings.load` 把无效 `proxy` 记入 `load_errors`。 |
| C4 | `archive_keep` spin 上限 == `MAX_SAVED_TASKS`；`cancel` 排队任务后 `ended > 0` 且 400 天后被归档。 |
| C5 | 持久通知 + 100 ms 临时通知 → 到期后 `current` 回到持久通知。 |
| C8② | `cancel_all` 后同一 key 不再重复生成（`get_thumbnail` 调用计数 == 1）。 |
| D1 | 所有 `QMenu` 的 `toolTipsVisible()` 为 True。 |
| 现有测试的盲点 | `test_library_dialog` / `test_maintenance` / `test_health` 的收尾都只用 `close()`；补一个 `reject()` 变体，并在 `qt_helpers` 文档里写明 `os._exit` 掩盖析构崩溃。 |

---

## 修复计划

两包按文件所有权划分，互不依赖，可并行；`main_window.py` 拆分后按方法名找。

### 包 G1：`main_window.py` + `task_model.py` + `app.py` + `notice_bar.py`

| 编号 | 改动 | 方法 / 位置 |
|---|---|---|
| A4 | `_shutdown`：`t.wait(3000)` 失败 → `t.results_ready/progress` 已断开的前提下 `t.setParent(None); t.finished.connect(t.deleteLater)`；`_start_health_probe` 里 `HealthWorker(..., parent=None)` 并自行持有引用（`finished` 里释放）。 | `_shutdown`, `_start_health_probe`, `_health_finished` |
| B1 | `_on_task_changed` 不调 `_selected()`：维护 `self._log_task_id`（在 `_show_log` 里更新），事件里 `if st.id == self._log_task_id: self._show_log()`。 | `_on_task_changed`, `_show_log` |
| B2 | `TaskModel`：`_target` 结果缓存到 `st` 上（`st._target`），`filterAcceptsRow` 直接用缓存字段而不是 `src.data()`；主窗口搜索框加 200 ms 单发 `QTimer`。 | `task_model._target`, `TaskFilterProxy.filterAcceptsRow`, `_build_body`（search） |
| B3（一半） | `_on_task_changed`：仅当 `st.status == NEED_LOGIN and not getattr(st, "_hinted", False)` 时取 `need_login_hint`。 | `_on_task_changed` |
| B4 | 调度器 `bytes` 事件引起的 `on_change` 不置 `_tasks_dirty`：在 `_on_task_changed` 里只在 `status/order/ok/skip/fail/message` 变化时置脏（可在 `TaskModel.upsert` 比较上一次快照），或 `_save_timer` 分「结构变化 3 s / 进度 30 s」两档。 | `_on_task_changed`, `_save_tasks` |
| C1 | `TaskModel.remove_ids` 改为分段 `beginRemoveRows`；`set_order` 改为 `layoutAboutToBeChanged` + `changePersistentIndexList` + `layoutChanged`；`_save_tasks` 归档后 `notify(f"已把 {n} 条历史任务移入归档（更多 → 查看归档…）", timeout_ms=8000)`；`_reselect` 顺带 `setCurrentIndex`。 | `TaskModel.remove_ids/set_order`, `_save_tasks`, `_reselect` |
| C2 | `quit_app(force: bool = False)`；`SingleInstance.quit_requested → lambda: w.quit_app(force=True)`；`closeEvent` 在 `self._quitting and self._quit_force` 时跳过确认；`quit_app` 开头 `if self._quit_box_open: return`。README 写明 `--quit` 不再询问。 | `quit_app`, `closeEvent`, `app.run_gui` |
| C4（一半） | `scheduler.cancel` 不在本包；GUI 侧 `_archive_split.when()` 回退 `d.get("ended") or d.get("started") or d.get("archived_at")`，取消任务在 `_remove/_context_menu` 取消时由 GUI 写 `st.ended = time.time()`。 | `_archive_split`, `_context_menu` |
| C5 | `NoticeBar` 维护 `self._sticky: tuple | None`（最近一条 `timeout_ms == 0` 的通知）；`_expire` 后若有 `_sticky` 则重新显示它；`clear()` 清掉 `_sticky`。 | `notice_bar.push/_expire/clear` |
| C7 | 菜单文字带数量并在无适用任务时禁用：`置顶（{n} 个排队中）`、`重试` 仅 `FAILED/NEED_LOGIN/CANCELED/PAUSED` 可用。 | `_context_menu` |
| D1 | `self.more_menu.setToolTipsVisible(True)`、`_context_menu` 的 `m.setToolTipsVisible(True)`、托盘菜单、`NoticeBar.history_menu`。 | `_build_toolbar`, `_context_menu`, `_build_tray`, `NoticeBar.__init__` |
| D2 | `more_act.setShortcut("Alt+M")`；表格 `QAction`：`Delete → _remove(sel)`、`Space → 暂停/继续切换`、`Ctrl+Up/Down → 置顶/队尾`，并把快捷键写进右键菜单文字；通知历史项可点击（复制该条）。 | `_build_toolbar`, `_build_body`, `NoticeBar._refresh_history` |

### 包 G2：`library_dialog.py` + `thumbs.py` + `maintenance_dialog.py` + `cookie_dialog.py` + `health_dialog.py` + `subscriptions_dialog.py` + `settings_dialog.py`

统一的线程生命周期方案（A1/A2/A3 共用，建议先做）：

1. 对话框里所有 `QThread`（`_QueryThread`、`_ScanThread`、`thumbs._Worker`、`maintenance._Worker`）**不以对话框为 parent**（`parent=None`），由对话框的 Python 列表持有引用，`thread.finished.connect(thread.deleteLater)`；对话框析构时线程照常跑完自己释放。
2. 对话框覆写 `done(self, r)`：先 `self._teardown()`（停轮询、保存 ui 状态、`loader.stop()`（不等）、`scan.cancel()`、把 `_queries` 的结果标记为忽略），再 `super().done(r)`；`closeEvent` 只调 `_teardown()` 然后 `super().closeEvent(e)`。这样 Esc、×、「关闭」、程序退出四条路一致。
3. 删除所有带超时的 `wait()` 后再删除对象的写法；需要等结果的地方改为「忽略晚到的结果」（`seq` 已经有了）。
4. `thumbs._Worker`：`stop()` 时若有 ffmpeg `Popen` 记录句柄则 `kill()`；`ThumbLoader.shutdown` 不 `wait`。

| 编号 | 改动 | 方法 / 位置 |
|---|---|---|
| A1 / C9 | 上述方案应用于 `LibraryDialog`：`done()` 调 `_teardown`（含 `_poll.stop()`、`_save_ui_state()`）。 | `LibraryDialog.closeEvent → done/_teardown` |
| A2 | `ThumbLoader.shutdown` 不阻塞；`_Worker` 记录 ffmpeg 进程并在 `stop()` 里 kill；`_scan` / `_queries` 不 `wait`。 | `thumbs.ThumbLoader.shutdown`, `_Worker.stop/run`, `thumbs.video_frame`（改 `Popen`） |
| A3 | `MaintenanceDialog._run` 的 `_Worker(fn)` 无 parent；`done()` 覆写；`closeEvent` 不 `wait`；`_on_*` 回调先检查 `self._closed`。 | `_run`, `closeEvent → done/_teardown`, `_on_usage/_on_plan/_on_applied/_on_bundle` |
| B3（一半） | `CookieStatusDialog.refresh` 用 `_Worker` 读文件（可复用维护窗的 `_Worker`），表格在结果到达后填。 | `cookie_dialog.refresh` |
| C3 | `_save`：`normalize_proxy_url(self.proxy.text())` 为 None 且非空 → 警告并 `setCurrentIndex(TABS["network"])`，不关闭；`core/settings.load` 对 `proxy` 同样校验（该文件属核心包，GUI 侧先挡住）。 | `SettingsDialog._save`, `invalid_proxy_rows` |
| C4（一半） | `archive_keep.setRange(100, MAX_SAVED_TASKS)`（常量从 `main_window` 或新模块导入），tooltip 写明硬上限。 | `SettingsDialog._general_tab` |
| C6 | `apply_selected` 只看清理 worker：维护 `self._clean_worker`；或 busy 时 `clean_status.setText("正在统计存储占用，请稍候…")`。 | `MaintenanceDialog.apply_selected/_run` |
| C8 | ② `ThumbLoader.cancel_all` 不递增代数而是记录「作废 key 集合」，正在处理的 key 若再次被请求则保留结果；① 文档说明或 key 加入文件头 CRC。 | `thumbs.ThumbLoader.cancel_all/_on_ready`, `source_key` |
| 测试 | 子进程崩溃回归（见「测试缺口」第一行）放在 `tests/gui_scripts/`，由 `test_gui_features.py` 驱动。 | `tests/` |

---

## 附：量测记录（offscreen，venv PySide6 6.12.0 / Qt 6.12.0）

```
# QThread 析构（每行一个子进程；QT_FORCE_STDERR_LOGGING=1）
lib_esc_idle_worker        reject() 后 worker running: True             -> QThread: Destroyed while thread '' is still running ; exit 0xC0000409
lib_esc_query_running      queries running: 1, reject()                 -> 0xC0000409
lib_esc_scan_running       scan running: True, reject()                 -> 0xC0000409
lib_close_idle_worker      close(): worker running: False               -> SURVIVED, exit 0
lib_close_busy_worker      get_thumbnail 6 s 桩, close() 2.01 s         -> 0xC0000409
maint_esc_busy_worker      workers 1 busy True, reject()                -> 0xC0000409
maint_close_busy_worker    close() 3.00 s, busy True                    -> 0xC0000409
probe_exit baseline/grid_closed/grid                                    -> exit 0（grid：空闲 worker 被 closeEvent 停掉）
probe_exit maint           quit_app() -> 崩在 app.exec() 内              -> 0xC0000409
probe_exit health          exec 3.59 s 返回, run_gui 返回, 解释器退出时  -> 0xC0000409
probe_lib esc              reject(): closeEvent calls 0, poll active True, worker running True ; 随后 close() 仍 0 次

# 线程亲和
probe_affinity             QThread 内 emit -> 闭包 / lambda / finished-lambda 全部在 MainThread 执行

# 主窗口
save_tasks 2500 任务       36 / 16 / 16 ms（snapshot 14, archive_split 1, json.dumps 5）；tasks.json 1 509 283 B；超限 500 条进归档
archive_keep=100 归档      160 -> 110 行；选中 1 -> 0；日志面板文本不变（过时）；vscroll 146 -> 146
置顶（400 排队，选最后一行） vscroll 399 -> 399，选中 1，currentIndex.row = -1
ArchiveDialog 5000 行      打开 115 ms；每键 17/15/14/14 ms；刷新 133 ms（文件 5 035 600 B）
restore 2000               MainWindow() 63 ms；事件消化 42 ms；paused True
--quit + RUNNING 任务       QMessageBox.question 1 次；第二次 quit_app -> 2 次；sched._stop False
QMenu.toolTipsVisible      默认 False；more_menu / tray_menu / 通知历史 均 False
无快捷键工具栏动作         打开目录, 登录, ⏸ 暂停队列, 重试失败, 清除完成, 日志, 状态, 内核, 更多 ；表格快捷键 [] ；更多按钮 focusPolicy 0
NoticeBar                  持久 warn + 100 ms 临时 -> 到期后 current '' ，bar 隐藏，history 2
全局代理                   '127.0.0.1:7890' / 'http://127.0.0.1:7890 extra' / 'socks5://host:abc' / 'ｈttp://全角' 全部保存并 effective_proxy 原样返回；按平台 custom '127.0.0.1:7890' 被拒
archive_keep=100000        3000 已结束 -> 2000 保留 / 1000 归档；设置上限 100000；CANCELED(ended=0) 400 天后 archived 0
_update_status             2.0 ms/次（2500 任务，50 RUNNING）
搜索框一键                 121 ms（2500 任务）-> 111 行；清空 2 ms
_on_task_changed           未选中 0.0 ms；全选 2500 行 50.6 ms

# 已下载内容（5000 条合成索引）
快速输入 6 字（30 ms 间隔） 1 次查询 / 1 次应用；慢输入 2 键 2/2
静默刷新（1200 行已加载）  表格 vscroll 979 -> 979，行 1200 -> 1200，按 id 选区保留；网格 vscroll 1429 -> 1429
set_filter                 2 次查询；reload_filters 1.1 ms；has_author 0.0 ms

# 缩略图
QImageReader.allocationLimit 256 MB；alpha 压平 True；大小写路径 -> 2 个缓存文件（无冲突）
同尺寸 1 ms 内重写         source_key 相同（og|1793542713744620700|100 两次）
cancel_all 中途            get_thumbnail 调用 2 次，交付 1 次，pending 0
维护：统计 worker 忙时 apply_selected  无新 worker、状态文本不变
```
