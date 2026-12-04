# OmniGrab v0.5.0 测试 / 构建 / 可维护性审计

- 审计对象：`main @ 2cbd5b0`（v0.5.0），只读，未修改任何被跟踪文件
- 环境：Windows 11 Pro 26300，Python 3.12.10（`%LOCALAPPDATA%\Temp\og\venv`），SQLite 3.49.1
- 冻结包：`%LOCALAPPDATA%\Temp\og\dist-full\OmniGrab`、`dist-lite\OmniGrab`（同一提交构建）
- 所有临时产物都在 `%LOCALAPPDATA%\Temp\og\audit_*`；测试与启动计时期间 `%APPDATA%` 均被重定向，未触碰真实 `%APPDATA%\OmniGrab`
- 严重度：**critical** 会丢数据/必然出错 · **high** 明显缺口或可观收益 · **medium** 值得排期 · **low** 顺手修

---

## 0. 关键数字速览

| 项目 | 结果 |
|---|---|
| 离线测试 | **117 passed, 21 skipped**（network），两次运行 105.0 s / 104.3 s，coverage 下 110.4 s；**无失败、无 flaky** |
| 语句覆盖率（含子进程） | **49.1 %**（9467 条语句）；core 平均 ≈ 82 %，gui ≈ 71 %，engines ≈ 25 %（7 个模块 0 %） |
| 完整版 dist | **510.6 MB / 2889 文件**（zip 209.7 MB）；PySide6 388.4 MB，ffmpeg 83.6 MB |
| 精简版 dist | **170.2 MB / 97 文件**（zip 70.7 MB）；ffmpeg 83.6 MB = 49 % |
| 完整版明显死重 | **107 个未用 Qt6 DLL = 72.9 MB** + `qml/` 18.6 MB（2620 文件）≈ **90 MB** |
| GUI 冷/热启动（到窗口标题出现） | 完整版 1.08 / 0.87 / 0.87 s；精简版 0.88 / 0.87 / 0.87 s |
| `--cli` 快速失败（≈ worker 启动开销） | 冻结 exe 1.02–1.03 s（两版相同）；venv `python -m omnigrab` 1.01 s |
| ruff `E,F,B,UP`（忽略 E501） | 263 条，其中 207 条可自动修复；真正的问题约 20 条（13×B904、4×F401、2×F541、1×B023） |
| 代码量 | `omnigrab/` 12 907 行 / 38 文件；`tests/` 4 395 行 / 24 文件；>800 行：`gui/main_window.py` 1007、`engines/bilibili_engine.py` 849 |
| 类型注解 | core 返回值 91 % / 参数 92 %；engines 78 % / 81 %；gui 60 % / 69 %；tests 14 % |
| 依赖 | PySide6 6.12.0、gallery-dl 1.32.18、yt-dlp 2026.10.26、requests 2.34.2、imageio-ffmpeg 0.7.0（ffmpeg 7.1）、pyinstaller 6.22.3；`requirements.txt` 全部 `>=` 未锁定 |

---

## 1. 测试套件质量

### 1.1 运行结果

```
run 1:  117 passed, 21 skipped in 105.03s
run 2:  117 passed, 21 skipped in 104.28s      <- 结果与耗时完全一致，未观察到 flaky
coverage run: 117 passed, 21 skipped in 110.35s
```

最慢 15 个（两次运行数值几乎一样，说明是刻意的 sleep/限速，不是抖动）：

| 耗时 | 用例 |
|---|---|
| 19.2 s | `test_chunked_download.py::test_mirror_with_different_size_is_not_spliced` |
| 15.1 s | `test_downloader.py::test_all_urls_dead_reports_fail_and_leaves_no_part` |
| 6.5 s ×3 | `test_downloader.py::test_fallback_to_a_different_file_is_not_spliced / test_resume_after_dropped_connection / test_slow_node_switches_to_fast_mirror` |
| 6.0 s | `test_scheduler.py::test_transient_failure_is_retried_once` |
| 5.1 s ×3 | `test_speed_limit.py::test_limit_*`（限速 400 KB/s 下 2 MB 本来就要 5 s） |
| 4.6 s | `test_chunked_download.py::test_slow_chunk_switches_mirror` |
| 4.1 s | `test_dy_service.py::test_stale_state_file_is_ignored` |
| 4.0 s | `test_updater.py::test_background_check_uses_fresh_stamp_without_network` |

这 15 个用例占 97 s / 105 s。其余 ~120 个用例合计 8 s（4 个子进程 GUI 脚本每个 0.76–0.85 s）。

`test_all_urls_dead_reports_fail_and_leaves_no_part` 15 s 全部是 `retries=3` × `timeout=5` 的真实等待；`test_mirror_with_different_size_is_not_spliced` 19 s 同理。两者都可以把 `TaskOptions(timeout=…)` 调小 2–3 倍而不改变语义。

### 1.2 隔离与基础设施（做得好的部分）

- `tests/conftest.py:29-72`：在导入任何 `omnigrab` 模块之前重定向 `%APPDATA%`，并在 session fixture 里**断言** `settings.app_dir()` 确实落在临时目录且 ≠ 真实目录。这是整个套件最有价值的一道防线，本次审计也借此放心运行。
- 真实本机 HTTP 服务（`test_downloader` / `test_chunked_download` / `test_speed_limit` / `test_updater.wheel_server`）而不是 mock `requests`：慢节点、断线、Range 忽略、镜像文件不同大小、sha256 不符等都是真协议行为，回归能被真实捕获。
- `test_scheduler.py` 用真实 `python -m omnigrab --worker` 子进程验证“永久失败不重试 / 临时失败重试一次 / 平台并发上限 / 日志文件”；`test_library_dialog.py::test_on_file_hook_indexes_through_fake_worker` 用打印 `@@OG` 事件的假 worker 打通 Scheduler → on_file → AsyncIndexer → SQLite → 对话框整条链。
- `test_scheduler_policy.py` 把 `Scheduler._run` 换成脚本化结果并注入 `clock`，使退避 / 429 冷却 / 时段门控 / 同类失败自动更新这些策略在 1–2 s 内确定性地跑完，而且断言的是用户可见文案与 `not_before` 时间戳，不是内部调用次数。
- `test_updater.py` 用假包 `og_fakepkg` + 现场打的 wheel 覆盖了 `_UpdatedFinder/_GuardedLoader` 回退、坏记录、路径逃逸 wheel、sha256 拒绝、回滚、previous 清理——这是最难测的模块，却是覆盖最扎实的之一（73.6 %，未覆盖的主要是真网络 `check()`）。
- `test_autostart.py` 对真实 Run 键做前后快照比较，证明没有泄漏写入。
- `test_library.py` 对 FTS5 与 LIKE 两条查询路径参数化。

