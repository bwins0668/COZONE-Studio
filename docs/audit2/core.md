# OmniGrab 核心层第二轮审计（v0.6 / v0.7 新增代码）— core + engines

- 版本：git `b3efd28`（v0.7.0），只读快照 `%LOCALAPPDATA%\Temp\og\audit-head`
- 范围：`core/scheduler.py`（PAUSED / priority·order / interrupted / `_finish` / shutdown 重排队）、`core/health.py` + `core/probe_urls.py`、`core/subscriptions.py`（fail_streak / backoff）、`core/settings.py`（proxy_policy / proxy_custom / normalize_proxy_url / archive_* / load 归一化）、`core/cookies.py`、`core/cleanup.py`、`core/diagnostics.py`、`core/library.py`（新索引 / keyset 分页 / revision cache / usage / `_SKIP_SUFFIXES` / 迁移）、`engines/common.py download_dash`、`engines/gdl_runner.py` 原生下载路径、`engines/base.py` dry-run 与放宽的 ETag 校验。GUI 只追了调用链（`gui/main_window.py`、`gui/maintenance_dialog.py`、`gui/health_dialog.py`、`gui/cookie_dialog.py`，只读）。
- 方式：通读全部文件，追 GUI → 调度线程 → worker 的流程；对 8 个可疑点写了探针脚本（`%LOCALAPPDATA%\Temp\og\audit1\probe1_diag.py … probe8_library.py`，APPDATA 重定向到 `audit1\appdata`，未触碰真实 `%APPDATA%\OmniGrab`，无登录、无真实浏览器 Cookie）。标注「探针」的结论来自脚本输出，标注「代码」的结论来自逐行阅读，未能坐实的写明 **疑似**。
- 对照：`docs/audit/*.md`（v0.5 审计，14 条 severe 已修）与 `docs/soak/2026-11-01-soak.md`（F1–F4/F6/F9 已修；F5/F7/F8/F10/F11 见第四节）。
- 严重度：严重 / 高 / 中 / 低 / 信息。只报错误、脆弱或有风险的点。

---

## 一、问题清单

