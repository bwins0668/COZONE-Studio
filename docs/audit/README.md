# OmniGrab v0.5.0 全面审计汇总（2026-11-01）

> **状态（v0.5.1，2026-11-01）**：下文“必修”14 项全部修复，“应修”中除标注外全部修复；修复内容见 README 的 v0.5.1 一节。
> 未修 / 有意保留：已下载内容窗口双击可打开任意扩展名文件（自用，索引只收媒体扩展名已够）；ruff 的风格类告警（S110 / BLE001 / FURB167 等）不是本项目的门禁，只修了正确性相关的条目。

五个方向各一份完整报告，本文是汇总与下一轮计划：

| 报告 | 范围 | 发现数 |
|---|---|---|
| [core.md](core.md) | 调度器、下载器、更新器、签名服务、持久化 | 30+ |
| [security.md](security.md) | Cookie、回环服务、文件名、子进程、供应链、隐私 | 20+（无高危） |
| [engines.md](engines.md) | 7 个平台引擎的语义一致性、错误分类、健壮性 | 40+，含一致性矩阵 |
| [gui.md](gui.md) | Qt 线程、阻塞、流程死角、持久化、精简版/完整版 | 50 |
| [build-tests.md](build-tests.md) | 测试质量与覆盖率、打包体积、仓库卫生 | 30+，含测量数据 |

## 总体结论

架构是对的，基础做得扎实：worker 子进程 + 单行 JSON 事件协议没有管道死锁；更新器有校验 / 编译 / 导入测试 / 回滚链；
分块下载有大小校验和不拼接保护；签名服务有 token、单实例、空闲退出；GUI 跨线程全部走信号；
测试 117 个两次运行结果一致，无 flaky；无 `shell=True`、无 `verify=False`、无遥测、Cookie 不进日志。

问题集中在三类：**（1）“无人值守”链路上有几个会让它静默失效的洞；（2）各平台的日期 / 增量 / 错误语义不一致，会造成悄悄漏下或错日；（3）持久化和数据完整性有几处非原子写和一个会损坏文件的时序。**
安全方面没有高危，中危都是“平台返回的内容直接进路径 / 域名后缀匹配”这一类，自用风险低但修起来便宜。

## 必修（严重 / 高）

| # | 问题 | 位置 | 影响 |
|---|---|---|---|
| 1 | `--tray` 自启时若上次有未完成任务，队列被恢复为**暂停**，托盘里看不到提示；定时订阅更新不停往暂停队列加任务，永远不跑 | `gui/main_window.py:969-972` | 无人值守形同虚设 |
| 2 | 关闭软件时正在运行的任务被 `taskkill` 后走正常收尾，记成“完成/失败”而非重新排队，与关闭对话框的承诺相反 | `core/scheduler.py:333-338, 487-504` | 半截任务丢失 |
| 3 | 分块下载：`.part.json` 进度在 `BufferedWriter` 刷盘之前就保存；被杀/断电后续传通过大小校验，文件中留下一段全零 | `engines/base.py:483-498` | 静默损坏的“完整”视频 |
| 4 | 调度循环没有异常保护，`Settings.load` 不校验类型；手改 `"max_tasks": "6"` 直接让调度线程死掉，所有任务永远“排队中” | `core/scheduler.py:356-392`, `core/settings.py:120-123` | 整个软件假死，无提示 |
| 5 | 无单实例保护：托盘运行时再双击 exe，两个调度器共用 tasks.json / settings.json / library.db，订阅下载两遍 | `gui/app.py` | 数据互相覆盖 |
| 6 | 下载目录所在盘不存在：打开目录按钮抛未捕获异常；worker 的 OSError 被当作可重试 → 重试 → 触发“平台改版自动更新内核” | `main_window.py:841,845`, `scheduler.py:59,533` | 误判、误更新 |
| 7 | B站日期用机器本地时区，yt-dlp 文件名 / `_generic` 用 UTC；北京 00:00–08:00 发布的视频前缀差一天，封面与视频前缀不一致 | `bilibili_engine.py:355-359` vs `:41,:836` | 错日、重复下载 |
| 8 | 限流被静默吞掉 + 增量停止 = 永久缺口：微博列表接口失败只打 debug 任务仍“完成”；IG 中途限流后“只补新内容”会在已有处停下，中间漏掉的永远补不回 | `weibo_engine.py:134-149,463-498`, `instagram_engine.py:164-168` | 悄悄漏内容 |
| 9 | 增量计数单位不一致：原生引擎按作品，gallery-dl 引擎（X / TikTok / IG-Cookie）按**文件**；N=10 时一条 10 图 TikTok 图集就停 | `gdl_runner.py:157` | X / TikTok 增量过早停止 |
| 10 | IG Cookie 模式静默忽略文案和日期范围 | `instagram_engine.py:303-334` | 功能缺失无提示 |
| 11 | 完整版打包把 107 个无关 Qt DLL + 2620 个 QML 文件（≈90 MB）带进来，`_keep` 只在 lite 时过滤 | `OmniGrab.spec:51` | zip 可从 210 → ~170 MB |
| 12 | 工具栏和状态栏在默认窗口宽度下溢出：内核更新按钮落到 `»` 里，“有新版本”写在看不见的按钮上；状态栏常驻文字 2028 px，临时提示区域 0 px，所有通知都看不见 | `main_window.py:140-166, 916-938` | 通知全部丢失 |
| 13 | `TaskSpec.from_dict` 遇到未知字段抛错，整条任务被丢弃（降级或删字段后 tasks.json 清空） | `core/models.py:85-89` | 任务记录丢失 |
| 14 | 7 个平台引擎离线覆盖率 0%，router 无测试（56 例探测发现 2 处误判） | `tests/` | 平台改接口时只有联网测试能发现 |