### 1.3 问题

| # | 严重度 | 位置 | 问题 | 影响 | 一行修法 |
|---|---|---|---|---|---|
| T1 | **high** | 全部 engines（`bilibili 0 %`, `weibo 0 %`, `x 0 %`, `instagram 0 %`, `ig_api 0 %`, `tiktok 0 %`, `gdl_runner 0 %`, `threads 14.5 %`, `th_api 22 %`, `dy_sign 14.7 %`, `dy_abogus 17.3 %`, `ytdl_runner 36 %`） | 7 个平台引擎在离线套件里**完全没有执行**；唯一覆盖它们的是 `--network` 的 14 条 e2e | 平台改接口后最常改动的代码没有任何离线回归保护；重构 `base.Engine` 子类接口时无法发现 engine 侧破坏 | 为每个 engine 录一份 API JSON fixture（profile 页 + 单帖），用 `responses`/自写 `requests` 适配器回放，至少跑通 `run()` 到 `write_caption/dl.add` |
| T2 | **high** | `core/router.py`（49.7 %，无专门测试） | 7 平台 × 5 种 kind 的 URL 分类矩阵没有一条直接断言；本次临时跑了 56 条，发现 2 条错分：`https://video.weibo.com/show?fid=1034:…` → `weibo/profile ident='show'`（应为 single）；`https://weibo.com/p/1005051234567890/home` → `unknown`（应为 profile） | 错分直接导致任务走错引擎路径或被判“无法识别” | 新增 `tests/test_router.py`，parametrize 一张 ≥60 行的表（含 `extract_urls` 分享文案、尾随标点、无 scheme 裸域名） |
| T3 | **high** | `core/models.py:90-93` `TaskSpec.from_dict`，`gui/main_window.py:964-968` | `TaskOptions(**d)` / `cls(**d)` 对未知键抛 `TypeError`；`_restore_tasks` 捕获后 `continue` → **tasks.json 里的任务被静默丢弃**。实测：`{"options": {"future_option": true}}` → TypeError。场景：升级后再降级、或未来删除某个 option 字段 | 用户重启后任务列表“莫名少了”，没有任何提示；且 `test_scheduler_policy.py::test_to_from_dict_with_and_without_new_fields` 只测了**旧文件缺键**，没测**多键** | `from_dict` 里按 `dataclasses.fields()` 过滤未知键；补一条 `from_dict({… "unknown": 1})` 的测试 |
| T4 | **medium** | `tests/test_chunked_download.py:167-170 tmp_dir()`；`test_gui_tray_filter.py:14`、`test_settings_unattended.py:15`、`test_library_dialog.py:15,60-64` | 自建 `mkdtemp` 不清理：`%LOCALAPPDATA%\Temp\og` 下现存 **≥49 个 `dl_chunk_*` ≈ 840 MB**（每次全量运行新增 7×20 MB），`%TEMP%` 下 36 个 `og_appdata_*`，另有 15 个 `og_libdlg*/og_libwin_dl*` | 磁盘持续增长；也绕过了 conftest 的 `og_tmp`/`fresh_appdata` fixture，隔离逻辑出现两套 | 这四个文件改用 conftest 的 `og_tmp`；至少给 `tmp_dir()` 加 `atexit`/fixture 清理 |
| T5 | **medium** | `test_gui_tray_filter.py`、`test_settings_unattended.py`、`test_library_dialog.py`（`_HardExit` + `os._exit`） | 三个模块在 pytest 进程内导入 PySide6 并在 `pytest_unconfigure` 里 `os._exit`。与 `tests/README.md` 第 40-46 节“GUI 代码绝不进 pytest 进程”的设计自相矛盾；`os._exit` 跳过 atexit —— 不加 coverage 的 `patch = _exit` 本次就会丢失全部覆盖数据，任何在 unconfigure 之后写文件的插件同样会丢 | 两套 GUI 测试范式并存；对工具链有隐藏依赖 | 二选一：要么全部迁到 `gui_scripts/` 子进程模式，要么把这三个模块的 `QApplication` 封装成 conftest 的 session fixture 并在 README 写清为什么不会挂 |
| T6 | **medium** | `Em` 假 Emitter ×4（`test_downloader:84`、`test_chunked_download:146`、`test_speed_limit:29`、`test_dy_scroll:38 FakeEm`），本机 HTTP 服务 ×4，`_HardExit` ×3，`win` fixture ×3，`ts()` ×2，`build_tree/_tree` ×2 | 重复 fixture；`Em` 四个版本接口还不一致（有的没有 `warn`，有的 `log` 参数名叫 `lvl`/`level`） | 改 `Emitter` 签名时要同步 4 处；新用例容易拷错 | 收进 `tests/helpers.py`（或 conftest）：`FakeEmitter`、`range_server()` fixture、`_HardExit` |
| T7 | **medium** | `test_speed_limit.py:123,140,171,181`；`test_downloader.py:134 (dt<8)`；`test_chunked_download.py:300 (dt<60)`；`test_dy_service.py:215 (0.2<dt<4)`；`test_scheduler_policy.py:133,170,192 (sleep 1.3/0.7/0.7)` | 墙钟断言 / 固定 sleep。两次运行都稳，但窗口较窄（`4.0 <= el <= 9.0`、`0.8 <= el <= 2.0`），在 CI 共享机或开着大型下载时会假失败 | 潜在 flaky | 把上限放宽 1.5–2 倍，或改为断言 `RateLimiter` 的内部 sleep 调用量；`scheduler_policy` 的固定 sleep 改用 `wait_for` |
| T8 | **medium** | `test_settings_unattended.py:181` `assert w.tray.isVisible() or True` | 恒真断言（注释写明 offscreen 可能为 False）；应删掉或改成 `w.tray is not None` | 读者误以为托盘可见性被验证了 | 删除该行 |
| T9 | **medium** | `test_gui_tray_filter.py:331-334` | `if "chunks" in TaskOptions.__dataclass_fields__: … else: assert not hasattr(o, "chunks")` 是合并期遗留的条件断言，`else` 分支永不执行 | 死代码 | 只保留 `assert o.chunks == 8` |
| T10 | **medium** | `test_downloader.py:174` | `assert got in (server.data, server.other)`：接受“下到镜像的低画质文件”也算通过，名字叫 *not_spliced* 但并不要求结果是原文件；对比 `test_chunked_download.py:257` 严格要求 `sha == SHA` | 单流路径若把镜像当正主也不会被发现 | 若设计上允许退回镜像，断言日志里有相应提示；否则改为 `== server.data` |
| T11 | **medium** | `test_scheduler.py::test_transient_failure_is_retried_once` | 通过真实 Threads 引擎 + `http://127.0.0.1:9` 死代理制造“临时失败”，耦合了 `threads_engine` 的网络路径与错误文案（`_NO_RETRY` 关键字匹配） | Threads 引擎一改错误文案，“重试一次”测试就会误判 | 加一条 `platform="unknown"` 之外、可控的假 worker（像 `test_library_dialog` 那样 monkeypatch `worker_command`）输出 `{"t":"error","msg":"ConnectionError…"}` |
| T12 | **low** | `test_dy_scroll.py:331`、`test_dy_service.py:53` | 用 pytest 的 `tmp_path`（深路径），与 conftest 第 9-10 行“本机未开长路径，避免 `tmp_path`”的约定不一致 | 目前路径短没出问题 | 改 `og_tmp` |
| T13 | **low** | `test_chunked_download.py:24-25` | 模块导入时 `os.urandom(20 MB)+os.urandom(18 MB)`，即使 `-k` 反选也会执行 | 收集阶段多 38 MB 内存 / 几十 ms | 放进 module-scope fixture |
| T14 | **low** | `tests/README.md:31-39` | 文件表只列了 6 个文件，缺 `test_chunked_download / test_speed_limit / test_scheduler_policy / test_settings_unattended / test_autostart / test_dy_scroll / test_dy_service / test_library / test_library_dialog / test_gui_tray_filter`；README.md:43 “56 个离线测试 + 21 个联网测试”已过期（现为 117 + 21） | 文档失真 | 更新两处计数与表格 |
| T15 | **low** | `pytest.ini` | 没有 `timeout`（无 pytest-timeout），进程内 GUI 模块一旦卡在 Qt 事件就永久挂；也没有 `-p no:cacheprovider`（仓库里生成 `.pytest_cache/`，虽已 ignore） | 本地偶发挂死需手动杀 | `requirements-dev.txt` 加 `pytest-timeout`，`addopts = --timeout=300` |