| 编号 | 严重度 | 位置 | 问题 | 影响 | 建议修法 |
|---|---|---|---|---|---|
| A1 | **高** | `core/scheduler.py:862-871`（`_finish` 暂停分支）、`:494-505`（`resume`）、`:668-683`（`_requeue`）、`:443-468`（`cancel` / `retry`） | 「暂停→继续」与「取消→重试」都不设置 `interrupted`，被 kill 的首轮全量主页任务重跑时仍带 `stop_on_existing=N`，增量判停在刚下过的作品处停下 | 与 soak F1 同类的永久缺口：用户暂停一个 15 万条的首轮任务再继续，几秒后「完成」，其余内容永远不补，不写 `.og_incomplete`（探针 probe2） | `_finish` 暂停分支与 `st.canceled` 分支在 `st.ok > 0` 时调用 `mark_interrupted()` 的"只置标记"版本（不清计数）；或 `_requeue` 在 `st.ok > 0` 且上一次状态非 DONE 时置 `interrupted=True` |
| D1 | **高** | `core/diagnostics.py:113-130`（`redact_settings.walk`）、`:407-418`（`build_bundle` 的 scrub 对）、`:412-413` | `proxy_custom` 是 `{platform: url}` 字典，递归时 key 变成平台名，不再匹配 `proxy` 正则 → `user:pass@` 原样进 `settings.json`；`_Scrubber` 也只认 `settings["proxy"]`，自定义代理凭据在任务日志 / health.json 里不做替换 | 诊断包明文含代理账号密码，而对话框与 README 承诺"代理凭据不进包"（探针 probe1：`LEAK`，zip 全文可搜到密码） | `walk` 把 `in_proxy = in_proxy or _PROXY_KEY_RE.search(key)` 向下传递，字典内字符串一律 `redact_proxy`；`build_bundle` 把 `proxy_custom` 每个含 `@` 的值加入 `pairs` |
| K1 | 中 | `core/cookies.py:165-169`（`parse_netscape` expiry）、`:97-105`（`expiry_text`）、`:231-240` | expiry 不做范围校验：毫秒级或任何超过 `time.localtime` 上限的值被当成"数万年后" → 状态 `ok`，而 `expiry_text()/detail()/to_dict()` 抛 `OSError [Errno 22]` | 一个毫秒时间戳的 cookies.txt（已过期）显示"正常"；Cookie 状态对话框 `cookie_dialog.py:90-92` 调 `expiry_text()/detail()` 时直接异常，整表渲染中断；`need_login_hint` 对它返回空（探针 probe6） | 解析时 `exp > 1e11` 则 `/1000`（与 `engines/common.day_str` 同一规则），`exp > 4102444800`（2100 年）按无效→当会话 Cookie 或标记 `malformed`；`expiry_text` 包 try/except |
| E1 | 中 | `engines/common.py:285-296`（`download_dash`） | 视频流在独立线程下载，但 `t.join()` 只在音频 `dl.fetch` 正常返回后才执行：音频失败（过期 URL 403 很常见）立即抛出，视频线程继续在后台写 `.fv.m4v`，`finally` 删不掉正在写的文件 | 孤儿线程浪费带宽、脱离任务生命周期；`.fv.m4v` 留在作者目录，7 天后才被清理列出（探针 probe5：函数返回后线程仍活、临时文件残留）；另外视频线程绕开了 `file_workers` 并发上限 | `try: dl.fetch(audio) finally: t.join()`，再 `if err: raise`；或两路顺序下载 |
| L1 | 中 | `core/library.py:30-31`（`_SKIP_SUFFIXES`）、`:295-318`（`_init_schema`）、`:415-428` | v0.6 库里已索引的 `.fv.m4v` / `.fa.m4a` 行在升级后仍留在 `files` 表（文件早被 `download_dash` 删除），只有手动「重新扫描」的 `remove_missing()` 才清掉；`stats/usage/total_bytes` 计入它们 | 存储占用、文件数、按类型统计偏大；一条已删文件在搜索结果里显示（探针 probe8：打开旧库后 stale 行存在，scan 后 `removed=1`） | `_init_schema` 读 `PRAGMA user_version`，<2 时执行一次 `DELETE FROM files WHERE lower(path) LIKE '%.fv.m4v' OR … '%.fa.m4a'` + 清空无文件的 items，再写 `user_version=2` |
| A2 | 低 | `core/scheduler.py:862-877` vs `:878-940` | `pausing` 只在 `_finish` 第一个锁块判断：`pause()` 落在两个锁块之间 → 任务结束为 DONE/FAILED（或被自动重试重排队）而 `pausing=True` 残留、用户的暂停被吞掉；反之 worker 已正常跑完、`_finish` 尚未执行时点暂停 → 全部下完却显示「已暂停」 | 状态错乱、暂停丢失（探针 probe2：`race pause-vs-_finish: done pausing flag left = True`；`pause after worker completed: paused`） | 合并为一个锁块，`paused = st.pausing and not st.canceled` 只判一次；worker 退出码 0 且收到 `done` 事件时忽略 `pausing` 按正常结束处理 |
| A3 | 低 | `core/scheduler.py:862-871` | 暂停分支不清 `st.proc`，PAUSED 任务继续持有 Popen 句柄（F9 的修复只覆盖第二分支） | 句柄随暂停次数累积，重启前不释放 | 暂停分支同样 `st.proc = None` |
| A4 | 低 | `core/scheduler.py:731`、`gui/main_window.py:732-736` | `_tick` 在持有 `self._lock` 时调 `refresh_spec` → `Settings.cookie_spec` 做 `os.path.exists`/`stat`（Cookie 文件可能在网络盘 / OneDrive 占位） | 慢 I/O 期间 GUI 的 `snapshot()`、`running_platforms()`、健康探测的 `can_start` 全部阻塞 | 先在锁外 `_refresh(st)`，再进锁置 RUNNING（重排时重新检查状态） |
| H1 | 低 | `core/health.py:41`、`:361-376` | soak F8 仍开放：`BUSY_WAIT=600`、`PARALLEL=2`，忙的平台占住一半线程池直到 10 min 超时 | 每日探测被一个长任务拖到 10+ min；被跳过的平台整轮无结果 | 忙的平台先放到队尾重试（两轮），仍忙则 `BUSY_WAIT` 降到 60–120 s 并把"因忙跳过"写进 health.json（`skipped` 字段） |
| H2 | 低 | `core/health.py:294-300`、`:334-345`、`:206-223` | `cancel()` 杀掉 worker 后 `run_probe` 得到 `files=0` → `PERMANENT "没有解析到任何文件"`，`run()` 把它当正常结果返回；`HealthStore.add_run` 据此产生 `failed` 翻转 | 目前只有退出路径调用 cancel 且先断开了 `results_ready`，所以 GUI 暂无误报；但 API 层面取消 = 失败，任何未来的「取消探测」按钮或竞态都会把假失败写进 health.json 并弹"可能改版"（探针 probe7；**疑似** GUI 竞态） | `run_probe` 在 `cancel` 事件已置位时返回 None，`run()` 把它归入 `skipped`；`HealthWorker.run` 取消后发空 dict |
| H3 | 低 | `core/health.py:124-130` | `due()` 用 `now - last_run >= interval`，`last_run` 在未来（系统时钟回拨、换机复制 health.json）时永不为真 | 时钟回拨 N 天 → N 天内不探测且无提示（探针 probe7） | `last_run > now` 视为 0 |
| SB1 | 低 | `core/subscriptions.py:74-86`、`:109` | `from_dict` 只归一化 `last_ok/fail_streak/last_error*`，`last_run/added/last_new` 原样保留；`sub_backoff_active` 对非数值 `last_run` 抛 `ValueError` | 手改过的 subscriptions.json 让 `update_subscriptions`（自动更新定时器槽）整批中断，所有订阅都不更新（探针 probe3） | `from_dict` 用 `_f()` 风格把三个数值字段归一化；`sub_backoff_active` 包 try |
| SE1 | 低 | `core/settings.py:25-45` | `normalize_proxy_url` 接受 `http://host:0`、`http://-`、`http://host:1080#`、`http://user@host`（探针 probe3） | 对话框放行明显无效的地址，运行时才由 requests 报错，错误落在任务上而非设置上 | 端口要求 `1..65535`（为空允许）、拒绝 `#`、主机名用 `^[A-Za-z0-9.\-]+$|^\[.+\]$` 校验 |
| SE2 | 低 | `core/settings.py:298-302` | `proxy_for` 在 `custom` URL 运行期不可用时**静默**回落到全局 / 系统代理 | 本该走专用节点的平台流量走了全局代理，没有任何日志；从隐私角度回落"直连"或"失败"都比回落全局更合理 | 回落时 `_scheduler_log`/任务日志记一行；或 `custom` 无效 → 直连并在状态栏提示 |
| S1 | 低 | `core/settings.py:239-244`、`:270`；`core/cookies.py:181` | `load()` 只检查 `cookies.<p>` 是 dict，不检查键；`CookieChoice(**d)` 遇到多余键抛 `TypeError`，`load_errors` 为空 | 手改 settings.json 多一个键 → 添加任务（`main_window.py:1083`）、订阅更新（`:1193`）、`_refresh_spec` 全部异常；`cookie_status`"Never raises"的承诺被打破（探针 probe3） | `load()` 用 `{k: d.get(k, default) for k in fields(CookieChoice)}` 重建并 str 化，不合法记 `load_errors` |
| K2 | 低 | `core/cookies.py:220-226` | 关键 Cookie 判定只看名字不看域名：合并导出的文件里 `.douyin.com sessionid` 让 TikTok 显示「正常」（探针 probe6） | 状态与实际登录态不符，排障方向错 | 每平台配域名后缀集合（`instagram.com/threads.net`, `x.com/twitter.com`, `weibo.com/weibo.cn`, `bilibili.com`, `douyin.com`, `tiktok.com`），只统计匹配域名的 Cookie |
| K3 | 低 | `core/cookies.py:251-266` | `need_login_hint` 对 `browser` / `none` / `auto 未登录` 返回空串，最常见的两种原因（没配 Cookie、浏览器库被锁 / 未登录）没有提示 | 需要登录的失败仍只有一句「需要登录」 | 增加「（未配置登录 Cookie）」「（从浏览器读取 Cookie 可能失败：浏览器未登录或正在运行，可改用 cookies.txt）」 |
| C1 | 低 | `core/cleanup.py:355-374`、`:161-179` | `apply` 不重新校验 `old_extractors` 条目：计划生成后 `current.json` 若把计划里的目录重新设为 active（回滚 / 重装同版本），`apply` 照删；之后 `updater.bootstrap` 标 bad、静默退回内置版本 | 已更新内核丢失，无提示（探针 probe4：`active dir gallery_dl-1.0 exists = False`）；触发条件窄（计划需在对话框里放置到 current.json 变化之后） | `_allowed` 对 `extractors/` 下的目录实时读取 `_active_extractor_dirs()` 与 mtime 再判一次；或 `apply` 前对 `old_extractors` 重新 `scan` |
| C2 | 低 | `core/cleanup.py:309-322` | `_allowed` 在程序目录内是黑名单（5 个文件名），`cookies/*.txt`、`library.db-wal/-shm`、`tasks_archive.jsonl`、`extractors/current.json`、`dy_service.json` 均返回 None（允许删除）；模块文档宣称的"逐路径复核"对手工 / 过期计划并不成立（探针 probe4） | 纵深防御缺口：任何把这些路径塞进计划的 bug 都会直接删掉登录态 / 索引 WAL / 归档 | 改白名单：按类别限定前缀（`thumbs/`、`probe_tmp/`、`logs/<日期>/` 与 `app.log.N`、`extractors/<gallery_dl|yt_dlp>-*` 与 `extractors/tmp/`、`diagnostics/*.zip`、`settings.json.bad`） |
| C3 | 低 | `core/cleanup.py:200-225` | `parts` 类别只看 mtime，不知道任务状态：PAUSED（或长期排队 / 时段门控）任务的 `.part` 超过 7 天同样被列为「残留」 | 「继续」后从 0 重下，与 README「保留续传点」相悖；不丢数据 | `MaintenanceDialog.rescan` 把 `sched` 中 `unfinished` 任务的 `folder` 传给 `scan(exclude_dirs=…)`；或 `.part.json` 里有 `task_id` 时核对 |
| C4 | 低 | `core/cleanup.py:37` vs `core/library.py:30-31` | 两份临时后缀表不一致：`.ytdl`、`.temp`（`merge_streams` 的 `<name>.temp`）、`.part-FragN` 既不被索引也不被清理（探针 probe4） | 看不见、清不掉的垃圾 | 后缀表放到一处（`core/models.py` 或 `cleanup.py`）供 library 引用，`PART_SUFFIXES` 补 `.ytdl .temp .tmp`，Frag 用正则 |
| C5 | 低 | `core/cleanup.py:375-376`；`core/health.py:409-411` | `apply("probe_tmp")` 无条件 `rmtree(app_dir/probe_tmp)`，探测进行中也删；`HealthProbe.run` 结束时也 rmtree 同一目录 | 忽略 dry_run 的旧引擎在探测中途目录被删 → 假失败 + 翻转通知；两个探测重叠（手动 + 自动理论上被 `_health_running` 挡住）同理 | 探测用 `probe_tmp/<run-id>/` 子目录；清理只删不属于进行中 run 的子目录 |
| D2 | 低 | `core/diagnostics.py:465-476`、`:137-162` | 任务日志第一行 `链接: <完整 URL>` 保留查询串（Instagram `?igsh=` 分享者标识、X `?s=20&t=`），只有 `tasks_summary` 用了 `truncate_url`（探针 probe1：`SHARETOKEN` 进包） | 可反推分享来源 / 账号关联 | `_Scrubber` 增加一条 `(链接: \S+?)\?\S*` → `\1` 的正则；或日志写入时就 `truncate_url` |
| D3 | 低 | `core/diagnostics.py:414-418` | `USERNAME` ≥3 字符时作为大小写不敏感的全局替换：用户名 `max`/`nasa`/`lee` 把 `max_tasks`、作者名、`sleep` 等改成 `<用户>…`；1–2 字符用户名则完全不替换（靠 USERPROFILE 路径兜底） | 诊断包可读性被破坏，排障误导 | 只替换 `\b<name>\b` 且仅在路径上下文（前面是 `\` 或 `/`）；或只替换 USERPROFILE |
| T1 | 低 | `gui/main_window.py:1636-1649`、`:69-83` | `_save_tasks`：先 `append_archive` → `_forget` → 再写 tasks.json。两步之间崩溃 → 旧 tasks.json 仍含已归档任务，重启后恢复并再次归档 → 归档重复行；`atomic_write_text` 失败时同样 | 归档出现重复（不丢任务）；`ArchiveDialog` 不去重 | `read_archive` 按 `spec.id` 去重（保留最新 `archived_at`）；或 tasks.json 先写、归档后写并在失败时回滚 `_forget` |
| E2 | 信息 | `engines/base.py:591-602`、`:715-716` | 放宽后的校验：同一任务内、同主机、ETag 变化但 Content-Length 相同即接受拼接；一个 CDN 节点若返回同长度的不同实体会被静默拼接 | 文档化的取舍（抖音镜像），目前无证据出错；**疑似**风险 | 对拼接后的文件若有 `Content-MD5`/`x-oss-hash-crc64ecma` 头可顺带校验；否则保持现状 |
| X1 | 信息 | `engines/gdl_runner.py:78`、`:102-105`、`:542-543` | soak F7 相关：gallery-dl 的 "[twitter] Waiting for 5 minutes … (rate limit)" 命中 `RATE_HINTS` 置 `rate_limited=True`，等待期间调度器仍无感知、平台不冷却；运行结束若 `ok+skip==0`（空主页 / 日期过滤全滤掉）会被当成 `RateLimitedError` 失败并冷却，尽管列表其实已完整 | F7 仍开放 + 一个**疑似**误判 | 在 `_EmitterLogHandler.emit` 识别 `Waiting for (\d+) (seconds|minutes)` → `em.log("限流等待至 HH:MM", "warn")` 并发一条带 `kind=rate_limited, soft=true` 的事件让调度器只冷却不失败；`nothing and rate_limited` 仅在 `status & 4|8` 时抛 |

计数：高 2、中 3、低 20、信息 2（共 27 条）。

---

## 二、严重 / 高 级别详述

### A1【高】暂停→继续 / 取消→重试 不设 `interrupted`，首轮全量任务被增量判停留下永久缺口

soak F1 的修复把"被打断"定义成 **崩溃 / 退出**：`TaskState.from_dict`（`scheduler.py:249-251`）与 `Scheduler.shutdown()`（`:648-650`）对 RUNNING 任务调用 `mark_interrupted()`，`_run`（`:784-788`）据此把 `stop_on_existing` 置 0。但 v0.7 同时新增的两条**用户主动打断**路径没有同样处理：

```python
# scheduler.py:862-871  _finish, 暂停分支
if st.pausing and not st.canceled:
    st.pausing = False
    st.status, st.message = PAUSED, PAUSED_NOTE
    ...                                   # 没有 mark_interrupted / interrupted = True
