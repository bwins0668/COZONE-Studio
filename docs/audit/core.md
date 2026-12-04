# OmniGrab 核心层代码审计（correctness / concurrency / robustness）

- 版本：git main @ 2cbd5b0（v0.5.0）
- 范围：`omnigrab/core/*`、`omnigrab/engines/base.py`、`omnigrab/engines/dy_service.py`、`omnigrab/__main__.py`（GUI 仅看与核心交接的几处：`gui/main_window.py` 的保存/恢复/退出）
- 方式：通读全部文件、追踪 GUI 线程 ↔ 调度线程 ↔ 事件读取线程 ↔ worker 子进程 ↔ dy-service 进程之间的流程；对 5 个可疑点用小脚本复现（脚本位于 `%LOCALAPPDATA%\Temp\og\audit_core\`，APPDATA 已重定向，未触碰真实 `%APPDATA%\OmniGrab`）。
- 只报告错误、脆弱或有风险的点，不做风格建议。严重度：critical / high / medium / low。

---

## 一、问题清单

### A. 调度器 `core/scheduler.py`

#### A1. 【high】退出时 tasks.json 把"正在下载"的任务存成 done/failed，重启后不再排队
- 位置：`scheduler.py:333-338`（`shutdown`）、`scheduler.py:487-504`（`_finish`）、`scheduler.py:189-190`（`from_dict` 只把 RUNNING 转回 QUEUED）、`gui/main_window.py:448-449`（`sched.shutdown()` 后立刻 `_save_tasks(force=True)`）、`gui/main_window.py:996`（对话框承诺"下次启动会重新排队"）。
- 现象：`shutdown()` 只是 `taskkill` 子进程，不标记任务。`_run` 线程读到管道 EOF 后照常进入 `_finish`：worker 没来得及发 `error`，于是 `errors == []`——若已有文件下载成功则状态变 **DONE**（"完成：新下载 N"），否则变 **FAILED**（"没有找到可下载的内容"）。GUI 线程紧接着快照时读到的就是这个终态，重启后不会重新排队，一个几百个作品的主页任务就此静默丢失。
- 复现：`audit_core/t1_shutdown.py`——假 worker 发 1 个 `file ok` 后 sleep；`shutdown()` 后立刻 `snapshot()` 得到 `done`，`TaskState.from_dict` 还原也是 `done`。
- 修复：`shutdown()` 里对所有 RUNNING 任务置一个 `interrupted` 标记（或直接把状态保持为 RUNNING、禁止 `_finish` 改状态），`_finish` 看到 `self._stop` 时不改状态、不写日志；或在 `_shutdown` 中先快照再 kill。

#### A2. 【high】调度主循环没有异常保护；`Settings.load` 不校验类型，一条坏设置就让所有任务永久"排队中"
- 位置：`scheduler.py:356-392`（`_loop` 无 try/except）、`scheduler.py:372`（`len(running) >= max_tasks`）、`scheduler.py:384`（`int(limits.get(p, 2))`）、`settings.py:120-123`（`setattr(s, k, v)` 原样接受 JSON 里的任何类型）。
- 现象：settings.json 被手工编辑/其他工具写成 `"max_tasks": "6"` 或 `"limits": {"instagram": "x"}`，`Settings.load` 原样接受；调度线程第一次迭代抛 `TypeError`/`ValueError` 后**线程退出**，之后所有新任务永远 QUEUED、无任何提示。`get_limits()`/`get_window()` 由 GUI 注入，任何异常同样会杀死线程。
- 复现：`audit_core/t2_badsettings.py`——`scheduler` 线程 1.5 s 后不在 `threading.enumerate()` 中，任务状态 `queued`、message 为空。
- 修复：`_loop` 的循环体包进 `try/except Exception: log + continue`；`Settings.load` 对数值/字典字段做类型归一（`int()`、非 dict 则回落默认）。

#### A3. 【medium】`cancel()` 与 `Popen` 之间的窗口：取消被忽略，worker 跑到结束
- 位置：`scheduler.py:253-264`（`cancel`）、`scheduler.py:386-390`（`_loop` 先置 RUNNING 再起线程）、`scheduler.py:423`（`st.proc` 在 Popen 返回后才赋值）。
- 现象：任务刚被 `_loop` 置为 RUNNING、`_run` 线程还在 `Popen`（frozen 下冷启动 1-3 s）时用户点取消：`st.status != QUEUED` 不改状态，`st.proc is None` 不 kill。worker 完整跑完整个主页下载后 `_finish` 才把状态翻成"已取消"。
- 修复：`_run` 在 `Popen` 返回后检查 `if st.canceled: _kill_tree(st.proc)`；`cancel()` 对 RUNNING 也立即显示"取消中"。

#### A4. 【medium】重试分类靠中文关键字；英文永久性错误被重试，并把"3 条死链"误判成"平台改版"触发自动更新
- 位置：`scheduler.py:59`（`_NO_RETRY` 仅中文）、`scheduler.py:509`（`permanent`）、`scheduler.py:111-118`（`error_class` 把 URL/数字归一）、`scheduler.py:542-569`（`_platform_failure`）。
- 现象：worker 抛出的是 `f"{type(e).__name__}: {e}"`，gallery-dl / yt-dlp / requests 的错误是英文："HTTPError: 404 Client Error: Not Found for url: …"、"This account does not exist"、"Private video"、"Video unavailable" 均不在 `_NO_RETRY` → 按瞬时错误重试（浪费 20+60 s）。更糟：`error_class` 把 3 个不同用户的 404 归为同一类（复现：`t4_misc.py` 输出 `error_class same for 3 different dead links: 1`），用户一次粘贴 3 个失效链接即触发一次 PyPI 下载 + 全部重排 + "平台多次失败"托盘通知。
- 修复：`_NO_RETRY` 增加英文/HTTP 码模式（`404`, `410`, `not found`, `does not exist`, `private`, `unavailable`, `removed`）；`_platform_failure` 对 4xx 类错误不计入。

#### A5. 【low】`_RATE_429` 会命中 URL 路径里的 429 → 整个平台冷却 120 s
- 位置：`scheduler.py:78-83`。
- 现象：`(?<![\d.])429(?![\d.])` 对 "…/status/429" 或 "…/u/429/" 返回 True（复现见 `t4_misc.py`），一个无关错误就让该平台所有排队任务停 2 分钟。
- 修复：先用 `_ERR_URL` 把 URL 去掉再匹配，或只匹配 `HTTP 429` / `status 429` / `Error 429` 形式。

#### A6. 【medium】worker 不感知父进程死亡，GUI 退出/崩溃后"幽灵下载"继续
- 位置：`events.py:34-41`（`Emitter._send` 吞掉所有异常，含 BrokenPipe）、`scheduler.py:357-360`（`shutdown()` 后 `_loop` 仍可能在同一次迭代里再起一个 worker）、`scheduler.py:333-338`（无 Job Object，子进程不随父进程消亡）。
- 现象：GUI 崩溃 / 被任务管理器结束 / `shutdown` 竞态刚起的新 worker，都会留下仍在写盘的 worker 进程（以及它可能拉起的进程内 QtWebEngine），stdout 写失败被静默吞掉，直到任务自然结束。用户看不到、也无法取消。
- 修复：`Emitter._send` 捕获 `OSError`（EPIPE/EINVAL）后 `os._exit(3)`；或 GUI 侧用 Windows Job Object（`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`）把 worker 挂进去；`_loop` 起线程前再检查 `self._stop`。

#### A7. 【low】冷却/时段门控文案每 0.5 s 变化 → 对每个排队任务刷 `on_change`，tasks.json 每 3 s 重写
- 位置：`scheduler.py:378-383`、`gui/main_window.py:756`（任何 `on_change` 都 `_tasks_dirty = True`）。
- 现象：`cooldown_text` 含剩余秒数，每次循环都不同，于是 N 个排队任务每 0.5 s 各触发一次 GUI upsert，并让 tasks.json 持续重写。冷却期越长、队列越大越明显。
- 修复：门控文案按 10 s 粒度取整，或把门控文案与任务 message 分离（只在状态栏显示）。

#### A8. 【low】`snapshot()[-300:]` 按插入顺序截断，最早加入但仍在排队的任务会先被丢
- 位置：`gui/main_window.py:31, 950`。
- 修复：先保留所有 active 任务，再用剩余额度装已结束的。

### B. 持久化 `settings.py` / `main_window._save_tasks` / `models.py`

#### B1. 【medium】tasks.json 与 settings.json 非原子写入，崩溃/断电即整文件丢失
- 位置：`gui/main_window.py:951`（`tasks_file().write_text(...)`）、`settings.py:129-131`（`Settings.save`）。
- 现象：`write_text` 先截断再写，中途崩溃/掉电留下半截 JSON；`_restore_tasks` 与 `Settings.load` 都 `except Exception: pass` → 整个任务列表或全部设置（含 cookie 模式、下载目录、限速、时段）静默回到默认。`subscriptions.py:96-98`、`updater._write_record`、`dy_service._write_json_atomic` 都已正确用 tmp + `os.replace`，这两处是遗漏。
- 修复：同样改为 `tmp.write_text(...); os.replace(tmp, f)`。

#### B2. 【medium】`TaskSpec.from_dict` 对未知字段抛 TypeError → 整条任务被静默丢弃（向前/向后兼容）
- 位置：`models.py:85-89`（`TaskOptions(**(d.get("options") or {}))`、`cls(**d)`）、`gui/main_window.py:964-967`（`except Exception: continue`）。
- 现象：用新版本写出的 tasks.json（多了一个 option 字段）被旧版本读，或将来重命名/删除某个字段，`from_dict` 抛 `TypeError`（复现见 `t4_misc.py`），该任务直接消失。`Subscription.from_dict` 已经按 `fields()` 过滤，`TaskSpec` 没有。
- 修复：与 `Subscription.from_dict` 一致，按 `dataclasses.fields` 过滤未知键。

### C. 下载器 `engines/base.py`

#### C1. 【high】分段下载的 `.part.json` 可能"超前"于磁盘数据：被 kill 后续传留下零洞，文件过校验但内容损坏
- 位置：`base.py:483-498`（`open(part, "r+b")` 默认 8 KiB 缓冲；`f.write(block)` → `c[2] += len(block)` → `cmap.save(side)`，中间没有 `f.flush()`）、`base.py:183-195`（`save` 用 `os.replace` 落盘）、`base.py:311-317`（最终只校验 `have == expected`）。
- 现象：`iter_content` 并不保证每块都是 256 KiB（末块、`block[:room]` 截断、底层 socket 分包都会更小），小于缓冲区的写入停留在 Python 用户态缓冲；此时 `cmap.save` 已把 `done` 写进 `.part.json`。随后用户点取消（`taskkill /F`）或 worker 崩溃，缓冲丢失但 json 已落盘。下次续传 `_ChunkMap.load` 校验通过（大小一致），从 json 记录的位置继续，文件中留下最多 8 KiB 的全零空洞；`fetch` 的大小校验通过 → `os.replace(part, path)` → **一个"下载完成"的损坏视频**。单流路径（`ab`）不受影响，因为续传位置来自 `stat().st_size`。
- 复现：`audit_core/t3_buffer.py`——`r+b` 写 4096 字节后另一句柄读到 0 字节。
- 修复：`cmap.save(side)` 前 `f.flush()`（或 `open(..., buffering=0)`）；更稳妥是 save 时只记录已 flush 的位置。

#### C2. 【medium】跨进程续传会拼接来源不明的 `.part`，没有任何大小/ETag 校验
- 位置：`base.py:346-350`（`have = part.stat().st_size`，`Range: bytes=have-`）、`base.py:359-373`（仅当 `state["expected"]` 已知才拒绝拼接；新进程里 `expected is None`）。
- 现象：上一轮任务中 `.part` 来自备用地址/低画质镜像（同一进程内 `_Mismatch`/`expected` 能防，但 `.part` 留下了），下一次重试是新进程，`state` 全空 → 对主地址发 `Range` 从 `have` 继续 → 服务器 206 → 高画质前半 + 低画质后半，大小等于主地址总长 → 校验通过 → 损坏文件。
- 修复：单流下载也写一个 sidecar（期望总长 + URL 哈希/ETag），续传时校验；或续传请求带 `If-Range`（需记录 ETag/Last-Modified），不匹配回 200 时自动重下。

#### C3. 【low】`safe_name` 不处理 Windows 保留名；`nul` 已确认会让任务永久失败且反复重试
- 位置：`base.py:44-49`、`base.py:52-55`。
- 现象：作者名/ID 为 `nul`、`con`、`com1` 等时，`mkdir` "成功"但写文件 `Errno 2`（复现：`t4_misc.py`，Win11 对 `con/aux/COM1` 已放宽，`nul` 仍失败；Win10 全部失败）。错误文本不在 `_NO_RETRY`，还会被当作瞬时错误重试并计入平台失败统计。
- 修复：保留名加 `_` 后缀（`^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?$`）。

#### C4. 【low】长路径：没有 `\\?\` 处理
- 位置：`base.py:52-55`、各引擎文件名拼接（作者 60 字 + 文件名 80 字 + `.part.json`）。
- 现象：下载目录较深时总长超过 260 → `open(part)` 抛 `OSError`；`tests/conftest.py:9-10` 已经注明本机关闭了长路径支持。
- 修复：`out_dir` 规范化为 `\\?\` 形式，或把作者名/文件名的上限按剩余预算动态收缩。

#### C5. 【low】`os.replace(part, path)` 失败后的末次清理会删掉已完整下载的 `.part`
- 位置：`base.py:317`、`base.py:334`。
- 现象：目标文件被预览器/杀软占用时 `os.replace` 抛 `PermissionError`，`fetch` 把它当普通错误轮转重试；耗尽后 `_unlink(side, part)` 把完整的 `.part` 删掉，整文件白下。
- 修复：`os.replace` 的 `PermissionError` 单独重试几次，仍失败时保留 `.part` 并报错。

### D. 更新器 `core/updater.py`

#### D1. 【medium-high】手动更新与自动更新可以并发执行，`apply_updates` 整体无互斥
- 位置：`updater.py:604-675`（`_lock` 只包住 `_latest_cache` 读和 record 写）、`updater.py:470, 490`（`_download` 以 `"wb"` 写同一个 `tmp/<filename>`，失败时 `dest.unlink()`）、`updater.py:497-499`（`_unpack` 先 `rmtree(target)`）、`updater.py:662`（失败回滚 `rmtree(target)`）、`scheduler.py:587-595`（`_updating` 只防调度器自身的并发）、`gui/update_dialog.py:36`（QThread 直接调 `apply_updates`）。
- 现象：用户在更新对话框点"更新"的同时调度器因平台失败触发 `_auto_update_and_requeue`（或两个触发在数秒内先后进入）：两条线程往同一个 wheel 路径写 → sha 校验失败 → 一方 `dest.unlink()` 删掉另一方正在读的文件；一方 `_unpack` 时 `rmtree(target)` 把另一方正在 `compileall`/import-test 的目录删掉；更坏的是一方失败回滚 `rmtree(target)` 时另一方可能刚把同一 `target` 写进 current.json → 记录指向不存在的目录，下次启动 `_mark_bad` 回落内置版。
- 修复：模块级 `_apply_lock = threading.Lock()`，`apply_updates` 开头 `if not _apply_lock.acquire(blocking=False): return {"error": "另一个更新正在进行"}`；GUI/调度器据此提示。

#### D2. 【low-medium】`restore_bundled` / `_prune` 删除正在被 worker 懒加载的目录，运行中的任务会中途失败（文档声称相反）
- 位置：`updater.py:597-601`、`updater.py:694-708`（docstring："a worker still running from them keeps working"）。
- 现象：gallery-dl 的 extractor 模块、yt-dlp 的具体 extractor 都是按需 `import`。worker 启动时只导入了顶层包，`restore_bundled` 把目录整个删掉后，worker 下一次 `extractor.find()` 触发的子模块导入抛 `ModuleNotFoundError`。连续两次更新也会让更老的那个目录被 `_prune`。
- 修复：有 RUNNING 任务时推迟删除（把待删目录记在 record 里，下次启动再清），或 `_prune` 时跳过被进程占用的目录（可在 worker 启动时在目录内 `open` 一个标记文件作占用信号）。

#### D3. 【low】`_fetch_metadata` 最坏 4 源 × 2 × 10 s = 80 s 阻塞；在自动更新路径里会让受害任务多等 1 分钟以上。仅提示。

### E. 库索引 `core/library.py`

#### E1. 【low-medium】全量扫描持有未提交写事务跨 200 个文件，并发的 `AsyncIndexer` 写入可能撞上 10 s busy 超时后被静默丢弃
- 位置：`library.py:418-427`（`add_file(commit=False)`，每 200 个才 commit）、`library.py:330-365`（`_wlock` 只在每个文件内部持有，事务跨文件打开）、`library.py:570-587`（`AsyncIndexer` 把异常计数后丢弃该文件）。
- 现象：扫描线程（LibraryDialog 的 QThread）对自己的连接做了 INSERT 但未 commit，期间 `_wlock` 已释放；索引线程拿到 `_wlock` 后用自己的连接写 → SQLite 单写者 → 等 `timeout=10`。扫描每批之间还要读 200 个 caption/stat，网络盘或慢盘超过 10 s 时索引线程抛 `database is locked` → `errors += 1`，文件不再索引（也没有重试）。
- 修复：扫描批次期间持续持有 `_wlock`（让索引线程等锁而不是等 SQLite），或扫描线程逐文件 commit。

#### E2. 【low】已有 `items_fts` 的库被无 FTS5 的 SQLite 打开时，触发器让所有 INSERT 失败
- 位置：`library.py:274-283`（只把 `self.fts = False`，触发器 `items_ai/ad/au` 仍在）。
- 现象：读能回落 LIKE，写会报 `no such module: fts5`，索引完全失效。当前打包的 Python 自带 FTS5，风险低。
- 修复：检测到不可用时 `DROP TRIGGER` 三个触发器（下次有 FTS5 时再 rebuild）。

#### E3. 【low】`Library.close()` 只关当前线程的连接；索引线程、扫描 QThread 的连接到进程结束才释放。GUI 进程里可接受，仅提示。

### F. 抖音签名服务 `engines/dy_service.py`

#### F1. 【low】空闲退出与新请求的竞态：`_serve_conn` 在 `_cleanup` 清空队列之后才 `put`，`r.done.wait()` 无超时
- 位置：`dy_service.py:344-346`、`dy_service.py:294-300`、`dy_service.py:388-390`。
- 现象：`_tick` 判定 idle → `stop()` → `_cleanup` 清空队列；同时一个刚 `ping` 成功的客户端把 `open` 放进队列 → 永远没人消费，连接线程卡在 `done.wait()`。目前靠进程退出关闭 socket 让客户端收到 EOF 后重连自救（Qt 正常退出的前提下）。
- 修复：`_q.put` 后 `if not self._alive: 直接回 ServiceExiting`；`done.wait(timeout)`。

#### F2. 【low】`ping` 不刷新 `_last`：客户端 ping 成功后到首个 `open` 之间服务可能恰好 idle 退出
- 位置：`dy_service.py:339-343`（ping 在连接线程直接回答）、`dy_service.py:380`。
- 现象：`ensure_service` 用 ping 判活，紧接着 `open` 却被 `ServiceExiting`/EOF 拒绝 → 走 `_call` 的一次重连 → 重新冷启动 Chromium（12-25 s）。逻辑上正确，只是浪费。
- 修复：ping 也更新 `_last`。

#### F3. 【low】`stop_service` 超时即删 state 文件，让一个还在忙的服务变成孤儿 Chromium
- 位置：`dy_service.py:757-765`、`dy_service.py:445-449`（GUI 退出先 kill worker，但浏览器里的 `list_begin`/`open` 嵌套事件循环仍在跑）。
- 现象：`shutdown` 请求排在正在执行的浏览器操作之后，5 s 等不到回复就走 `except OSError` 删掉 json；服务本身继续活到 idle（默认 600 s），期间下一次启动的 GUI 会再拉起第二个服务。
- 修复：超时时不删文件，改为 `taskkill /PID <st.pid>`（pid 在 state 里）或只在 ping 也失败时才删。

#### F4. 【low】`_serve_conn` 的 socket `settimeout(None)`：连上不发数据的客户端会让线程永驻。仅提示。

### G. 时间 / 时区

#### G1. 【low-medium】`date_from/date_to` 的"同一天"在各平台含义不同
- 位置：`base.py:601-614`（纯字符串比较）；引擎：`instagram_engine.py:56`、`threads_engine.py:33`、`x_engine.py:102-117`、`gdl_runner.py:74-81` 用 **UTC**；`bilibili_engine.py:357`、`douyin_engine.py:125` 用 **本地时区**；`weibo_engine.py:71` 用 **UTC+8**。
- 现象：同一时刻发的帖子，Instagram 记作 20240101、抖音记作 20240102（中国用户本地 02:00）；用户填 `20240101` 过滤时跨平台结果不一致；库索引里的 `date` 也随之不一致（文件名 stem 来自同一函数）。
- 修复：统一一种（建议本地时区，与"发布时间"显示一致），在 `base.py` 提供 `day_of(ts)` 供所有引擎调用。

#### G2. 【low】下载时段用本地时间 `time.localtime`，夏令时切换日时段会多/少 1 小时；中国无夏令时，仅提示。`parse_hhmm("25:70")` 容错为 70 分钟而非报错，GUI 输入控件已限制，仅提示。

### H. 其他 / frozen 与源码差异

#### H1. 【low】`autostart.command()` 源码运行时写入 `"<python>" -m omnigrab --tray`，Run 键启动的 cwd 是 System32 → `No module named omnigrab`
- 位置：`autostart.py:26-29`。
- 修复：源码模式写成 `"<python>" "<root>\run_omnigrab.py" --tray`。frozen 下无此问题。

#### H2. 【low】`system_proxy()` 对 `ProxyServer="socks=127.0.0.1:1080"` 会拼出 `http://127.0.0.1:1080`
- 位置：`settings.py:146-156`。
- 修复：键名为 `socks` 时拼 `socks5h://`。