### 1.4 覆盖率（`coverage run --rcfile … patch = subprocess,_exit`，合并 8 个数据文件；含 worker 子进程与 GUI 脚本子进程）

| 模块 | 语句 | 未覆盖 | 覆盖率 | 备注 |
|---|---|---|---|---|
| `core/models.py` | 58 | 0 | 100 % | |
| `core/autostart.py` | 38 | 2 | 94.7 % | |
| `core/library.py` | 393 | 37 | 90.6 % | |
| `core/settings.py` | 123 | 15 | 87.8 % | `system_proxy()` 的 `http=…;https=…` 解析、损坏 settings.json 分支未测 |
| `core/scheduler.py` | 539 | 69 | 87.2 % | **`cancel()` 只对 QUEUED 任务测过；`_kill_tree` / 运行中 worker 被取消 → CANCELED 的路径从未执行** |
| `core/subscriptions.py` | 114 | 16 | 86.0 % | |
| `core/worker.py` | 51 | 11 | 78.4 % | `resolve_short` 短链分支（网络） |
| `core/updater.py` | 573 | 151 | 73.6 % | 真网络 `check()`、frozen 分支 `_import_test_cmd`（`updater.py:524-525`） |
| `core/events.py` | 58 | 22 | 62.1 % | `Emitter.bytes` 节流、`parse_line` 坏 JSON 分支 |
| `core/router.py` | 149 | 75 | 49.7 % | 见 T2 |
| `__main__.py` | 79 | 52 | 34.2 % | `_cli` 的 `--cookies/--browser/--proxy/--from/--to/--captions/--raw` 解析从未执行 |
| `gui/settings_dialog.py` | 232 | 7 | 97.0 % | |
| `gui/library_dialog.py` | 345 | 34 | 90.1 % | |
| `gui/task_model.py` | 188 | 29 | 84.6 % | |
| `gui/main_window.py` | 822 | 161 | 80.4 % | 右键菜单动作、拖放、剪贴板监视、`closeEvent` 的“还有任务在下载”分支 |
| `gui/subscriptions_dialog.py` | 174 | 44 | 74.7 % | |
| `gui/login_dialog.py` | 215 | 84 | 60.9 % | **WebEngine 登录流程（`LoginBrowser` 真浏览器、保存 cookie）0 行覆盖**，只有 lite 回退路径 |
| `gui/app.py` | 87 | 41 | 52.9 % | `run_gui()` 本体 |
| `gui/update_dialog.py` | 220 | 220 | 0 % | 只有 `--network` 子进程脚本 |
| `engines/base.py` | 462 | 66 | 85.7 % | 416 处理（`base.py:353-355`）、`.part.json` 损坏/总长不符 |
| `engines/dy_service.py` | 567 | 180 | 68.3 % | 真 `--dy-service --spawn` 进程、Qt 事件循环分支 |
| `engines/douyin_engine.py` | 377 | 188 | 50.1 % | 单作品下载、合集 API 分页 |
| `engines/ytdl_runner.py` | 199 | 127 | 36.2 % | |
| `engines/th_api.py` | 238 | 185 | 22.3 % | |
| `engines/dy_abogus.py` | 249 | 206 | 17.3 % | 签名算法无向量测试（源项目 f2 有已知向量可直接搬） |
| `engines/dy_sign.py` | 470 | 401 | 14.7 % | |
| `engines/threads_engine.py` | 256 | 219 | 14.5 % | |
| `engines/bilibili_engine.py` | 668 | 668 | **0 %** | 849 行的最大引擎零覆盖 |
| `engines/weibo_engine.py` | 426 | 426 | **0 %** | |
| `engines/ig_api.py` | 314 | 314 | **0 %** | |
| `engines/x_engine.py` | 274 | 274 | **0 %** | |
| `engines/instagram_engine.py` | 263 | 263 | **0 %** | |
| `engines/gdl_runner.py` | 184 | 184 | **0 %** | |
| `engines/tiktok_engine.py` | 50 | 50 | **0 %** | |
| **合计** | **9467** | **4822** | **49.1 %** | |