# scheduler.py:668-683  _requeue（resume / retry / 自动重试共用）
st.status, st.canceled, st.pausing, st.message = QUEUED, False, False, ""
st.total = st.ok = st.skip = st.fail = 0  # interrupted 保持原值（False）
```

探针 `probe2_pause_gap.py`：

```
after pause: paused interrupted = False
after resume: queued interrupted = False -> _run overrides stop_on_existing? False
cancel+retry: queued interrupted = False
restored RUNNING (crash path): queued interrupted = True
```

场景与 soak F1 完全一致：微博 15 万条首轮全量，下到 3191 条时用户点「暂停」（README 承诺"继续后接着下"），「继续」后 worker 从最新一条开始，连续 10 个作品都已存在 → `增量更新：连续 10 个作品都已下载过，停止` → 状态「完成」，其余 15 万条永不补齐，作者目录也没有 `.og_incomplete`。取消→重试同理（用户"重试"一个取消的任务，直觉上也是要把它做完）。

现有测试 `tests/test_task_control.py::test_pause_real_worker_leaves_part_file_and_resume_appends` 只验证 `.part` 续传，`tests/test_soak_findings.py` 只覆盖 shutdown / from_dict 路径。

修法（二选一，都在 `scheduler.py`）：
1. `_finish` 暂停分支与 `st.canceled` 分支：`if st.ok > 0: st.interrupted = True`（不要调 `mark_interrupted()`，它会清掉暂停要保留的计数）；
2. 或 `_requeue(st, keep_logs, note)` 增加参数 `partial: bool`，`resume()`/`retry()` 传 `st.ok > 0`，为真时 `st.interrupted = True`。
配套测试：暂停→继续后 `feed_spec` 收到的 `options.stop_on_existing == 0`，且任务日志含「本次忽略「只补新内容」」。

### D1【高】诊断包泄露 `proxy_custom` 的代理账号密码

`redact_settings` 的递归把子键作为新的 `key`：

```python
# diagnostics.py:113-121
def walk(key, v, in_cookies):
    if isinstance(v, dict):
        return {str(k): walk(str(k), x, in_cookies or key == "cookies") for k, x in v.items()}
    ...
    if _PROXY_KEY_RE.search(key):        # key 此时是 "x" / "instagram"，不含 proxy
        return redact_proxy(v)