#### H3. 【low · 未复现】worker 进程内回退使用 `DyBrowser` 后 Qt 析构可能卡死 → 调度器 `for raw in stdout` 永不结束
- 位置：`__main__.py:109-114`（`--worker` 正常 `return 0` → `sys.exit`，没有 `os._exit`）；`tests/gui_scripts/_env.py:9-11` 说明项目已知"导入 QtWebEngine 后 Qt 析构会挂"。
- 复现尝试：`audit_core/t5_qt_exit.py` 创建并关闭 `DyBrowser` 后 `sys.exit(0)`，offscreen 下 1 s 正常退出，**未复现**。但真实任务中加载过 douyin.com 页面、存在 QtWebEngineProcess 子进程，析构路径更长。
- 建议：`--worker` 分支 `em.done()` 之后 `sys.stdout.flush(); os._exit(0)`，成本为零且彻底消除此类挂起导致任务永久"下载中"。

#### H4. 【low】`_track_bytes` 把续传起点 `have` 计入流量；`bytes_done`/速度显示偶有跳变。仅提示。

---

## 二、值得保留的做法（positives）

1. **worker ↔ 调度器协议**：stderr 合并进 stdout、逐行 `@@OG ` JSON、非协议行当日志、`PYTHONUNBUFFERED=1`、单线程顺序读管道——不会出现 stdout/stderr 双管道死锁，第三方库的任何输出都不会破坏协议（`events.py`、`scheduler.py:423-477`）。
2. **更新器的防御链**：sha256 + 大小校验、zip-slip 路径检查、`compileall` 语法验证、独立进程 import-test、原子写 record、保留 previous、`_GuardedLoader` 执行失败时进程内回落并标记 bad、`bootstrap()` 永不抛出（`updater.py:142-240, 455-511, 604-675`）。测试覆盖充分（`test_updater.py`）。
3. **分段下载内部的一致性保护**：`_ChunkMap.load` 对 `.part` 大小与每段区间做校验、`_NoRange` 回退单流、`_Mismatch` 拒绝镜像拼接、`REQUEST_MAX` 分子请求规避 CDN 限速（`base.py:163-175, 418-529`），且有基于本地 HTTP 服务器的真实测试。
4. **dy_service 的进程边界**：`ping` 不进队列保证忙时可探活、token、`--spawn` 两级分离让 `taskkill /T` 杀 worker 不会连带服务、state 文件删除前校验 pid、客户端一次性重连逻辑、idle 退出（`dy_service.py:321-357, 519-528, 654-673`）。
5. **库索引隔离**：只有 GUI 进程写 `library.db`、每线程独立连接 + WAL + 写锁、FTS5 不可用时自动回落 LIKE、`on_file` 钩子任何异常都不影响任务（`library.py:244-292`、`scheduler.py:456-460`）；`tests/conftest.py` 强制重定向 APPDATA 并断言绝不触碰真实目录。

