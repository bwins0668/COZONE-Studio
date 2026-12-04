# OmniGrab 界面截图与机械检查（v0.7 深色 / 浅色）

由 `tests/gui_scripts/screenshots.py` 生成于 2026-11-07 03:46；QPA 平台 `windows`（窗口以 `WA_DontShowOnScreen` 隐藏渲染，真实字体），1 设备像素 = 1 逻辑像素（96 DPI）；共 82 张 PNG，约 5.3 MB。

重新生成：`$env:PYTHONPATH = (Get-Location); python -X utf8 tests/gui_scripts/screenshots.py`（`--only main,library`、`--themes dark`、`--out <dir>` 可选；不联网、不碰真实 %APPDATA%）。

## 截图索引

同一窗口浅色在左、深色在右；点开看原图（1280×800，对话框另有一张默认尺寸 `@default`）。Cookie 状态与维护对话框的数据是脚本合成的（假 cookies.txt、假下载目录与假 %APPDATA%）。

| 窗口 | 浅色 | 深色 |
|---|---|---|
| 主窗口 1280×800（13 个任务、通知条警告、筛选行）<br><code>main.png</code> | <a href="light/main.png"><img src="light/main.png" width="440" alt="light/main"></a> | <a href="dark/main.png"><img src="dark/main.png" width="440" alt="dark/main"></a> |
| 主窗口 1000×640（默认尺寸）<br><code>main@1000x640.png</code> | <a href="light/main@1000x640.png"><img src="light/main@1000x640.png" width="440" alt="light/main@1000x640"></a> | <a href="dark/main@1000x640.png"><img src="dark/main@1000x640.png" width="440" alt="dark/main@1000x640"></a> |
| 设置 → 常规（对话框默认尺寸）<br><code>settings_general@default.png</code> | <a href="light/settings_general@default.png"><img src="light/settings_general@default.png" width="440" alt="light/settings_general@default"></a> | <a href="dark/settings_general@default.png"><img src="dark/settings_general@default.png" width="440" alt="dark/settings_general@default"></a> |
| 设置 → 常规<br><code>settings_general.png</code> | <a href="light/settings_general.png"><img src="light/settings_general.png" width="440" alt="light/settings_general"></a> | <a href="dark/settings_general.png"><img src="dark/settings_general.png" width="440" alt="dark/settings_general"></a> |
| 设置 → 并发与速度（对话框默认尺寸）<br><code>settings_concurrency@default.png</code> | <a href="light/settings_concurrency@default.png"><img src="light/settings_concurrency@default.png" width="440" alt="light/settings_concurrency@default"></a> | <a href="dark/settings_concurrency@default.png"><img src="dark/settings_concurrency@default.png" width="440" alt="dark/settings_concurrency@default"></a> |
| 设置 → 并发与速度<br><code>settings_concurrency.png</code> | <a href="light/settings_concurrency.png"><img src="light/settings_concurrency.png" width="440" alt="light/settings_concurrency"></a> | <a href="dark/settings_concurrency.png"><img src="dark/settings_concurrency.png" width="440" alt="dark/settings_concurrency"></a> |
| 设置 → 登录 / Cookie（对话框默认尺寸）<br><code>settings_cookie@default.png</code> | <a href="light/settings_cookie@default.png"><img src="light/settings_cookie@default.png" width="440" alt="light/settings_cookie@default"></a> | <a href="dark/settings_cookie@default.png"><img src="dark/settings_cookie@default.png" width="440" alt="dark/settings_cookie@default"></a> |
| 设置 → 登录 / Cookie<br><code>settings_cookie.png</code> | <a href="light/settings_cookie.png"><img src="light/settings_cookie.png" width="440" alt="light/settings_cookie"></a> | <a href="dark/settings_cookie.png"><img src="dark/settings_cookie.png" width="440" alt="dark/settings_cookie"></a> |
| 设置 → 网络（对话框默认尺寸）<br><code>settings_network@default.png</code> | <a href="light/settings_network@default.png"><img src="light/settings_network@default.png" width="440" alt="light/settings_network@default"></a> | <a href="dark/settings_network@default.png"><img src="dark/settings_network@default.png" width="440" alt="dark/settings_network@default"></a> |
| 设置 → 网络<br><code>settings_network.png</code> | <a href="light/settings_network.png"><img src="light/settings_network.png" width="440" alt="light/settings_network"></a> | <a href="dark/settings_network.png"><img src="dark/settings_network.png" width="440" alt="dark/settings_network"></a> |
| 设置 → 画质与大小（对话框默认尺寸）<br><code>settings_quality@default.png</code> | <a href="light/settings_quality@default.png"><img src="light/settings_quality@default.png" width="440" alt="light/settings_quality@default"></a> | <a href="dark/settings_quality@default.png"><img src="dark/settings_quality@default.png" width="440" alt="dark/settings_quality@default"></a> |
| 设置 → 画质与大小<br><code>settings_quality.png</code> | <a href="light/settings_quality.png"><img src="light/settings_quality.png" width="440" alt="light/settings_quality"></a> | <a href="dark/settings_quality.png"><img src="dark/settings_quality.png" width="440" alt="dark/settings_quality"></a> |
| 设置 → BT 下载（对话框默认尺寸）<br><code>settings_bt@default.png</code> | <a href="light/settings_bt@default.png"><img src="light/settings_bt@default.png" width="440" alt="light/settings_bt@default"></a> | <a href="dark/settings_bt@default.png"><img src="dark/settings_bt@default.png" width="440" alt="dark/settings_bt@default"></a> |
| 设置 → BT 下载<br><code>settings_bt.png</code> | <a href="light/settings_bt.png"><img src="light/settings_bt.png" width="440" alt="light/settings_bt"></a> | <a href="dark/settings_bt.png"><img src="dark/settings_bt.png" width="440" alt="dark/settings_bt"></a> |
| 设置 → YouTube（对话框默认尺寸）<br><code>settings_youtube@default.png</code> | <a href="light/settings_youtube@default.png"><img src="light/settings_youtube@default.png" width="440" alt="light/settings_youtube@default"></a> | <a href="dark/settings_youtube@default.png"><img src="dark/settings_youtube@default.png" width="440" alt="dark/settings_youtube@default"></a> |
| 设置 → YouTube<br><code>settings_youtube.png</code> | <a href="light/settings_youtube.png"><img src="light/settings_youtube.png" width="440" alt="light/settings_youtube"></a> | <a href="dark/settings_youtube.png"><img src="dark/settings_youtube.png" width="440" alt="dark/settings_youtube"></a> |
| 订阅更新（4 个订阅，连续失败 3 / 1）（对话框默认尺寸）<br><code>subscriptions@default.png</code> | <a href="light/subscriptions@default.png"><img src="light/subscriptions@default.png" width="440" alt="light/subscriptions@default"></a> | <a href="dark/subscriptions@default.png"><img src="dark/subscriptions@default.png" width="440" alt="dark/subscriptions@default"></a> |
| 订阅更新（4 个订阅，连续失败 3 / 1）<br><code>subscriptions.png</code> | <a href="light/subscriptions.png"><img src="light/subscriptions.png" width="440" alt="light/subscriptions"></a> | <a href="dark/subscriptions.png"><img src="dark/subscriptions.png" width="440" alt="dark/subscriptions"></a> |
| 平台状态（正常 / 限流 / 当前版本不支持）（对话框默认尺寸）<br><code>health@default.png</code> | <a href="light/health@default.png"><img src="light/health@default.png" width="440" alt="light/health@default"></a> | <a href="dark/health@default.png"><img src="dark/health@default.png" width="440" alt="dark/health@default"></a> |
| 平台状态（正常 / 限流 / 当前版本不支持）<br><code>health.png</code> | <a href="light/health.png"><img src="light/health.png" width="440" alt="light/health"></a> | <a href="dark/health.png"><img src="dark/health.png" width="440" alt="dark/health"></a> |
| 已下载内容 · 列表（含 5 条「新」）（对话框默认尺寸）<br><code>library_list@default.png</code> | <a href="light/library_list@default.png"><img src="light/library_list@default.png" width="440" alt="light/library_list@default"></a> | <a href="dark/library_list@default.png"><img src="dark/library_list@default.png" width="440" alt="dark/library_list@default"></a> |
| 已下载内容 · 列表（含 5 条「新」）<br><code>library_list.png</code> | <a href="light/library_list.png"><img src="light/library_list.png" width="440" alt="light/library_list"></a> | <a href="dark/library_list.png"><img src="dark/library_list.png" width="440" alt="dark/library_list"></a> |
| 已下载内容 · 网格（「新」角标）（对话框默认尺寸）<br><code>library_grid@default.png</code> | <a href="light/library_grid@default.png"><img src="light/library_grid@default.png" width="440" alt="light/library_grid@default"></a> | <a href="dark/library_grid@default.png"><img src="dark/library_grid@default.png" width="440" alt="dark/library_grid@default"></a> |
| 已下载内容 · 网格（「新」角标）<br><code>library_grid.png</code> | <a href="light/library_grid.png"><img src="light/library_grid.png" width="440" alt="light/library_grid"></a> | <a href="dark/library_grid.png"><img src="dark/library_grid.png" width="440" alt="dark/library_grid"></a> |
| 已下载内容 · 新内容（订阅自动更新带来、还没看过的作品）<br><code>library_new.png</code> | <a href="light/library_new.png"><img src="light/library_new.png" width="440" alt="light/library_new"></a> | <a href="dark/library_new.png"><img src="dark/library_new.png" width="440" alt="dark/library_new"></a> |
| 大图浏览（九图作品第 2 / 9 张，收藏 + 标签）（对话框默认尺寸）<br><code>viewer@default.png</code> | <a href="light/viewer@default.png"><img src="light/viewer@default.png" width="440" alt="light/viewer@default"></a> | <a href="dark/viewer@default.png"><img src="dark/viewer@default.png" width="440" alt="dark/viewer@default"></a> |
| 大图浏览（九图作品第 2 / 9 张，收藏 + 标签）<br><code>viewer.png</code> | <a href="light/viewer.png"><img src="light/viewer.png" width="440" alt="light/viewer"></a> | <a href="dark/viewer.png"><img src="dark/viewer.png" width="440" alt="dark/viewer"></a> |
| 内核更新（空闲）（对话框默认尺寸）<br><code>update@default.png</code> | <a href="light/update@default.png"><img src="light/update@default.png" width="440" alt="light/update@default"></a> | <a href="dark/update@default.png"><img src="dark/update@default.png" width="440" alt="dark/update@default"></a> |
| 内核更新（空闲）<br><code>update.png</code> | <a href="light/update.png"><img src="light/update.png" width="440" alt="light/update"></a> | <a href="dark/update.png"><img src="dark/update.png" width="440" alt="dark/update"></a> |
| 登录（精简版 ManualLoginDialog）（对话框默认尺寸）<br><code>login_manual@default.png</code> | <a href="light/login_manual@default.png"><img src="light/login_manual@default.png" width="440" alt="light/login_manual@default"></a> | <a href="dark/login_manual@default.png"><img src="dark/login_manual@default.png" width="440" alt="dark/login_manual@default"></a> |
| 登录（精简版 ManualLoginDialog）<br><code>login_manual.png</code> | <a href="light/login_manual.png"><img src="light/login_manual.png" width="440" alt="light/login_manual"></a> | <a href="dark/login_manual.png"><img src="dark/login_manual.png" width="440" alt="dark/login_manual"></a> |
| 登录管理（精简版）（对话框默认尺寸）<br><code>login_manager@default.png</code> | <a href="light/login_manager@default.png"><img src="light/login_manager@default.png" width="440" alt="light/login_manager@default"></a> | <a href="dark/login_manager@default.png"><img src="dark/login_manager@default.png" width="440" alt="dark/login_manager@default"></a> |
| 登录管理（精简版）<br><code>login_manager.png</code> | <a href="light/login_manager.png"><img src="light/login_manager.png" width="440" alt="light/login_manager"></a> | <a href="dark/login_manager.png"><img src="dark/login_manager.png" width="440" alt="dark/login_manager"></a> |
| Cookie 状态（正常 / 7 天内过期 / 已过期 / 文件不存在 / 浏览器 / 未配置）（对话框默认尺寸）<br><code>cookie@default.png</code> | <a href="light/cookie@default.png"><img src="light/cookie@default.png" width="440" alt="light/cookie@default"></a> | <a href="dark/cookie@default.png"><img src="dark/cookie@default.png" width="440" alt="dark/cookie@default"></a> |
| Cookie 状态（正常 / 7 天内过期 / 已过期 / 文件不存在 / 浏览器 / 未配置）<br><code>cookie.png</code> | <a href="light/cookie.png"><img src="light/cookie.png" width="440" alt="light/cookie"></a> | <a href="dark/cookie.png"><img src="dark/cookie.png" width="440" alt="dark/cookie"></a> |
| 维护 → 存储占用（8 个平台的占比条 + 表格）（对话框默认尺寸）<br><code>maintenance_storage@default.png</code> | <a href="light/maintenance_storage@default.png"><img src="light/maintenance_storage@default.png" width="440" alt="light/maintenance_storage@default"></a> | <a href="dark/maintenance_storage@default.png"><img src="dark/maintenance_storage@default.png" width="440" alt="dark/maintenance_storage@default"></a> |
| 维护 → 存储占用（8 个平台的占比条 + 表格）<br><code>maintenance_storage.png</code> | <a href="light/maintenance_storage.png"><img src="light/maintenance_storage.png" width="440" alt="light/maintenance_storage"></a> | <a href="dark/maintenance_storage.png"><img src="dark/maintenance_storage.png" width="440" alt="dark/maintenance_storage"></a> |
| 维护 → 清理（缩略图 / .part / 旧日志 / 旧诊断包）（对话框默认尺寸）<br><code>maintenance_cleanup@default.png</code> | <a href="light/maintenance_cleanup@default.png"><img src="light/maintenance_cleanup@default.png" width="440" alt="light/maintenance_cleanup@default"></a> | <a href="dark/maintenance_cleanup@default.png"><img src="dark/maintenance_cleanup@default.png" width="440" alt="dark/maintenance_cleanup@default"></a> |
| 维护 → 清理（缩略图 / .part / 旧日志 / 旧诊断包）<br><code>maintenance_cleanup.png</code> | <a href="light/maintenance_cleanup.png"><img src="light/maintenance_cleanup.png" width="440" alt="light/maintenance_cleanup"></a> | <a href="dark/maintenance_cleanup.png"><img src="dark/maintenance_cleanup.png" width="440" alt="dark/maintenance_cleanup"></a> |
| 维护 → 诊断（对话框默认尺寸）<br><code>maintenance_diag@default.png</code> | <a href="light/maintenance_diag@default.png"><img src="light/maintenance_diag@default.png" width="440" alt="light/maintenance_diag@default"></a> | <a href="dark/maintenance_diag@default.png"><img src="dark/maintenance_diag@default.png" width="440" alt="dark/maintenance_diag@default"></a> |
| 维护 → 诊断<br><code>maintenance_diag.png</code> | <a href="light/maintenance_diag.png"><img src="light/maintenance_diag.png" width="440" alt="light/maintenance_diag"></a> | <a href="dark/maintenance_diag.png"><img src="dark/maintenance_diag.png" width="440" alt="dark/maintenance_diag"></a> |