```

`cookies` 有 `in_cookies` 向下传递，`proxy_custom` 没有对应机制。自由文本的 `_Scrubber` 也只收 `raw_settings.get("proxy")`（`:408-413`），per-platform 自定义代理不在替换表里。探针 `probe1_diag.py`：

```
redacted proxy_custom.x = http://alice:S3cretPW@node.example.com:7890
LEAK
bundle has S3cretPW: True | has share token in task log: True
```

`settings.json`、任务日志里的 ProxyError 文本、health.json 的 `msg` 都可能带着凭据进入用户发给开发者的 zip；维护对话框的「不包含」说明（`NOT_INCLUDED`）与模块文档都写了"代理凭据不进包"。`tests/test_maintenance.py::test_proxy_credentials_dropped` 只测了顶层 `proxy`。

修法：`walk` 增加 `in_proxy` 参数（`in_proxy or bool(_PROXY_KEY_RE.search(key))`），字典内字符串一律 `redact_proxy`；`build_bundle` 对 `raw_settings.get("proxy_custom", {})` 的每个含 `@` 的值 `pairs.append((v, PROXY_TOKEN))`，并把 `urlsplit(v).username/password` 单独加入 pairs（日志里可能只出现用户名）。测试：settings 含 `proxy_custom.x = http://u:p@h:1` 时 zip 全文不含 `u:p`。