---

## 三、Top 10（按"影响 × 触发概率"排序）

| # | 严重度 | 问题 | 位置 |
|---|---|---|---|
| 1 | high | 退出时正在下载的任务被存成 done/failed，重启不再排队（与对话框承诺相反） | `scheduler.py:333-338, 487-504`；`main_window.py:448-449` |
| 2 | high | `_loop` 无异常保护 + `Settings.load` 不校验类型 → 一条坏设置让调度线程死亡、所有任务永久排队且无提示 | `scheduler.py:356-392`；`settings.py:120-123` |
| 3 | high | 分段下载 `.part.json` 可超前于缓冲区里的数据，kill 后续传留零洞，文件过校验但损坏 | `base.py:483-498` |
| 4 | medium-high | 手动更新与自动更新无互斥：同名 wheel 互相覆盖/删除、`rmtree(target)` 互相拆台、record 可指向被回滚删除的目录 | `updater.py:604-675`；`update_dialog.py:36` |
| 5 | medium | worker 不感知父进程死亡（Emitter 吞 BrokenPipe、无 Job Object）；`shutdown()` 后 `_loop` 还可能再起一个 worker → 幽灵下载 | `events.py:34-41`；`scheduler.py:357-360` |
| 6 | medium | tasks.json / settings.json 非原子写入，崩溃或掉电后全部任务/设置静默丢失 | `main_window.py:951`；`settings.py:129-131` |
| 7 | medium | 重试分类只有中文关键字：英文 404/不存在/私密被重试；3 条死链被 `error_class` 归为同类触发无谓的 PyPI 更新与"平台改版"通知；`429` 正则误命中 URL | `scheduler.py:59, 78-83, 509, 542-569` |
| 8 | medium | 跨进程续传拼接来源不明的 `.part`（不同画质/镜像），无大小或 ETag 校验 | `base.py:346-373` |
| 9 | medium | `cancel()` 落在 `Popen` 返回之前时被忽略，worker 跑完整个任务才显示"已取消" | `scheduler.py:253-264, 423` |
| 10 | medium | `TaskSpec.from_dict` 对未知字段抛 TypeError → 版本回退/字段变更时整条任务被静默丢弃 | `models.py:85-89`；`main_window.py:964-967` |