## 应修（中）

- 手动与自动 `apply_updates` 不互斥，共用 tmp 文件，可能互删（`updater.py:604-675`）。
- 更新器把元数据里的 `version` / `filename` 直接拼路径；镜像的 sha256 只是自洽（`updater.py:634-637, 368-394`）。
- `settings.json` / `tasks.json` 非原子写入；订阅与更新器已是 tmp + replace（`settings.py:129`, `main_window.py:951`）。
- 重试分类全靠中文关键字：英文 404 / private 会被重试；`error_class` 把三条死链归为同类 → 触发无意义的内核更新；`\b429\b` 会匹配 URL 里的 `/status/429`（`scheduler.py:59, 78-83, 509`）。
- 孤儿 worker：GUI 崩溃后下载继续、不可见；`shutdown()` 后循环还能再起一个（`events.py:34-41`, `scheduler.py:357-360`）。
- 跨进程续传不校验 `.part` 来源（大小 / ETag），不同画质镜像会被拼接；抖音把低清 gear 当镜像，慢节点切换后静默降质（`base.py:346-373`, `douyin_engine.py:80-107`）。
- `cancel()` 落在 `status=RUNNING` 与 `Popen` 返回之间时被忽略（`scheduler.py:253-264`）。
- 域名用 `endswith("bilibili.com")`，`xbilibili.com` 也算；B站 `_generic` 原样交给 yt-dlp（`router.py:62…168`）。
- 第三方 fxtwitter / vxtwitter 返回的推文 id 未清洗进文件名；README 未披露这两个第三方请求（`x_engine.py:273…399`）。
- 已下载内容窗口双击可打开任意扩展名文件；索引不限扩展名（`library_dialog.py:348`, `library.py:50`）。
- “退出登录”只删 cookies.txt，QtWebEngine 的 `webprofile` 永久保留登录态（`login_dialog.py:70-81`）。
- `safe_name` 漏保留名（`nul` 实测产生幽灵目录）、尾空格、零宽字符；文案头部换行可注入“原链接”（`base.py:44-49, 587-593`）。
- IG / Threads 的 DASH 视频绕过 `MediaDownloader`：无限速、无续传、无分段，且两处 70 行重复。
- 单个异常作品中止整个主页（IG / Threads / 微博 / 抖音列表循环无逐条 try）；B站 `wbi_key` KeyError 在 try 之外。
- B站重试叠加：`BiliApi.get` × yt-dlp retries × `YtdlRunner` × 直连失败再 yt-dlp × 调度器重试。
- 日期前缀时区三套：UTC（IG / Threads / X / TikTok）、北京（微博）、机器本地（B站 / 抖音）；置顶启发式 5 种实现。
- 错误文案与调度器关键字错配：TikTok 通用失败含“账号不存在”永不重试；IG 429 → NeedLogin 无冷却。
- 精简版抖音 `LITE_HINT` 被当作可重试 → 重试 → 自动更新内核，盖住真正的提示。
- 恢复 / 重试的任务沿用旧 `out_dir` / `proxy`（只刷新 cookies）。
- 已下载内容窗口在 GUI 线程查询，下载时每 3 秒重建 500 行；更新窗口是模态且检查期间无法关闭。
- 对话框 / 菜单泄漏：每次登录泄漏一个 `QWebEngineView`，每次右键一个 `QMenu`。
- 依赖全部 `>=` 未锁定；pyinstaller 不在任何 requirements；构建产物 790 MB 落在 OneDrive 同步的仓库根目录。
- 测试泄漏临时目录（`dl_chunk_*` 已 840 MB）；三个 GUI 测试模块与 `tests/README.md` 的子进程设计相悖；有一条 `assert … or True`。
- 仓库卫生：三个 `__init__.py` 带 BOM、CRLF/LF 混用无 `.gitattributes`、无 `LICENSE`、`updater` 的 `logging` 在 GUI 里没有 handler。