---

## 三、中级别详述

### K1【中】Cookie 过期时间越界：显示「正常」且状态对话框异常

```python
# cookies.py:165-169
exp = float(expires.strip() or 0)            # 1790950486788（毫秒）被当成秒
out.append(CookieInfo(..., expires=max(0.0, exp), ...))
# cookies.py:101
day = time.strftime("%Y-%m-%d", time.localtime(self.earliest_expiry))   # OSError: [Errno 22]
```

探针 `probe6_cookies.py`（一个月前过期、毫秒单位的 `sessionid`）：`tiktok state = ok … expiry_text RAISES OSError`，`detail()`/`to_dict()` 同样抛出；`cookie_dialog.py:90-92` 在刷新表格时直接调用这两个方法。顺带 `need_login_hint` 对该文件返回空串。修法见清单；测试加毫秒 / 超大 / 负值 expiry 三例。

### E1【中】`download_dash` 音频失败时视频线程失控

```python
# common.py:291-296
t = threading.Thread(target=_video, name="og-dash-video", daemon=True); t.start()
dl.fetch(audio_url, atmp, headers)     # 抛出 → 下面两行不执行
t.join()
if err: raise err[0]
```

探针 `probe5_dash.py`：`raised after 0.00s: audio 403` → `video thread still running after download_dash returned: ['og-dash-video']` → `leftover .fv.m4v … True`。`dash_job` 随后下载普通画质，孤儿线程继续占带宽并把 `.fv.m4v` 写完留在作者目录；worker 进程结束时 daemon 线程被硬杀。`tests/test_dash_pool_shutdown.py` 只测了正常路径。修法：`try: dl.fetch(audio…) finally: t.join()`。