### v0.13 资料库的新界面（另一个脚本生成）

另有 22 张 PNG（约 2.1 MB），由 `tests/gui_scripts/shots_v013_library.py` 生成于 2026-11-05（`duplicates` 的两张 2026-11-07 重拍：列表里没勾的复选框有了边框）：同样的隐藏渲染和下面的机械检查 (a)–(e)，浅色 / 深色共 0 条发现（它的结果不在下面两张表里）。数据也是脚本合成的（一张 3072×4096 的大图、一对改名留下的作者文件夹、5 条已删除记录、临时目录里的坏 library.db）。
重新生成：`$env:PYTHONPATH = (Get-Location); python -X utf8 tests/gui_scripts/shots_v013_library.py --out <临时目录>`，再把 `<临时目录>\light\*.png`、`<临时目录>\dark\*.png` 复制到这里（不要直接 `--out docs/screenshots`：它的 `checks.json` 会盖掉这里的）。用 `screenshots.py` 重新生成这个 README 时，这一节不会保留，要重新加回。

| 窗口 | 浅色 | 深色 |
|---|---|---|
| 大图浏览 · 原尺寸（3072×4096 的图按 Z 之后 1:1，侧栏写着怎么拖动 / 缩放）<br><code>viewer_zoom.png</code> | <a href="light/viewer_zoom.png"><img src="light/viewer_zoom.png" width="440" alt="light/viewer_zoom"></a> | <a href="dark/viewer_zoom.png"><img src="dark/viewer_zoom.png" width="440" alt="dark/viewer_zoom"></a> |
| 大图浏览 · 全屏（F11：侧栏隐藏，上方「全屏：Esc 或 F11 退出」；隐藏渲染时仍是 1180×780，不是真屏幕的大小）<br><code>viewer_fullscreen.png</code> | <a href="light/viewer_fullscreen.png"><img src="light/viewer_fullscreen.png" width="440" alt="light/viewer_fullscreen"></a> | <a href="dark/viewer_fullscreen.png"><img src="dark/viewer_fullscreen.png" width="440" alt="dark/viewer_fullscreen"></a> |
| 大图浏览 · 退出全屏之后（侧栏和边距回来）<br><code>viewer_after_fullscreen.png</code> | <a href="light/viewer_after_fullscreen.png"><img src="light/viewer_after_fullscreen.png" width="440" alt="light/viewer_after_fullscreen"></a> | <a href="dark/viewer_after_fullscreen.png"><img src="dark/viewer_after_fullscreen.png" width="440" alt="dark/viewer_after_fullscreen"></a> |
| 重复作品（在用的那份缺 1 个文件：这一组默认不勾，「处理」写「请先选保留哪份」）（对话框默认尺寸）<br><code>duplicates@default.png</code> | <a href="light/duplicates@default.png"><img src="light/duplicates@default.png" width="440" alt="light/duplicates@default"></a> | <a href="dark/duplicates@default.png"><img src="dark/duplicates@default.png" width="440" alt="dark/duplicates@default"></a> |
| 重复作品（在用的那份缺 1 个文件：这一组默认不勾，「处理」写「请先选保留哪份」）<br><code>duplicates.png</code> | <a href="light/duplicates.png"><img src="light/duplicates.png" width="440" alt="light/duplicates"></a> | <a href="dark/duplicates.png"><img src="dark/duplicates.png" width="440" alt="dark/duplicates"></a> |
| 已删除的作品（搜索「2025」）（对话框默认尺寸）<br><code>deleted@default.png</code> | <a href="light/deleted@default.png"><img src="light/deleted@default.png" width="440" alt="light/deleted@default"></a> | <a href="dark/deleted@default.png"><img src="dark/deleted@default.png" width="440" alt="dark/deleted@default"></a> |
| 已下载内容 · 整理 → 导出收藏与标签… 之后（底部是结果）<br><code>library_export.png</code> | <a href="light/library_export.png"><img src="light/library_export.png" width="440" alt="light/library_export"></a> | <a href="dark/library_export.png"><img src="dark/library_export.png" width="440" alt="dark/library_export"></a> |
| 整理 → 导入… 的提问<br><code>import_ask.png</code> | <a href="light/import_ask.png"><img src="light/import_ask.png" width="440" alt="light/import_ask"></a> | <a href="dark/import_ask.png"><img src="dark/import_ask.png" width="440" alt="dark/import_ask"></a> |
| 已下载内容 · 导入之后（★ 回来了，底部是结果）<br><code>library_import.png</code> | <a href="light/library_import.png"><img src="light/library_import.png" width="440" alt="light/library_import"></a> | <a href="dark/library_import.png"><img src="dark/library_import.png" width="440" alt="dark/library_import"></a> |
| 恢复已下载内容的索引 · 一键恢复之前（对话框默认尺寸）<br><code>restore@default.png</code> | <a href="light/restore@default.png"><img src="light/restore@default.png" width="440" alt="light/restore@default"></a> | <a href="dark/restore@default.png"><img src="dark/restore@default.png" width="440" alt="dark/restore@default"></a> |
| 恢复已下载内容的索引 · 完成之后（对话框默认尺寸）<br><code>restore_done@default.png</code> | <a href="light/restore_done@default.png"><img src="light/restore_done@default.png" width="440" alt="light/restore_done@default"></a> | <a href="dark/restore_done@default.png"><img src="dark/restore_done@default.png" width="440" alt="dark/restore_done@default"></a> |