次级（建议一并处理）：D2 `restore_bundled` 删除正在被懒加载的目录；E1 扫描事务与索引线程的 `database is locked`；G1 各平台日期时区不一致；C3 Windows 保留名；F3 `stop_service` 超时删 state 文件留下孤儿 Chromium；H3 `--worker` 结尾加 `os._exit(0)` 作为保险。

---

## 四、复现脚本

目录：`%LOCALAPPDATA%\Temp\og\audit_core\`（运行时 `APPDATA` 指向该目录下 `appdata\`，`PYTHONPATH` 为项目根）

| 脚本 | 验证的问题 | 关键输出 |
|---|---|---|
| `t1_shutdown.py` + `fake_worker.py` | A1 | `snapshot right after shutdown(): done` / `restored as: done` |
| `t2_badsettings.py` | A2 | `scheduler thread alive: False \| task status: queued` |
| `t3_buffer.py` | C1 | `bytes visible to another handle / after a kill: 0 of 4096` |
| `t4_misc.py` | C3 / B2 / A5 / A4 | `nul` 写入失败；`TypeError ... 'future_opt'`；`is_rate_limited(...): True`；`error_class same for 3 different dead links: 1` |
| `t5_qt_exit.py` | H3（未复现） | `rc=0 elapsed=1s` |