### 1.5 重要但没有测试的行为（按风险排序）

1. **调度器取消/杀死运行中的 worker**（`scheduler.py:253-264, 690-698`）：`taskkill /T /F` 是否真的结束 worker 及其 ffmpeg 子进程、`.part` 是否留下、状态是否落到 CANCELED 而非 FAILED/重试——完全没测。这是日常使用最频繁的右键操作之一。
2. **router 分类矩阵**（T2），含 `extract_urls` 对分享文案的提取。
3. **tasks.json 前向兼容**（T3）。
4. **`.part` 损坏场景**：`.part` 比服务器文件更长（416 分支）、`.part.json` 不是合法 JSON、`total` 与服务器 Content-Range 不一致、`.part` 长度 < 分块表声明的 `done`。现有测试只覆盖“正常残留 + Range / 无 Range”。
5. **文案 `.txt` 格式**：`write_caption` 只通过 `library.parse_caption` 的往返被间接验证；没有对“已存在不覆盖”“title == text 时不写标题行”“extra 为空值不写”的直接断言（这些分支恰好在 `base.py:582-592`）。
6. **`date_check`**（`base.py:601-614`）：边界 `day == date_to`、`"00000000"`、长度 ≠ 8、`date_from > date_to` 都没有单测；只有 Douyin 滚动测试间接触到 `-1` 分支。
7. **CLI 参数**：`--cookies`/`--browser`/`--proxy`/`--from`/`--to`/`--captions`/`--raw` → `TaskSpec` 的映射（`__main__.py:22-47`）零覆盖；`--from 2025-01-01`（带横线）会被原样塞进 `date_from` 导致字符串比较错误，无测试拦截。
8. **冻结布局下的 updater**：`_import_test_cmd` 的 `sys.frozen` 分支、`_bundled_paths()` 返回 `[sys._MEIPASS]`、PYZ 内 `get_code` 读版本——测试全在源码布局，frozen 回滚从未自动验证过。
9. **GUI 登录流（完整版）**：`LoginBrowser` 真 WebEngine、cookie 导出到 `%APPDATA%\OmniGrab\cookies\<platform>.txt`、`Settings.cookie_spec("auto")` 读到它——离线零覆盖。
10. **lite 构建的代码路径**只通过 `sys.modules[...] = None` 模拟；没有任何测试对着 `dist-lite\OmniGrab.exe` 跑过（哪怕 `--cli` 一条）。
11. `Settings.load()` 读到损坏 JSON 时静默回到默认（`settings.py:110-111`）——用户设置全丢且无提示，无测试。
12. `events.parse_line` 对半截 JSON / 非 `@@OG` 行的降级、`Emitter.bytes` 的 0.25 s 节流。
13. `system_proxy()` 的 `http=…;https=…` 字符串解析与 `://` 补全。
14. 订阅定时更新在 **真实** `QTimer` 触发下的行为（现在只直接调用 `_auto_update_tick(now)`）。
15. `dy_abogus` 签名算法没有已知答案向量（只有 `__main__` 里的 sm3 自检）。

---

## 2. 构建 / 打包

### 2.1 体积

| | 完整版 | 精简版 |
|---|---|---|
| 文件夹 | 510.6 MB / 2889 文件 | 170.2 MB / 97 文件 |
| zip | 209.7 MB（README 写 210 ✓） | 70.7 MB（README 写 71 ✓） |
| `_internal\PySide6` | 388.4 MB | 48.0 MB |
| `_internal\imageio_ffmpeg` | 83.6 MB | 83.6 MB（占 49 %） |
| `OmniGrab.exe`（含 PYZ） | 12.2 MB | 12.2 MB |
| `.pyc`/`.py` 重复 | 无（`noarchive=False`，全部在 PYZ） | 无 |

完整版最大 15 个文件：

```
194.1 MB  PySide6\Qt6WebEngineCore.dll
 83.6 MB  imageio_ffmpeg\binaries\ffmpeg-win-x86_64-v7.1.exe
 12.2 MB  OmniGrab.exe
 10.0 MB  PySide6\Qt6Core.dll
 10.0 MB  PySide6\resources\icudtl.dat
  9.2 MB  PySide6\Qt6Gui.dll
  8.3 MB  PySide6\QtOpenGL.pyd
  6.6 MB  python312.dll
  6.4 MB  PySide6\Qt6Quick.dll
  6.2 MB  PySide6\Qt6Widgets.dll
  5.5 MB  libcrypto-3-x64.dll       (Qt 的 OpenSSL)
  5.1 MB  PySide6\Qt6Qml.dll
  5.0 MB  libcrypto-3.dll           (Python 的 OpenSSL)
  4.7 MB  PySide6\QtWidgets.pyd
  4.4 MB  PySide6\Qt6Pdf.dll
```