### v0.14 BT / YouTube 的新界面（另一个脚本生成）

另有 38 张 PNG（约 2.1 MB），由 `tests/gui_scripts/shots_v014.py` 生成于 2026-11-07：同样的隐藏渲染和下面的机械检查 (a)–(e)，(b) 里另外查几件事：主窗口每一行可见任务的「平台 / 类型 / 状态 / 文件」放得下、BT / YouTube 行的「信息」按「·」从后面去掉几段以后放得下（「目标」和别的行的「信息」本来就用省略号），设置页在对话框默认尺寸下不出滚动条，BT 文件夹很深时「BT 下载」页不出滚动条、须知不变宽，维护里有 4 份「BT 未完成的数据」时清理列表不出滚动条（后两项只检查、不出图）；浅色 / 深色共 0 条发现（它的结果不在下面两张表里）。数据是脚本合成的（7 个 BT 任务：下载中 / 暂停中 / 取种子信息 / 没有节点 / 校验 / 已暂停 / 完成，两个 YouTube 任务和一个 Instagram 任务，一个 12 个文件的私有种子，临时 BT 文件夹里的两份未完成数据；两个主题各用一个干净的临时 %APPDATA%，都是 10 行任务）。设置的 5 页和上面表里的 `settings_*` 是同样的页面，这里在 v0.14 的主窗口状态下再拍一遍，并做不出滚动条的检查。
重新生成：`$env:PYTHONPATH = (Get-Location); python -X utf8 tests/gui_scripts/shots_v014.py --out <临时目录>`（两个主题一次跑完，每个主题用自己干净的临时 %APPDATA%），然后把 `<临时目录>\light\*.png`、`<临时目录>\dark\*.png` 复制到这里（不要直接 `--out docs/screenshots`：它的 `checks.json` 会盖掉这里的）。它的临时 %APPDATA% 在 `%LOCALAPPDATA%\Temp\og\shots_*`；BT 页「保存到：…」和须知 ④ 的路径在每个 `\` 后面都能换行，`LOCALAPPDATA` 很深时也不出滚动条。用 `screenshots.py` 重新生成这个 README 时，这一节不会保留，要重新加回。

| 窗口 | 浅色 | 深色 |
|---|---|---|
| 主窗口 1280×800（BT 任务的各个阶段、YouTube 任务；输入框里一条磁力和一条带播放列表的 YouTube 链接，预览「（已在队列中）」「YouTube·单个（链接里的播放列表不下）」；状态栏带 ↓ / ↑ 速度）<br><code>main_v014.png</code> | <a href="light/main_v014.png"><img src="light/main_v014.png" width="440" alt="light/main_v014"></a> | <a href="dark/main_v014.png"><img src="dark/main_v014.png" width="440" alt="dark/main_v014"></a> |
| 主窗口 1000×640（BT / YouTube 行的「信息」从后面省略）<br><code>main_v014@1000x640.png</code> | <a href="light/main_v014@1000x640.png"><img src="light/main_v014@1000x640.png" width="440" alt="light/main_v014@1000x640"></a> | <a href="dark/main_v014@1000x640.png"><img src="dark/main_v014@1000x640.png" width="440" alt="dark/main_v014@1000x640"></a> |
| 设置 → 并发与速度（九个平台）（对话框默认尺寸）<br><code>settings_v014_concurrency@default.png</code> | <a href="light/settings_v014_concurrency@default.png"><img src="light/settings_v014_concurrency@default.png" width="440" alt="light/settings_v014_concurrency@default"></a> | <a href="dark/settings_v014_concurrency@default.png"><img src="dark/settings_v014_concurrency@default.png" width="440" alt="dark/settings_v014_concurrency@default"></a> |
| 设置 → 并发与速度（九个平台）<br><code>settings_v014_concurrency.png</code> | <a href="light/settings_v014_concurrency.png"><img src="light/settings_v014_concurrency.png" width="440" alt="light/settings_v014_concurrency"></a> | <a href="dark/settings_v014_concurrency.png"><img src="dark/settings_v014_concurrency.png" width="440" alt="dark/settings_v014_concurrency"></a> |
| 设置 → 网络（九个平台）（对话框默认尺寸）<br><code>settings_v014_network@default.png</code> | <a href="light/settings_v014_network@default.png"><img src="light/settings_v014_network@default.png" width="440" alt="light/settings_v014_network@default"></a> | <a href="dark/settings_v014_network@default.png"><img src="dark/settings_v014_network@default.png" width="440" alt="dark/settings_v014_network@default"></a> |
| 设置 → 网络（九个平台）<br><code>settings_v014_network.png</code> | <a href="light/settings_v014_network.png"><img src="light/settings_v014_network.png" width="440" alt="light/settings_v014_network"></a> | <a href="dark/settings_v014_network.png"><img src="dark/settings_v014_network.png" width="440" alt="dark/settings_v014_network"></a> |
| 设置 → 画质与大小（九个平台）（对话框默认尺寸）<br><code>settings_v014_quality@default.png</code> | <a href="light/settings_v014_quality@default.png"><img src="light/settings_v014_quality@default.png" width="440" alt="light/settings_v014_quality@default"></a> | <a href="dark/settings_v014_quality@default.png"><img src="dark/settings_v014_quality@default.png" width="440" alt="dark/settings_v014_quality@default"></a> |
| 设置 → 画质与大小（九个平台）<br><code>settings_v014_quality.png</code> | <a href="light/settings_v014_quality.png"><img src="light/settings_v014_quality.png" width="440" alt="light/settings_v014_quality"></a> | <a href="dark/settings_v014_quality.png"><img src="dark/settings_v014_quality.png" width="440" alt="dark/settings_v014_quality"></a> |
| 设置 → BT 下载（对话框默认尺寸）<br><code>settings_v014_bt@default.png</code> | <a href="light/settings_v014_bt@default.png"><img src="light/settings_v014_bt@default.png" width="440" alt="light/settings_v014_bt@default"></a> | <a href="dark/settings_v014_bt@default.png"><img src="dark/settings_v014_bt@default.png" width="440" alt="dark/settings_v014_bt@default"></a> |
| 设置 → BT 下载<br><code>settings_v014_bt.png</code> | <a href="light/settings_v014_bt.png"><img src="light/settings_v014_bt.png" width="440" alt="light/settings_v014_bt"></a> | <a href="dark/settings_v014_bt.png"><img src="dark/settings_v014_bt.png" width="440" alt="dark/settings_v014_bt"></a> |
| 设置 → YouTube（解题器那一行是「YouTube 解题器：deno 2.9.8 · ejs 0.8.0 正常」）（对话框默认尺寸）<br><code>settings_v014_youtube@default.png</code> | <a href="light/settings_v014_youtube@default.png"><img src="light/settings_v014_youtube@default.png" width="440" alt="light/settings_v014_youtube@default"></a> | <a href="dark/settings_v014_youtube@default.png"><img src="dark/settings_v014_youtube@default.png" width="440" alt="dark/settings_v014_youtube@default"></a> |
| 设置 → YouTube<br><code>settings_v014_youtube.png</code> | <a href="light/settings_v014_youtube.png"><img src="light/settings_v014_youtube.png" width="440" alt="light/settings_v014_youtube"></a> | <a href="dark/settings_v014_youtube.png"><img src="dark/settings_v014_youtube.png" width="440" alt="dark/settings_v014_youtube"></a> |
| 「BT / 磁力下载须知」（第一次手动加 BT 任务之前；①–④ 和三个按钮）（对话框默认尺寸）<br><code>bt_notice@default.png</code> | <a href="light/bt_notice@default.png"><img src="light/bt_notice@default.png" width="440" alt="light/bt_notice@default"></a> | <a href="dark/bt_notice@default.png"><img src="dark/bt_notice@default.png" width="440" alt="dark/bt_notice@default"></a> |
| 选择要下载的文件（12 个文件、两个没勾、部分已下载，填充文件不显示，放得下；有「以后直接全部下载」）（对话框默认尺寸）<br><code>bt_files@default.png</code> | <a href="light/bt_files@default.png"><img src="light/bt_files@default.png" width="440" alt="light/bt_files@default"></a> | <a href="dark/bt_files@default.png"><img src="dark/bt_files@default.png" width="440" alt="dark/bt_files@default"></a> |
| 选择要下载的文件（同上）<br><code>bt_files.png</code> | <a href="light/bt_files.png"><img src="light/bt_files.png" width="440" alt="light/bt_files"></a> | <a href="dark/bt_files.png"><img src="dark/bt_files.png" width="440" alt="dark/bt_files"></a> |
| 选择要下载的文件 · 放不下（剩余 8 GB：底部变成警告色，写明还要写多少）（对话框默认尺寸）<br><code>bt_files_noroom@default.png</code> | <a href="light/bt_files_noroom@default.png"><img src="light/bt_files_noroom@default.png" width="440" alt="light/bt_files_noroom@default"></a> | <a href="dark/bt_files_noroom@default.png"><img src="dark/bt_files_noroom@default.png" width="440" alt="dark/bt_files_noroom@default"></a> |
| 选择文件… · 保存选择（已经开始的种子：按钮是「保存选择」「取消」，没有「以后直接全部下载」）（对话框默认尺寸）<br><code>bt_files_save@default.png</code> | <a href="light/bt_files_save@default.png"><img src="light/bt_files_save@default.png" width="440" alt="light/bt_files_save@default"></a> | <a href="dark/bt_files_save@default.png"><img src="dark/bt_files_save@default.png" width="440" alt="dark/bt_files_save@default"></a> |
| 维护 → 清理 → 「BT 未完成的数据」（一份属于下载中的任务、一份「没有对应的任务」；有 BT 数据时窗口从 780×720 起按列表的高度加高，这里是 780×768）（对话框默认尺寸）<br><code>maintenance_bt@default.png</code> | <a href="light/maintenance_bt@default.png"><img src="light/maintenance_bt@default.png" width="440" alt="light/maintenance_bt@default"></a> | <a href="dark/maintenance_bt@default.png"><img src="dark/maintenance_bt@default.png" width="440" alt="dark/maintenance_bt@default"></a> |
| 维护 → 清理 → 「BT 未完成的数据」<br><code>maintenance_bt.png</code> | <a href="light/maintenance_bt.png"><img src="light/maintenance_bt.png" width="440" alt="light/maintenance_bt"></a> | <a href="dark/maintenance_bt.png"><img src="dark/maintenance_bt.png" width="440" alt="dark/maintenance_bt"></a> |

## 机械检查

- **(a)** 默认宽度下工具栏没有出现溢出按钮 `qt_toolbar_ext_button`（只对主窗口）。
- **(b)** 每个可见 QLabel / 按钮 / 下拉框 / 表头 / 标签页的文字放得下：`fontMetrics().horizontalAdvance(text) <= width()`（自动换行的标签比较 `heightForWidth`；只有自己做省略号处理、`SizePolicy.Ignored` 的两个标签允许省略）。
- **(c)** 每个可见 QLabel / 按钮的文字色与截图里控件边缘采样到的背景色对比度 ≥ 3:1（`gui.app.contrast`，文字色取样式表 `color:` 或生效的调色板角色）；另外对每个主题整体检查 `SEMANTIC_COLORS`、订阅 / 平台状态表格的硬编码颜色和调色板角色对。
- **(d)** 没有可见控件超出其父控件的矩形（滚动区域 viewport 内的子控件除外）。
- **(e)** 深色：截图里没有 ≥ 40×40 px 的纯白 `#ffffff` 矩形（网格视图的缩略图格子除外）；浅色不检查。