## 测量数据

| 项 | 值 |
|---|---|
| 离线测试 | 117 通过 / 21 跳过，105 s，两次运行一致 |
| 覆盖率 | 总 49%；core 74–100%，GUI 主窗口 80%，**7 个平台引擎 0%**，router 50%，update_dialog 0% |
| 完整版 | 510.6 MB / 2889 文件（zip 210）；其中无关 Qt DLL + QML ≈ 90 MB，ffmpeg 83.6 MB，WebEngineCore 194 MB |
| 精简版 | 170.2 MB / 97 文件（zip 71） |
| 启动到出窗口 | 完整版 0.87–1.08 s，精简版 0.87 s |
| worker 开销 | `--cli` 快速失败 1.0 s |
| ruff E/F/B/UP | 263 条（207 可自动修），实质问题 13 × B904、4 × F401、1 × B023 |

## 修复轮（4 个方向并行）—— 已于 v0.5.1 完成

这一轮不加功能，把审计出的东西按方向收口。四个方向互不冲突，已并行完成：

**A. 调度与持久化可靠性**（`scheduler.py`、`settings.py`、`models.py`、`main_window.py` 恢复 / 关闭逻辑、`app.py`）
关闭时运行中任务重新排队；调度循环加异常保护 + 设置类型校验与默认值回退；`settings.json` / `tasks.json` 原子写；`from_dict` 按 `fields()` 过滤；
`--tray` 模式下恢复不暂停（或托盘气泡提示并提供“继续”）；单实例（`QLocalServer` 或锁文件，第二个实例把窗口唤起）；下载盘不存在的检测与提示；
`cancel()` 竟态；Windows Job Object 让 GUI 退出时 worker 一并退出；重试 / 恢复刷新 `out_dir` / `proxy`。

**B. 下载器与文件完整性**（`base.py`、`douyin_engine.py` 镜像、`updater.py`）
`cmap.save` 前 `flush`；跨进程 `.part` 校验（记录 total + ETag/Last-Modified 到 `.part.json`，不符则重下）；抖音只把同 gear 的 URL 当镜像；
`safe_name` 保留名 / 尾空格 / 零宽字符；文案头部去换行；更新器 version 正则校验 + `basename` + `commonpath`，sha256 优先取 pypi.org，手动 / 自动更新互斥；
IG / Threads DASH 下载改走 `MediaDownloader`。

**C. 引擎语义统一**（`engines/*`、`gdl_runner.py`、`scheduler.py` 的错误分类接口）
引擎向调度器抛**结构化错误类型**（permanent / transient / rate_limited / need_login / unsupported），调度器按类型而非中文关键字决定重试 / 冷却 / 改版检测；
统一 `DateGate`（建议全部按北京时间生成日期前缀和过滤，README 写明）与一份置顶启发式；gallery-dl 引擎的增量按作品计数（自定义 skip 回调）；
限流 / 列表接口失败时任务标记“不完整”且**不推进增量停止**；IG Cookie 模式接上文案与日期；逐条 try 保证单个坏作品不毁整个主页；
B站重试去叠加；域名精确匹配；fxtwitter id 校验；精简版 `LITE_HINT` 归为 unsupported。

**D. 构建、测试与 GUI 收口**（`OmniGrab.spec`、`build.ps1`、`tests/`、GUI 布局）
完整版也过滤 `qml/` 与无关 Qt DLL（−90 MB）；构建输出移出 OneDrive 仓库；锁定依赖版本；
为 7 个引擎录制 API JSON 回放夹具做离线测试、补 `test_router.py`（修两处误判）、补运行中取消测试；清理测试临时目录泄漏；
工具栏改为图标 + 溢出到菜单、状态栏通知改为独立的“通知”区域或日志面板；已下载内容查询移到线程；修 ruff 实质问题；加 `.gitattributes`、`LICENSE`。

修复轮已完成，下一轮可以回到功能（深色主题、缩略图预览、X / TikTok 接自带下载器等）。