完整版 `PySide6\` 子目录：`qml\` 18.6 MB（2620 文件）、`resources\` 18.0 MB、`plugins\` 7.1 MB（含 `qmltooling` 1.3 MB）、`translations\` 2.5 MB；根下散落 151 个文件 342 MB。精简版 `PySide6\` 只有 6 个 Qt6 DLL + 4 个 pyd + 22 个插件，干净。

### 2.2 发现

| # | 严重度 | 位置 | 问题 | 影响 | 一行修法 |
|---|---|---|---|---|---|
| B1 | **high** | `OmniGrab.spec:40-53 _keep()` | 完整版没有过滤 `qml/`。PyInstaller 收集整个 `PySide6/qml`（2620 文件）后对其中的 QML 插件 DLL 做依赖分析，连带拖进 **107 个与程序无关的 Qt6 DLL（72.9 MB）**：`Qt6Quick3D*`、`Qt63D*`、`Qt6Charts`、`Qt6Graphs`、`Qt6DataVisualization`、`Qt6Multimedia`、`Qt6QuickControls2*`（10 个皮肤）、`Qt6Labs*`、`Qt6Sensors`、`Qt6SerialPort`、`Qt6Scxml`、`Qt6StateMachine`、`Qt6RemoteObjects`、`Qt6Test`、`Qt6TextToSpeech`、`Qt6WebSockets`、`Qt6WebView`、`Qt6Location`、`Qt6Sql` …。`QtWebEngineWidgets` 并不需要 QML 文件（只有 `QtWebEngineQuick` 需要） | 完整版约 **90 MB（18 %）死重**，zip 预计 ~170 MB；2600 多个小文件也拖慢解压与杀软扫描 | `_keep` 中把 `"/qml/" in name` 和 `"qmltooling"` 的过滤改为对两个变体都生效（去掉 `LITE and`），重新打包后用 `tests/gui_scripts` 跑一次完整版登录对话框确认 WebEngine 仍可用 |
| B2 | **medium** | `OmniGrab.spec:43` | 两个变体都删掉 `opengl32sw.dll`（软件 OpenGL）。Chromium（WebEngine）在没有可用 GPU 驱动的环境（远程桌面会话、虚拟机、某些集显驱动损坏）会退回软件渲染，缺少该 DLL 时内置登录浏览器可能黑屏/崩溃 | 完整版在 RDP/VM 下登录功能不可用；精简版无影响（没有 WebEngine） | 完整版保留 `opengl32sw.dll`（约 20 MB），或在 README 已知限制里写明 |
| B3 | **medium** | `requirements.txt`（全部 `>=`）、`build.ps1:18`（`pyinstaller` 无版本） | 没有任何锁定：今天的 venv 是 PySide6 6.12.0 / gallery-dl 1.32.18 / yt-dlp 2026.10.26 / requests 2.34.2 / imageio-ffmpeg 0.7.0 / pyinstaller 6.22.3，下个月重装 venv 会得到不同组合；`requirements-dev.txt` 只钉了 pytest | 构建不可复现；平台改版排障时无法区分“我的代码”与“依赖升级” | 加一份 `requirements.lock`（`pip freeze` 输出），`build.ps1` 用它安装；`requirements-dev.txt` 补 `pyinstaller==6.22.3`、`coverage`、`ruff` |
| B4 | **medium** | `OmniGrab.spec:60-67` `EXE(... version=None)` | exe 没有版本资源；资源管理器“属性→详细信息”为空，也没有 `--version` 参数 | 用户反馈问题时无法确认版本（只能看窗口标题） | 生成 `version_info.txt`（PyInstaller `pyi-grab_version` 格式）并从 `omnigrab.__version__` 填充 |
| B5 | **low** | `OmniGrab.spec:15` | `excludes` 里有 `numpy.tests`，项目不依赖 numpy | 无害的死配置 | 删除 |
| B6 | **low** | 两个变体 `_internal\libcrypto-3.dll`（5.0 MB，Python `_ssl`）+ `libcrypto-3-x64.dll`（5.5 MB，Qt `qopensslbackend`） | 两份 OpenSSL；Qt 侧还同时带了 `qschannelbackend.dll`，Windows 上 Qt 会优先用 Schannel | 10 MB 重复 | 用 `_keep` 丢掉 `libcrypto-3-x64.dll`/`libssl-3-x64.dll`/`qopensslbackend.dll`（Qt 走 Schannel），回归一次 WebEngine 登录 |
| B7 | **low** | 精简版 `plugins\platforminputcontexts\qtvirtualkeyboardplugin.dll` + `Qt6VirtualKeyboard.dll`（0.5 MB） | 虚拟键盘插件对桌面应用无用 | 微量 | `_keep` 加 `"virtualkeyboard"` |
| B8 | **low** | `OmniGrab.spec:48-50` 翻译过滤 | 保留了 `qt_help_*`、`qtlocation_*`、`qtdeclarative_*`、`zh_TW` | 2.5 MB → 可到 ~0.5 MB | 只保留 `qtbase_zh_CN`、`qtwebengine_zh_CN`、`qt_zh_CN` 及 `en` 对应项 |

### 2.3 核对项（通过）

- **隐藏导入**：`collect_submodules("omnigrab")` 覆盖 `dy_service` / `library` / `autostart`；`library.py:18` 顶层 `import sqlite3` 可被静态分析发现 → 两个变体都有 `_sqlite3.pyd` + `sqlite3.dll`（1.5 MB）。
- **FTS5 在冻结包里可用**：两个 dist 的 `sqlite3.dll` 与 venv 基础解释器 `DLLs\sqlite3.dll` **sha256 完全一致**（`8daa45684bf6688f…`，1 583 608 字节），该 DLL 编译选项含 `ENABLE_FTS5`，`CREATE VIRTUAL TABLE … fts5(tokenize='trigram')` 实测成功。由于是同一二进制，无需运行 exe 即可断定。（exe 是无控制台的 PyInstaller 包，没有可直接执行 Python 片段的入口，这是最便宜且可靠的验证方式。）
- **ffmpeg**：两个变体都带 `imageio_ffmpeg\binaries\ffmpeg-win-x86_64-v7.1.exe`（83.6 MB）。
- **lite 丢弃列表 `LITE_DROP`**：实测精简版只剩 `Qt6Core/Gui/Widgets/Network/Svg/VirtualKeyboard` 六个 DLL，`QtWebEngine*`、`Qt6Quick*`、`Qt6Qml*`、`Qt6Positioning`、`Qt6Pdf`、`Qt6OpenGL*`、`Qt6PrintSupport`、`d3dcompiler_47`、`libEGL/libGLESv2`、`qml/`、`qtwebengine_locales` 全部不在 → 过滤正确；`QtNetwork` 保留（GUI 需要）正确。
- **venv 双进程效应**：源码模式下 `worker_command()` 用 `sys.executable` = `venv\Scripts\python.exe`（stub），实测 `sys._base_executable` 指向 `Programs\Python\Python312\python.exe`，即每个 worker = stub + 真解释器两个进程；`_kill_tree` 用 `taskkill /T` 能连带杀掉。冻结包 `worker_command()` 直接用 `OmniGrab.exe --worker`，启动 GUI 后 `Win32_Process` 查无子进程，不存在双进程。
- **`_ensure_stdio()`**：`console=False` 的 exe 以 `--cli` 运行并重定向 stderr 时得到完整 UTF-8 输出（547 字节，含中文错误信息），退出码 1 正确；`--worker` 在模拟 GBK 环境（`PYTHONIOENCODING=gbk`、无 `-X utf8`）下 stdout 仍为合法 UTF-8 的 `@@OG` 行，调度器 `scheduler.py:429` 固定按 UTF-8 解码 → 一致。未发现 `UnicodeEncodeError`。注意：`__main__.py:6` 文档说 `--cli` “在本控制台运行”，但 exe 无控制台，不重定向时输出直接丢失（`_ensure_stdio` 的 `OSError → StringIO` 分支）——是文档问题，不是功能问题。

### 2.4 启动时间（`%APPDATA%` 重定向到空目录，3 次，`Start-Process` + 轮询 `MainWindowTitle`）

| | 1（冷） | 2 | 3 |
|---|---|---|---|
| 完整版 GUI → 标题出现 | 1.08 s | 0.87 s | 0.87 s |
| 精简版 GUI → 标题出现 | 0.88 s | 0.87 s | 0.87 s |
| 完整版 `--cli <无法识别链接>`（含进程启动、bootstrap、import engines、失败退出） | 1.03 s | 1.02 s | 1.03 s |
| 精简版 `--cli` 同上 | 1.03 s | 1.03 s | 1.03 s |
| venv `python -X utf8 -m omnigrab --cli` 同上 | 1.01 s | 1.01 s | 1.01 s |

结论：两版 GUI 冷启动都在 1 s 左右，WebEngine 的 194 MB DLL 不在启动路径上；一个 worker 的固定启动开销约 1.0 s（主要是 Python 解释器 + `bootstrap()` + requests/urllib3 导入），与源码运行持平，`onefile` 改 `onedir` 的决定正确。

---

## 3. 仓库卫生与可维护性

| # | 严重度 | 位置 | 问题 | 影响 | 一行修法 |
|---|---|---|---|---|---|
| R1 | **medium** | 仓库根 `OmniGrab-win64\`（510 MB，解压的旧完整版）、`OmniGrab-win64.zip`（210 MB）、`OmniGrab-win64-lite.zip`（71 MB） | 虽然都被 `.gitignore` 忽略，但仓库在 **OneDrive 同步目录**里，这 790 MB 会被反复上传；`build.ps1:29-31` 把 zip 写回仓库根也是同一原因 | 浪费同步带宽、OneDrive 冲突文件风险 | `build.ps1` 把 zip 输出到 `%LOCALAPPDATA%\Temp\og\` 或仓库外；删除 `OmniGrab-win64\` |
| R2 | **medium** | `README.md:43`、`tests/README.md:31-39` | 测试数量与文件表过期（见 T14） | 文档失真 | 更新 |
| R3 | **medium** | `omnigrab/__init__.py`、`core/__init__.py`、`gui/__init__.py` | 三个文件带 **UTF-8 BOM**（本次 `ast.parse(read_text("utf-8"))` 直接 SyntaxError）；另外 `git ls-files --eol` 显示这三个加 `engines/bilibili_engine.py` 工作区是 CRLF、`requirements.txt` 混合行尾，仓库没有 `.gitattributes`，依赖全局 `core.autocrlf=true` | 任何不处理 BOM 的脚本/工具（简单 `open().read()`、某些 linters 的插件）会炸；换机器 clone 行尾会变 | 去 BOM；加 `.gitattributes`：`* text=auto eol=lf`，`*.ps1 eol=crlf` |
| R4 | **medium** | 无 `LICENSE` 文件 | README 说“整体按 GPL 分发”，但仓库没有 GPL 全文；f2 的 Apache-2.0 也要求随分发附带许可证文本 | 个人使用影响不大，一旦分享 zip 即不合规 | 加 `LICENSE`（GPL-2.0）与 `THIRD_PARTY_NOTICES.md`（f2 Apache-2.0、ffmpeg GPL、PySide6 LGPL） |
| R5 | **medium** | `gui/main_window.py` 1007 行；`engines/bilibili_engine.py` 849 行；`dy_sign.py` 777、`dy_service.py` 769、`updater.py` 767、`scheduler.py` 698 | 两个文件超过 800 行阈值；`main_window.py` 同时承担工具栏、任务表、托盘、订阅定时、库索引、更新检查、持久化七种职责 | 变更冲突面大；80 % 覆盖率下仍有 161 行未测 | 把托盘 + 自动订阅（`main_window.py:356-520`）和持久化（`944-981`）拆成 mixin / 独立模块；bilibili 把“yt-dlp 解析 + 自带下载器合并”拆到 `bili_dl.py` |
| R6 | **low** | ruff（`E,F,B,UP`，忽略 E501）263 条 | 真问题：`engines/x_engine.py:22` 未用 `import time`（F401）；`tests/gui_scripts/update_dialog_*.py:3-4` 未用 `sys`；`tests/test_gui_tray_filter.py:20` 未用 `Qt`；`tests/test_updater.py:40,60` 无占位符 f-string（F541）；13 处 `raise … ` 缺 `from e`（B904，`bilibili_engine.py:298,723,725,765,775,792,794`、`instagram_engine.py:109,112,126,168`、`x_engine.py:310`、`updater.py:542`）—— 丢失原始异常链会让日志里的 traceback 少一半；`gui/task_model.py:82,85` 默认参数 `QModelIndex()`（B008，Qt 惯例，可 noqa）。其余 207 条是 `Optional[X]`→`X | None`（UP045 154 条）、测试里的分号多语句（E702 28 条）等风格项 | 排障信息缺失（B904） | `ruff check --fix`（安全修复 207 条）+ 手工补 `from e`；加 `pyproject.toml [tool.ruff]` 固化规则 |
| R7 | **low** | 日志方式三套并存：worker 侧 `em.log()`（事件协议，正确）；`core/updater.py:50` 用 `logging.getLogger("omnigrab.updater")` 但 GUI 进程从未配置 handler → 这些日志在 GUI 里**全部丢失**；`gdl_runner.py` 把 gallery-dl 的 `logging` 桥接到 `em`（正确）；`__main__._cli` 用 `print(file=sys.stderr)`（CLI 场景正确）；`dy_abogus.py:368-369` 的 `print` 在 `__main__` 守卫内 | updater 在 GUI 里的诊断信息不可见 | `gui/app.py` 里 `logging.basicConfig` 到 `%APPDATA%\OmniGrab\logs\app.log`（或把 updater 的 log 改为回调） |
| R8 | **low** | 版本号 | 只有一处 `omnigrab/__init__.py:1 __version__ = "0.5.0"`，窗口标题与托盘 tooltip 都引用它 ✓；但 exe 版本资源（B4）、`README.md` 的 zip 大小表、zip 文件名都不含版本 | 发布后无法从文件名/属性分辨版本 | zip 命名 `OmniGrab-win64-v0.5.0.zip`，版本资源取 `__version__` |
| R9 | **low** | `.gitignore` | 覆盖了 zip/dist/build/缓存/下载目录；缺 `.coverage*`、`htmlcov/`、`.ruff_cache/`、`*.log`、`*.egg-info/` | 引入 coverage/ruff 后会出现未跟踪文件 | 补上这几行 |
| R10 | **low** | 注释语言 | 代码注释 / docstring 以英文为主（`omnigrab/`：英文注释 273 条 vs 中文 6 条；docstring 英 248 vs 中 25），UI 文案、README、tests/README 为中文，测试断言的也是中文文案。整体一致、分工清楚；少数 gui docstring 中英混排（如 `main_window.py:436,446`） | 可读性可接受 | 约定“代码英文、面向用户中文”写进 CONTRIBUTING |
| R11 | **low** | 类型注解 | core 91 %/92 %，engines 78 %/81 %，gui 60 %/69 %；tests 14 %。没有 mypy/pyright 配置 | 注解不被检查，`Optional` 旧写法 154 处 | 加 `pyright` basic 模式到 dev 依赖；`ruff --fix` 统一为 `X | None` |

核对项（通过）：

- **硬编码路径**：被跟踪文件中搜索 `lvgua` / `C:\Users` / `OneDrive` **零命中**；测试与构建脚本一律用 `%LOCALAPPDATA%`/`Path(__file__)` 推导。
- **循环导入**：`gui → core`、`engines → core` 单向；`core/worker.py:32` 对 `engines` 的导入在函数内；`engines/dy_service.py:62,76`、`gui/main_window.py:453,865` 的反向/可选依赖都是延迟导入 → 无模块级环。
- **编码**：所有文本 I/O 均显式 `"utf-8"`（AST 扫描 `open/read_text/write_text` 无文本模式缺 encoding 的调用；9 个命中全是二进制模式或方法同名误报）；`worker._setup_stdio` + `__main__._ensure_stdio` 在 GBK 环境下验证通过（§2.3）。`run_omnigrab.py`、`__main__.py` 无 `# -*- coding -*-` 声明，Python 3 默认 UTF-8，无问题。
- **README 数值核对**（全部与代码一致）：默认目录 `Downloads\OmniGrab`（`settings.py:68`）；`max_tasks=6`（:69）；平台上限 IG 1 / X 2 / Threads 2 / TikTok 2 / 微博 B站 抖音 3（:13）；`file_workers=4`、`chunks_per_file=4`、总连接 16（`base.py:228,243`）；分块阈值 8 MB（`base.py:227`）；慢节点 12 s / 150 KB/s（`base.py:225-226`）；重试 20→60→180→600（`scheduler.py:53-56`）；重试次数 0–5（`settings_dialog.py:79`）；增量 N=10（`settings.py:82`）、范围 1–500；10 分钟内 3 个同类失败 / 6 h 冷却（`scheduler.py:62-64`）；日志保留 14 天（`scheduler.py:677`）；每天检查一次更新（`updater.py:59`）；阿里/腾讯/中科大镜像（`updater.py:68-74`）；签名服务空闲 10 分钟（`dy_service.py:53`）；订阅间隔 0–168 h（`settings_dialog.py:96`）；Ctrl+L（`main_window.py:156`）；开机自启文案（`settings_dialog`，由 `test_settings_unattended` 断言）；`--captions --from --to`（`__main__.py:34-36`）；两个 zip 的大小。**唯一不符**：`README.md:43` 测试数量。另有一处措辞不精确：`README.md:129` 把 `imageio-ffmpeg` 标为 BSD（包本身是 BSD-2，但它内置的 ffmpeg 7.1 是 GPL 构建），对“整体按 GPL 分发”的结论无影响。