✅ = 无发现；❌ n = n 条发现（详情见下）；— = 不适用。

| 窗口 | 主题 | a 工具栏不溢出 | b 文字放得下 | c 对比度 ≥ 3:1 | d 不超出父控件 | e 深色无纯白块 |
|---|---|---|---|---|---|---|
| `main` | light | ✅ | ✅ | ✅ | ✅ | — |
| `main` | dark | ✅ | ✅ | ✅ | ✅ | ✅ |
| `main@1000x640` | light | ✅ | ✅ | ✅ | ✅ | — |
| `main@1000x640` | dark | ✅ | ✅ | ✅ | ✅ | ✅ |
| `settings_general@default` | light | — | ✅ | ✅ | ✅ | — |
| `settings_general@default` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `settings_general` | light | — | ✅ | ✅ | ✅ | — |
| `settings_general` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `settings_concurrency@default` | light | — | ✅ | ✅ | ✅ | — |
| `settings_concurrency@default` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `settings_concurrency` | light | — | ✅ | ✅ | ✅ | — |
| `settings_concurrency` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `settings_cookie@default` | light | — | ✅ | ✅ | ✅ | — |
| `settings_cookie@default` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `settings_cookie` | light | — | ✅ | ✅ | ✅ | — |
| `settings_cookie` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `settings_network@default` | light | — | ✅ | ✅ | ✅ | — |
| `settings_network@default` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `settings_network` | light | — | ✅ | ✅ | ✅ | — |
| `settings_network` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `settings_quality@default` | light | — | ✅ | ✅ | ✅ | — |
| `settings_quality@default` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `settings_quality` | light | — | ✅ | ✅ | ✅ | — |
| `settings_quality` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `settings_bt@default` | light | — | ✅ | ✅ | ✅ | — |
| `settings_bt@default` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `settings_bt` | light | — | ✅ | ✅ | ✅ | — |
| `settings_bt` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `settings_youtube@default` | light | — | ✅ | ✅ | ✅ | — |
| `settings_youtube@default` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `settings_youtube` | light | — | ✅ | ✅ | ✅ | — |
| `settings_youtube` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `subscriptions@default` | light | — | ✅ | ✅ | ✅ | — |
| `subscriptions@default` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `subscriptions` | light | — | ✅ | ✅ | ✅ | — |
| `subscriptions` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `health@default` | light | — | ✅ | ✅ | ✅ | — |
| `health@default` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `health` | light | — | ✅ | ✅ | ✅ | — |
| `health` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `library_list@default` | light | — | ✅ | ✅ | ✅ | — |
| `library_list@default` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `library_list` | light | — | ✅ | ✅ | ✅ | — |
| `library_list` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `library_grid@default` | light | — | ✅ | ✅ | ✅ | — |
| `library_grid@default` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `library_grid` | light | — | ✅ | ✅ | ✅ | — |
| `library_grid` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `library_new` | light | — | ✅ | ✅ | ✅ | — |
| `library_new` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `viewer@default` | light | — | ✅ | ✅ | ✅ | — |
| `viewer@default` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `viewer` | light | — | ✅ | ✅ | ✅ | — |
| `viewer` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `update@default` | light | — | ✅ | ✅ | ✅ | — |
| `update@default` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `update` | light | — | ✅ | ✅ | ✅ | — |
| `update` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `login_manual@default` | light | — | ✅ | ✅ | ✅ | — |
| `login_manual@default` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `login_manual` | light | — | ✅ | ✅ | ✅ | — |
| `login_manual` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `login_manager@default` | light | — | ✅ | ✅ | ✅ | — |
| `login_manager@default` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `login_manager` | light | — | ✅ | ✅ | ✅ | — |
| `login_manager` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `cookie@default` | light | — | ✅ | ✅ | ✅ | — |
| `cookie@default` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `cookie` | light | — | ✅ | ✅ | ✅ | — |
| `cookie` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `maintenance_storage@default` | light | — | ✅ | ✅ | ✅ | — |
| `maintenance_storage@default` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `maintenance_storage` | light | — | ✅ | ✅ | ✅ | — |
| `maintenance_storage` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `maintenance_cleanup@default` | light | — | ✅ | ✅ | ✅ | — |
| `maintenance_cleanup@default` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `maintenance_cleanup` | light | — | ✅ | ✅ | ✅ | — |
| `maintenance_cleanup` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `maintenance_diag@default` | light | — | ✅ | ✅ | ✅ | — |
| `maintenance_diag@default` | dark | — | ✅ | ✅ | ✅ | ✅ |
| `maintenance_diag` | light | — | ✅ | ✅ | ✅ | — |
| `maintenance_diag` | dark | — | ✅ | ✅ | ✅ | ✅ |