### L1【中】库升级后 DASH 临时文件的旧索引行残留

`_SKIP_SUFFIXES` 在 v0.7 新增 `.fv.m4v/.fa.m4a`，但 `_init_schema` 的"迁移"只有 `CREATE INDEX IF NOT EXISTS`。探针 `probe8_library.py` 用 v0.5 结构 + 一条 `.fv.m4v` 行打开：索引正确补齐、FTS 正常、keyset 分页正确，但 `count_files()==2` 直到手动 `scan()` 才 `removed=1`。常驻托盘用户可能几个月不点「重新扫描」，存储占用页与搜索结果一直带着幽灵文件。修法：`PRAGMA user_version` 驱动的一次性清理。

---

## 四、soak 遗留项（F5 / F7 / F8 / F10 / F11）核对

| # | 状态 | 证据 | 建议 |
|---|---|---|---|
| F5 残留 `.part` | **部分**：有了手动清理（`cleanup.py` `parts` 类别，7 天阈值），没有自动清理；且 A1 说明被暂停 / 取消的任务重跑后仍可能永远不再访问那些作品 | `cleanup.py:34,200-228`；GUI 只在维护对话框触发 | 任务 DONE 且非 incomplete 时，在 `st.folder` 下删早于 `st.started` 的 `.part*`（可放 `_finish` 后的 GUI `on_change` 钩子，或 worker 结束前由引擎做） |
| F7 X 429 内部等待 | **开放**（见 X1） | `gdl_runner.py:78,102-105` 只置布尔；无 `em.warn` 状态文本、无冷却事件 | 见 X1 |
| F8 探测被忙平台拖长 | **开放** | `health.py:41 BUSY_WAIT=600`、`:361-372` 轮询到期才放弃 | 见 H1 |
| F10 app.log 为空 | **开放** | `main_window.py:413-418` `notify()` 只推 notice bar / 托盘，无 `logging` 调用；`grep getLogger gui/main_window.py` 无结果 | `notify()` 末尾 `logging.getLogger("omnigrab.gui").log(level, "%s: %s", title, text)`；`_on_health_done`、`_auto_update_tick`、`_restore_tasks` 同样落盘（GUI 包，交 A2 组） |
| F11 签名服务空闲占 ~0.94 GB | **开放** | `dy_service.py:53 DEFAULT_IDLE=600`，`:451-453` 空闲只整体 `stop`，没有中途释放页面 / 渲染进程 | 空闲 60–120 s 先 `page.setUrl("about:blank")` + `deleteLater` 渲染视图，再按 600 s 退出；或把 `DEFAULT_IDLE` 降到 120 |