---

## 4. 依赖健康

| 包 | `requirements.txt` | venv 实装 / 打进 dist | 许可证 | 备注 |
|---|---|---|---|---|
| PySide6 | `>=6.10` | 6.12.0（Essentials + Addons + WebEngine 6.12.0.140） | LGPL-3 ✓ README | 6.12 比 6.10 多带了 `Qt6Graphs`、`Quick3DXr` 等（见 B1） |
| gallery-dl | `>=1.32.18` | 1.32.18 | GPL-2.0 ✓ README | 下限 = 当前版本，等于“至少今天这个” |
| yt-dlp | `>=2026.10.26` | 2026.10.26 | Unlicense ✓ README | 同上 |
| requests | `>=2.32` | 2.34.2（urllib3 2.8.0、certifi 2026.10.23） | Apache-2.0（README 未提） | |
| imageio-ffmpeg | `>=0.6` | 0.7.0，ffmpeg 7.1 静态构建 | 包 BSD-2；**ffmpeg 二进制为 GPL** | README 只写 BSD |
| pyinstaller | （`build.ps1` 临时安装） | 6.22.3 + hooks-contrib 2026.9 | GPL（含运行时例外） | 未写进任何 requirements |
| pytest | `==9.2.0` | 9.2.0 | MIT | 唯一钉死的依赖 |
| f2 `a_bogus` 移植 | — | `engines/dy_abogus.py:13-14` 注明来源与 Apache-2.0 ✓ | Apache-2.0 | 缺 LICENSE/NOTICE 文本（R4） |