### 主题级颜色检查（SEMANTIC_COLORS / 硬编码表格色 / 调色板角色）

- **light**：全部 ≥ 3:1
- **dark**：全部 ≥ 3:1

### 发现清单

没有发现。

## 值得人工看一眼

<!-- manual-notes:start -->
通过了机械检查但看截图时仍觉得值得再看一眼的地方（v0.7.1 视觉修复后重新看过；上一轮列出的问题——深色输入框 / 日志框没有边框、隔行底色看不出、0% 进度条像空心框、订阅表横向滚动、「结果」列省略、角标像通知气泡、▶ 在深色缩略图上消失、TikTok 行偏亮粉、禁用文字擦线、内核更新说明的加粗看不出——都已处理，见下方各窗口）：

- **主窗口（深色）**：输入框 / 日志框现在有 1 px `palette(mid)` 边框（焦点时换成主题蓝），隔行底色 `#2b2c30` vs `#18191b` 一眼可见，0% 进度条是带边框的凹槽加灰色 `0%`。
  仍值得看：1000×640 时「识别到：…」一行被右侧的「主页最多下载」挤到只剩省略号（自我省略的标签，机械检查放行）；
  选中行上的进度条文字（Fusion 画的 `50%`）在高亮蓝上对比一般；工具栏最右的「更多」已换成 ⋯ 图标。