---

## 五、测试缺口

| 缺口 | 对应 |
|---|---|
| 暂停→继续 / 取消→重试后 `feed_spec` 的 `stop_on_existing` 应为 0 | A1 |
| `pause()` 与 `_finish` 的竞态（可用探针里的锁包装法确定性复现）；worker 已完成时的暂停 | A2 |
| `redact_settings` 对 `proxy_custom` / 任意嵌套 proxy 字典；bundle 全文不含自定义代理凭据；任务日志 URL 查询串被去掉 | D1, D2 |
| cookies.txt 毫秒 / 超大 / 负 expiry；跨域名 Cookie 不计入关键 Cookie；`to_dict()/detail()` 对任何文件都不抛 | K1, K2 |
| `Settings.load` 对 `cookies.<p>` 的多余键 / 非字符串字段；`cookie_spec`、`cookie_status` 不抛 | S1 |
| `Subscription.from_dict` 的 `last_run="abc"` / `None`；`sub_backoff_active` 不抛 | SB1 |
| `normalize_proxy_url` 的拒绝用例（`host:0`、`-`、`#`） | SE1 |
| `due()` 的 `last_run > now` | H3 |
| `HealthProbe.cancel()` 后 `run()` 的返回应为空 / skipped，而非 PERMANENT 失败（现有 `test_cancel_stops_waiting_and_kills_workers` 断言的是 `not r.ok`，把错误行为固化了） | H2 |
| `download_dash` 音频失败：函数返回后无 `og-dash-video` 线程、无 `.fv.m4v` | E1 |
| 打开 v0.6 库后 `count_files()` 不含 `.fv.m4v/.fa.m4a` 行 | L1 |
| `cleanup.apply` 对计划生成后变为 active 的 extractor 目录应拒绝；`_allowed` 对 `cookies/`、`library.db-wal`、`tasks_archive.jsonl` 应拒绝 | C1, C2 |
| `_save_tasks` 在 `append_archive` 成功、`atomic_write_text` 失败时的恢复；`read_archive` 去重 | T1 |