- 自更新机制让 gallery-dl / yt-dlp 在运行期可被替换（`%APPDATA%\OmniGrab\extractors`），因此这两项的下限只影响“内置版本”，设计合理。
- 没有 `pip-audit`/`safety` 之类的漏洞扫描；对个人使用可接受。

---

## 5. 做得好的地方

1. `conftest.py` 的 APPDATA 重定向 + 自检断言，以及 `test_autostart` 的注册表前后快照，让“测试永不碰真实用户数据”成为可验证的事实而不是口号。
2. 下载器测试用真实本机 HTTP 服务器模拟慢节点、断线、Range 忽略、镜像文件不同、416、sha 不符，分块下载的“绝不拼接不同文件”“分块表精确续传”这些最容易出错的地方都有字节级断言。
3. `Scheduler` 把 `_run`（子进程 I/O）与 `_finish`（策略）分离并注入 `clock`，策略测试 1–2 s 内确定性完成，还能断言用户可见文案。
4. updater 对坏 wheel（路径逃逸、缺 `__init__`、语法错误、sha 错、大小错）与坏记录的回退覆盖完整，`record=False` 等不写副作用的断言细致。
5. `library.py` 对 FTS5/LIKE 双路径参数化，并测试了“FTS 建库 → 无 FTS 打开”的兼容。
6. 打包：`onedir` + `_ensure_stdio` 让无控制台 exe 能复用自身做 worker / 签名服务；lite 过滤列表精确（6 个 Qt DLL）；`qtwebengine_locales` 只保留 zh/en；`collect_submodules("omnigrab")` 保证新模块不会漏打；FTS5 的 `sqlite3.dll` 与开发解释器一致。
7. 代码层面：无硬编码用户路径，无循环导入，所有文本 I/O 显式 UTF-8，core 包类型注解 >90 %，版本号单一来源。
8. 启动性能：两版 GUI ≈ 0.9 s，worker 固定开销 ≈ 1.0 s，与源码运行相当。