- **设置（深色）**：QLineEdit 有边框后表单不再"平"，QSpinBox / QComboBox 仍是 Fusion 自己的框（边线是 `window.darker(140)`，深色下比 QLineEdit 的边框淡一级，两者并排时略有差别）。
  登录 / Cookie 页「方式」列 190 px，下拉框完整；网络页正常。
- **订阅更新**：默认 1080×560，九列在默认尺寸下全部放下、没有横向滚动条；失败行用的是主题的 error / warn（`#e8716b` / `#e0a84a`），与任务表的失败红一致。
  「最近错误」和「链接」仍靠省略号 + 悬停看全文。
- **平台状态**：「结果」列按内容自适应，"失败（当前版本不支持）"完整显示；灰色的历史错误改用主题 muted 色（`#a0a4ab`）。
- **已下载内容**：网格角标改成"N 张"的小圆角矩形（半透明深灰底、白字，两个主题一样）；▶ 是半透明黑盘加一圈白边，在深色封面上也能看见。
  浅色主题里缩略图的 `palette(mid)` 边框比深色明显，可以接受。
- **内核更新**：禁用的「更新全部」现在是普通按钮底色 + 禁用文字色（3.9:1 / 4.3:1），不再是"蓝底同色字"；说明文字的强调改用主题 warn 色。
- **Cookie 状态 / 维护**：新增到截图集。Cookie 状态六种状态颜色都读得清；维护 → 存储占用的「最近下载」列此前把 `YYYYMMDD` 当成 Unix 时间显示成 1970 年，已改；
  清理页默认 780×560 时七类全部放下。