---

## 六、修复计划（两个互不重叠的工作包）

### 包 A — 调度 / 订阅 / 设置 / 健康探测
文件：`omnigrab/core/scheduler.py`、`omnigrab/core/subscriptions.py`、`omnigrab/core/settings.py`、`omnigrab/core/health.py`；测试 `tests/test_task_control.py`、`tests/test_soak_findings.py`、`tests/test_health.py`、`tests/test_subscriptions.py`、`tests/test_proxy_policy.py`、`tests/test_scheduler_reliability.py`。

1. **A1**（高）`_finish` 暂停 / 取消分支置 `interrupted`（`st.ok > 0` 时）；`resume`/`retry` 保留该标记 — 加 2 个测试。
2. **A2 / A3**（低）`_finish` 合并锁块、`pausing` 只判一次、worker 正常结束不进暂停分支；暂停分支 `st.proc = None`。
3. **A4**（低）`_tick` 把 `_refresh(st)` 移到锁外。
4. **S1**（低）`Settings.load` 重建 `cookies.<p>` 为合法 `CookieChoice` 字段集；**SE1**（低）`normalize_proxy_url` 收紧；**SE2**（低）`proxy_for` 回落时记日志。
5. **SB1**（低）`Subscription.from_dict` 归一化数值字段；`sub_backoff_active` 防御。
6. **H1**（低，F8）忙平台排到队尾 + 更短的 `BUSY_WAIT` + `skipped` 写入 health.json；**H2**（低）`run_probe` 取消返回 None；**H3**（低）`due()` 处理未来时间戳。

GUI 交接（不属本包，转 A2 组）：F10 `notify()` 落盘日志；T1 `read_archive` 去重 / `_save_tasks` 顺序。

### 包 B — 清理 / 诊断 / 索引 / Cookie / 引擎
文件：`omnigrab/core/cleanup.py`、`omnigrab/core/diagnostics.py`、`omnigrab/core/library.py`、`omnigrab/core/cookies.py`、`omnigrab/engines/common.py`、`omnigrab/engines/gdl_runner.py`（X1 可选）、`omnigrab/engines/dy_service.py`（F11 可选）；测试 `tests/test_maintenance.py`、`tests/test_cookie_status.py`、`tests/test_library.py`、`tests/test_dash_pool_shutdown.py`。

1. **D1**（高）`redact_settings` 的 `in_proxy` 传递 + `build_bundle` 把 `proxy_custom` 凭据加入 scrub 对；**D2**（低）日志 URL 去查询串；**D3**（低）USERNAME 替换限定词边界 / 路径上下文。
2. **K1**（中）expiry 范围校验与毫秒归一化、`expiry_text` 防御；**K2**（低）按域名筛关键 Cookie；**K3**（低）`need_login_hint` 补 browser / none 提示。
3. **E1**（中）`download_dash` `finally: t.join()`。
4. **L1**（中）`user_version` 驱动的一次性清理 stale 临时文件行；与 **C4**（低）共用一份临时后缀表。
5. **C1 / C2**（低）`_allowed` 改白名单并对 extractor 目录实时复核；**C3**（低）`scan(exclude_dirs=…)` 由维护对话框传入未完成任务目录（对话框一行改动）；**C5**（低）探测用 run 子目录。
6. 可选：**X1 / F7**（gdl_runner 等待提示 + 软冷却）、**F11**（dy_service 空闲先释放渲染进程）、**F5** 自动清理任务目录内早于 `started` 的 `.part*`。

两包没有共同文件；包 A 的 A1 与包 B 的 F5 自动清理有语义关联（F5 的删除必须在 A1 修好之后才安全），建议包 B 的 F5 项等包 A 合并后再做。