---

## 6. Top-10（按“收益 / 成本”排序）

1. **[high] 完整版 `_keep` 对 `qml/` 不过滤，拖进 107 个无关 Qt6 DLL + 2620 个 QML 文件 ≈ 90 MB**（`OmniGrab.spec:51`）。一行改动，zip 预计从 210 MB 降到 ~170 MB。
2. **[high] 7 个平台引擎离线覆盖率 0 %**（bilibili 849 行、weibo、x、instagram、ig_api、tiktok、gdl_runner）。用录制的 API JSON 回放至少跑通每个 `run()`。
3. **[high] `TaskSpec.from_dict` 遇未知键抛 TypeError → `_restore_tasks` 静默丢任务**（`models.py:90-93`、`main_window.py:964-968`）。按 `dataclasses.fields()` 过滤 + 1 条测试。
4. **[high] router 无测试，矩阵实测 56 条有 2 条错分**（`video.weibo.com/show` → profile；`weibo.com/p/<id>/home` → unknown）。新增 `test_router.py` 参数化表。
5. **[medium] 调度器“取消运行中的 worker”路径（`cancel` → `_kill_tree` → CANCELED）零覆盖**；这是最常用的右键操作。用假 worker（`sleep`）加一条测试。
6. **[medium] 依赖完全未锁定**（`requirements.txt` 全 `>=`，pyinstaller 不在任何文件里）。加 `requirements.lock` 并让 `build.ps1` 用它。
7. **[medium] 测试不清理临时目录**（`dl_chunk_*` 已累积 ≈ 840 MB；`%TEMP%\og_appdata_*` 36 个）。四个文件改用 conftest 的 `og_tmp`/`fresh_appdata`。
8. **[medium] 三个 GUI 测试模块在 pytest 进程内导入 Qt 并 `os._exit`**，与 tests/README 的设计矛盾，且会吞掉 atexit 阶段的工具输出（coverage 需 `patch=_exit` 才能拿到数据）。统一到一种模式。
9. **[medium] 仓库根下 790 MB 构建产物（`OmniGrab-win64\` + 两个 zip）躺在 OneDrive 同步目录**；`build.ps1` 继续往这里写。输出改到仓库外。
10. **[medium] 三个 `__init__.py` 带 BOM、无 `.gitattributes`、无 `LICENSE`、README/tests README 的测试计数过期**——一次“卫生提交”可全部解决。

---

### 附：审计产物（均在 `%LOCALAPPDATA%\Temp\og\`）

- `audit_tests\run1.txt`、`run2.txt`：两次 pytest 原始输出（`--durations=15`）
- `audit_tests\ruff.txt`：ruff 263 条明细
- `audit_cov\pytest_cov.txt`、`report.txt`、`coveragerc`：coverage 运行（`--durations=0`）与报告
- `audit_scripts\`：`fts_check.py`（FTS5 + DLL 哈希）、`router_matrix.py`（56 条分类 + tasks.json 兼容探针）、`startup_timing.ps1`（启动计时）、`hints_check.py` / `comment_lang.py`（注解与注释统计）
- `audit_gbk\`：GBK 环境下 `--cli` / `--worker` 的输出字节
- `audit_startup\`：冻结 exe `--cli` 的 stderr 文件

---

## v0.6 状态补记（构建自检与联网探针）

**为什么**：v0.5.1 的 Qt 裁剪（`COMMON_DROP`）把 Qt6WebEngineCore 链接的 Qml / Quick / QuickWidgets / Positioning / PrintSupport
DLL 和 `PySide6.QtPrintSupport` 一起删掉了，PyInstaller 照样“成功”，完整版在运行时却等同于精简版（抖音主页报“精简版”）。
修法是 spec 里按导入表求闭包 + `build.ps1` 核对文件清单，但**文件在不等于能导入**（§2.2 B1 的教训反过来再出现一次）。

**v0.6 做了什么**：

- `OmniGrab.exe --selfcheck`（`omnigrab/__main__.py`，在 `bootstrap()` 之前，不建 QApplication、不起子进程、不碰 `%APPDATA%`，< 1 s 热 / ≈ 3 s 冷）：
  打印一行 JSON `{version, variant, webengine, qt, ffmpeg, gallery_dl, yt_dlp, python}`；`variant` 来自 spec 写进 `_internal\omnigrab_variant.txt` 的标记（源码运行 = `source`）。
  退出码 3 = 完整版但 `import PySide6.QtWebEngineWidgets` 失败（`error` 带异常文本），4 = 没有 ffmpeg，5 = 内核导入失败。
- `build.ps1` 每个变体打完后真的运行一次 `--selfcheck`（`Start-Process -RedirectStandardOutput`，exe 无控制台），退出码非 0、`variant` / `webengine` / `version`
  与正在打的变体不符即 `throw`；原来的 DLL 清单检查保留作为更早、更便宜的一道。
- `pytest --frozen`（`tests/test_frozen_smoke.py`）对 dist-full / dist-lite 跑同样的检查，补上 §1.5 第 10 条“没有任何测试对着 dist-lite 跑过”。
- `pytest --network-dry`（`tests/test_e2e_network.py`）用 `core/probe_urls.py` 的 13 条公开链接走 `--cli --dry-run --max 1`，只断言事件 / 规划路径，
  整组 ≈ 50 s（含 7 个平台的真实解析），可以每天跑；`--network` 仍是真实下载的完整模式（≈ 5 min）。
  首次实测：微博 / 抖音单作品 / Threads / Instagram / X / TikTok 主页都已按 dry-run 只规划不写盘；B站（单作品 + 主页）和 TikTok 单作品（yt-dlp 路径）
  仍会真的下载，`conftest.DRY_RUN_STRICT=False` 暂时放宽，引擎补齐后改 `True`。
- `tests/test_selfcheck.py` 20 条离线单测覆盖上面的判定；离线套件 488 → 508 个用例。