- **两个主题共同**：禁用控件文字现在是深色 `#8a8c92`（按钮上 3.9:1）、浅色 `#76787e`（按钮上 4.3:1），仍明显比正常文字淡。
- **已下载内容 · 新内容（v0.9）**：「新」是红底白字的小圆角（两个主题同一个红 `#d64545`，白字 5.7:1，画在表格和缩略图上都清楚）；
  列表在 ★ 后单独一列「新」，网格在缩略图格子右上角，「N 张」移到它左边。和「N 张」一样按 160 px 方格定位，竖图时角标落在图片右侧的空白里。
  默认 1020 宽时第一行筛选放得下「新内容（N）」，搜索框相应变窄（占位文字省略）。
- **大图浏览（v0.9）**：背景是主题的 thumb_bg（浅 `#e4e6ea` / 深 `#3a3c41`），图片居中、不超过原尺寸；右上角「2 / 9」是半透明深灰底白字，
  在深色背景上底色对比偏弱但文字清楚。右栏固定 300 px，长链接中间省略（悬停看完整链接），文件名过长同样中间省略。
- **v0.13 资料库的新界面**：另有 22 张截图由 `tests/gui_scripts/shots_v013_library.py` 生成（大图浏览原尺寸 / 全屏、重复作品、已删除的作品、导出 / 导入、一键恢复），索引在上面「v0.13 资料库的新界面」一节。用 `screenshots.py` 重新生成这个 README 后那一节没有了，要照它的做法重新加回（这一条在人工区里，会保留）。
- **v0.14 BT / YouTube 的新界面**：另有 38 张截图由 `tests/gui_scripts/shots_v014.py` 生成（BT / YouTube 任务行、设置的五页、「BT / 磁力下载须知」、选择要下载的文件和「保存选择」、维护里的「BT 未完成的数据」），索引在上面「v0.14 BT / YouTube 的新界面」一节，同样要在重新生成后加回。`screenshots.py` 自己的表里多了 `settings_bt` / `settings_youtube` 两页。
  仍值得看：BT 页「保存到：…」和须知的 ④ 都写着 BT 文件夹的完整路径，长路径在每个 `\` 后面都能换行（`C:` 和后面的部分可能分在两行），路径再长也不撑宽页面、不出滚动条。1000×640 时 BT / YouTube 行的「信息」按「·」从后面省略，完整的在悬停提示里。
<!-- manual-notes:end -->
