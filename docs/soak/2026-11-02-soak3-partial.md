# 第三次 soak（提前结束：3 小时 5 分）

- 被测：v0.7.1 打包版（full，`--tray`），独立 APPDATA；6 个公开订阅（Instagram / X / Threads / 微博 / B站 / TikTok）每 30 分钟自动更新；第 1 小时跑一次抖音 `--cli`，并检查签名服务空闲退出。
- 原计划 24 小时（含第 12 小时崩溃重启）。2026-11-02 12:44 开始，15:49 按需停止：186 个采样点，7 批 / 39 个任务。
- 这 3 小时的结论：
  - 首轮下载 1902 个文件、10.8 GB；之后每批 0–10 个新文件，增量批 28–167 秒。
  - GUI 批间空闲私有内存 78.7 → 79.2 MB（5 批：78.7 / 78.1 / 79.1 / 79.2 / 79.2，约 +0.2 MB / 批，在波动范围内）；句柄 784 → 784、线程 3 → 3，不随任务数增长；CPU 平均 0.14 %。
    soak 2 的「每批 +0.3 MB」既没被证实也没被排除。
  - B站主页投稿列表的匿名请求 4 次都被风控拦截：arc/search 返回 -352 / 412，备用接口也是 412；按设计进入 120 / 360 秒限流冷却，并在之后的批次暂缓重试（7 批只启动 4 次）。其余 5 个平台 0 错误。
  - DASH 高清合并 94 次，0 次降级；中断任务 0 个。
  - 抖音（第 1 小时）匿名下载 2 / 2 成功；签名服务进程树空转约 1.35 GB，空闲 600 秒后自动退出（v0.7.1 行为；v0.8 起 45 秒释放浏览器、180 秒退出）。
- 以下为 `tests/soak/analyze3.py --soak <soak 目录>` 对这段数据的原始输出。

## soak 3 数据表（2026-11-02 12:44:03 → 2026-11-02 15:49:05，186 个采样点，soak 起点 11-02 12:44，7 批 / 39 个任务）

## 阶段检查结论（events.log 中的 PASS / FAIL）

| 时间 | 检查 | 结论 | 说明 |
|---|---|---|---|
| 13:14:13 | dist | PASS | 127 files unchanged since prepare |

PASS 1 / FAIL 0

## GUI 内存 / 句柄 / 线程（24 h 视角）

| GUI pid | 时长 | 指标 | 首个 | 最后 | 最小 / 最大 | 全程拟合 | 启动 60 min 后拟合 | 外推 7 天（后者 ×168 h） |
|---|---|---|---|---|---|---|---|---|
| 36232 | 3.1 h | 私有字节 MB | 50.5 | 79.6 | 50.5 / 81.1 | +0.979 /h | +0.564 /h | +94.8 |
| 36232 | 3.1 h | 工作集 MB | 90.7 | 63.6 | 62.1 / 148.3 | -16.859 /h | +0.000 /h |  |
| 36232 | 3.1 h | 句柄 | 467.0 | 784.0 | 467.0 / 954.0 | -0.106 /h | -0.445 /h |  |
| 36232 | 3.1 h | 线程 | 14.0 | 3.0 | 3.0 / 38.0 | -0.932 /h | -0.132 /h |  |

### 每 6 h 分段拟合（启动 / 重启后 60 min 内的点不计）

| 分段 | GUI pid | 点数 | 私有 MB 首→末 | 私有 MB/h | 句柄 /h | 句柄范围 | 线程范围 |
|---|---|---|---|---|---|---|---|
| 0–6 h | 36232 | 126 | 78.7 → 79.6 | +0.564 | -0.44 | 784–820 | 3–8 |

### 每批开始前一刻的空闲私有字节（N5 视角：MB / 批）

| GUI pid | 批数（启动 60 min 后） | 空闲私有 MB 首→末 | MB / 批 | MB / h | 外推 7 天 MB | 句柄 | 线程 / 序列 |
|---|---|---|---|---|---|---|---|
| 36232 | 5 | 78.7 → 79.2 | +0.210 | +0.416 | +69.9 | 784 → 784 | 3 → 3 |
|  |  |  |  |  |  |  | 13:47 78.7, 14:17 78.1, 14:47 79.1, 15:18 79.2, 15:48 79.2 |

### 每小时轨迹（soak 时钟）

| 时刻 | 时间 | GUI | 私有 MB | WS MB | 句柄 | 线程 | CPU s | 已结束任务 | tasks.json | 归档行 | 下载文件 | 下载 GB | 剩余 GB | app.log* 个数 | app.log* 大小 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| +0 h | 11-02 12:44 | 36232 | 50.5 | 90.7 | 467 | 14 | 1 | 0 | 0 | 0 | 0 | 0.00 | 303.81 | 1 | 0.3 KB |
| +1 h | 11-02 13:44 | 36232 | 78.7 | 64.6 | 784 | 3 | 10 | 12 | 12 | 0 | 1902 | 10.77 | 292.42 | 1 | 5.4 KB |
| +2 h | 11-02 14:44 | 36232 | 79.1 | 63.0 | 784 | 3 | 12 | 23 | 23 | 0 | 1903 | 10.78 | 292.45 | 1 | 9.4 KB |
| +3 h | 11-02 15:44 | 36232 | 79.2 | 62.8 | 784 | 3 | 16 | 33 | 33 | 0 | 1903 | 10.78 | 292.42 | 1 | 12.3 KB |

## GUI 进程：内存 / 句柄 / 线程

| GUI pid | 时长 | 指标 | 前 5 min 均值 | 后 5 min 均值 | 最小 / 最大 | 线性拟合斜率 |
|---|---|---|---|---|---|---|
| 36232 | 185 min | 工作集 MB | 136.8 | 63.0 | 62.1 / 148.3 | -16.86 /h |
| 36232 | 185 min | 私有字节 MB | 72.9 | 79.4 | 50.5 / 81.1 | +0.98 /h |
| 36232 | 185 min | 句柄数 | 790.8 | 789.7 | 467.0 / 954.0 | -0.11 /h |
| 36232 | 185 min | 线程数 | 16.8 | 3.7 | 3.0 / 38.0 | -0.93 /h |

句柄增长 / 已完成任务（soak-1 F9：每任务 +5）：

| GUI pid | 句柄（启动 15 min 后 → 结束） | 已完成任务数（含归档） | 句柄 / 任务 | 线程 |
|---|---|---|---|---|
| 36232 | 784 → 784 (+0) | 6 → 38 (+32) | +0.0 | 3 → 3 |

| GUI pid | CPU 时间 | 墙钟 | 平均占用（单核） |
|---|---|---|---|
| 36232 | 15.5 s | 11102 s | 0.14 % |

## worker 子进程

| 指标 | 值 |
|---|---|
| 采样点总数 | 186 |
| 有 worker 在跑的采样点 | 10 (5 %) |
| 并发 worker 峰值（真实解释器） | 6 @ 2026-11-02 12:46:03 |
| worker 工作集合计峰值 | 451 MB |
| 单个 worker 工作集峰值 | 109 MB |
| 采样到的不同 worker pid 数 | 32 |
| 同时存在的 venv 启动器桩 / conhost 峰值 | 0 / 0 |

其它相关进程（角色, 名称）: dyservice/OmniGrab.exe, other/cmd.exe, other/python.exe, webengine/QtWebEngineProcess.exe

## 每批自动更新（tasks.json + tasks_archive.jsonl）

| 批 | 开始 | 用时 | 任务 | 新文件 | 已存在 | 失败 | 中断 | 状态 | 各平台用时 s |
|---|---|---|---|---|---|---|---|---|---|
| 1 | 11-02 12:45 | 208 s | 6 | 1902 | 0 | 0 | 0 | done=5, failed=1 | bi44 in102 th19 ti121 we194 x65 |
| 2 | 11-02 13:16 | 167 s | 6 | 0 | 118 | 0 | 0 | done=5, failed=1 | bi24 in2 th4 ti32 we16 x6 |
| 3 | 11-02 13:47 | 32 s | 5 | 0 | 118 | 0 | 0 | done=5 | in2 th3 ti32 we14 x6 |
| 4 | 11-02 14:17 | 152 s | 6 | 1 | 118 | 0 | 0 | done=5, failed=1 | bi15 in2 th3 ti32 we14 x5 |
| 5 | 11-02 14:47 | 30 s | 5 | 0 | 118 | 0 | 0 | done=5 | in2 th3 ti30 we13 x6 |
| 6 | 11-02 15:18 | 28 s | 5 | 0 | 118 | 0 | 0 | done=5 | in2 th3 ti28 we13 x4 |
| 7 | 11-02 15:48 | 28 s | 6 | 10 | 118 | 0 | 0 | done=5, queued=1 | bi21 in2 th3 ti28 we14 x6 |

批间隔（min）：31 31 30 30 31 30

各平台任务用时（s）：

| 平台 | 次数 | 中位数 | 最大 | 合计 |
|---|---|---|---|---|
| bilibili | 4 | 24 | 44 | 104 |
| instagram | 7 | 2 | 102 | 112 |
| threads | 7 | 3 | 19 | 37 |
| tiktok | 7 | 32 | 121 | 302 |
| weibo | 7 | 14 | 194 | 277 |
| x | 7 | 6 | 65 | 98 |

## 限流 / 平台错误（每任务日志，按平台）

| 平台 | 任务日志 | 429 | 412 | 403 | -352 | rate limit / Waiting | 限流 / 风控 / 冷却 | 暂缓 | Traceback |
|---|---|---|---|---|---|---|---|---|---|
| bilibili | 3 | 0 | 25 / 3 | 0 | 6 / 3 | 0 | 27 / 3 | 0 | 0 |
| instagram | 7 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| threads | 7 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| tiktok | 7 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| weibo | 7 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| x | 7 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |

（格式：命中行次数 / 命中的任务日志数）

## 抖音签名服务（每 6 h 一次 --cli）

| 服务 pid | 首个存活采样 | 最后存活采样 | 存活 | 点数 | 树工作集峰值 MB | 空转均值 MB |
|---|---|---|---|---|---|---|
| 31584 | 11-02 13:45:03 | 11-02 13:54:03 | 9.0 min | 10 | 1422 | 1347 |

| --cli 运行 | 退出码 | 文件 | stderr 字节 |
|---|---|---|---|
| h01 | 0 | 2 | 934 |

dy_service.log：

```
13:44:17 抖音签名服务已启动 127.0.0.1:49364 (pid 31584, 空闲 600s 后退出)
13:54:30 抖音签名服务退出 (idle, 共处理 2 个请求)
```

## v0.7 路径：归档 / 中断恢复 / 订阅退避 / DASH / 签名服务内存

- 归档：首次归档 -；结束时 0 行 / 0.0 KB（0 B/行），tasks.json 任务数后半程 23–39
- 中断恢复：tasks.json / 归档里 interrupted=true 或消息含「中断」的任务 0 个（结束时应为 0）；任务日志里有「上次运行被中断：本次忽略「只补新内容」」的日志 0 个：
- B 站订阅退避：7 轮自动更新中 B 站任务只启动了 4 次（12:47:46, 13:18:24, 14:19:20, 15:48:08），其余 3 轮被「暂缓重试」跳过
- DASH 高清合并：成功 94 次（[Merger] 已合并为），静默降级 0 次（高清视频合并失败…改下载普通画质；soak-1 为 7）
- 抖音签名服务：存活 10 个采样点（13:45:03 → 13:54:03），进程树工作集峰值 1422 MB，空转均值 1347 MB（soak-1 ≈ 940 MB）
  - 最后一个存活采样点的进程：webengine/QtWebEngineProcess.exe/7596 30 MB, webengine/QtWebEngineProcess.exe/9608 1058 MB, dyservice/OmniGrab.exe/31584 335 MB
- app.log：110 行（soak-1 F10：0 行）

## 平台健康探测（health.json）

| 探测时间 | 平台 | 结果 | 错误类型 | 耗时 | 消息 |
|---|---|---|---|---|---|
| 12:48:02 | bilibili | 正常 |  | 4.4 s | 解析到 1 个文件 |
| 12:48:02 | douyin | 正常 |  | 2.4 s | 解析到 3 个文件 |
| 12:48:02 | instagram | 正常 |  | 2.5 s | 解析到 3 个文件 |
| 12:48:02 | threads | 正常 |  | 2.5 s | 解析到 9 个文件 |
| 12:48:02 | tiktok | 正常 |  | 2.6 s | 解析到 1 个文件 |
| 12:48:02 | x | 正常 |  | 0.8 s | 解析到 1 个文件 |

notified: {}

## 每 6 h 增长（文件 / 磁盘）

| 项目 | +0 h | 结束 |
|---|---|---|
| tasks.json | 0.0 KB | 33.9 KB |
| tasks_archive.jsonl | 0.0 KB | 0.0 KB |
| library.db | 4.0 KB | 1216.0 KB |
| library.db-wal | 112.7 KB | 4124.1 KB |
| logs\ 合计 | 0.3 KB | 75.9 KB |
| app.log* | 0.3 KB | 14.1 KB |
| downloads | 0.00 MB | 10299.39 MB |
| tasks.json 任务数 | 0 | 39 |
| 归档行数 | 0 | 0 |
| logs 文件数 | 1 | 40 |
| 下载文件数 | 0 | 1913 |
| .part | 0 | 0 |
| app.log* 个数 | 1 | 1 |
| 剩余 GB | 303.81 | 292.4 |

### app.log 轮转（RotatingFileHandler 1 MB × 3）

| 文件 | 字节 | 行数 | 第一行时间 | 最后一行时间 |
|---|---|---|---|---|
| app.log | 14404 | 110 | 2026-11-02 12:44:02 | 2026-11-02 15:48:33 |

app.log* 个数变化：11-02 12:44 → 1 个 / 0.3 KB

| 级别 | logger | 行数 |
|---|---|---|
| INFO | omnigrab.scheduler | 82 |
| INFO | omnigrab.gui | 13 |
| WARNING | omnigrab.scheduler | 10 |
| INFO | omnigrab.health | 2 |
| INFO | omnigrab.settings | 1 |
| INFO | omnigrab.subscriptions | 1 |
| WARNING | omnigrab.gui | 1 |

## 文件增长（appdata / 下载目录）

| 项目 | 开始 | 结束 | 增量 | 速率 |
|---|---|---|---|---|
| tasks.json | 0.0 KB | 33.9 KB | 33.9 KB | 11.0 KB/h |
| library.db | 4.0 KB | 1216.0 KB | 1212.0 KB | 393.0 KB/h |
| library.db-wal | 112.7 KB | 4124.1 KB | 4011.4 KB | 1300.7 KB/h |
| logs\ 合计 | 0.3 KB | 75.9 KB | 75.6 KB | 24.5 KB/h |
| logs\app.log | 0.3 KB | 14.1 KB | 13.8 KB | 4.5 KB/h |
| logs\scheduler.log | 0.0 KB | 0.0 KB | 0.0 KB | 0.0 KB/h |
| health.json | 0.0 KB | 1.1 KB | 1.1 KB | 0.4 KB/h |
| subscriptions.json | 1.9 KB | 2.1 KB | 0.2 KB | 0.1 KB/h |
| settings.json | 2.1 KB | 2.1 KB | 0.0 KB | 0.0 KB/h |
| tasks_archive.jsonl | 0.0 KB | 0.0 KB | 0.0 KB | 0.0 KB/h |
| downloads\ 字节 | 0.00 MB | 10299.39 MB | 10299.39 MB | 3339.59 MB/h |
| logs\ 文件数 | 1 | 40 | 39 | 12.6/h |
| downloads\ 文件数 | 0 | 1913 | 1913 | 620.3/h |
| tasks.json 任务数 | 0 | 39 | 39 | 12.6/h |
| tasks_archive.jsonl 行数 | 0 | 0 | 0 | 0.0/h |
| .part 文件 | 0 | 0 | 0 | 0.0/h |
| .part.json 文件 | 0 | 0 | 0 | 0.0/h |

### tasks.json 随批次的增长

| 时间 | 任务数 | done | failed | queued | running | 大小 | 每任务 | 归档行数 | 归档大小 |
|---|---|---|---|---|---|---|---|---|---|
| 2026-11-02 12:44:03 | 0 | 0 | 0 | 0 | 0 | 0.0 KB | 0 B | 0 | 0.0 KB |
| 2026-11-02 12:46:03 | 6 | 1 | 0 | 1 | 4 | 5.3 KB | 903 B | 0 | 0.0 KB |
| 2026-11-02 12:47:03 | 6 | 3 | 0 | 1 | 2 | 5.3 KB | 898 B | 0 | 0.0 KB |
| 2026-11-02 12:48:03 | 6 | 4 | 0 | 0 | 2 | 5.2 KB | 882 B | 0 | 0.0 KB |
| 2026-11-02 12:49:03 | 6 | 5 | 1 | 0 | 0 | 5.3 KB | 898 B | 0 | 0.0 KB |
| 2026-11-02 13:16:03 | 12 | 5 | 1 | 2 | 4 | 9.7 KB | 827 B | 0 | 0.0 KB |
| 2026-11-02 13:17:03 | 12 | 10 | 1 | 1 | 0 | 10.5 KB | 897 B | 0 | 0.0 KB |
| 2026-11-02 13:19:03 | 12 | 10 | 2 | 0 | 0 | 10.5 KB | 894 B | 0 | 0.0 KB |
| 2026-11-02 13:47:03 | 17 | 10 | 2 | 1 | 4 | 14.2 KB | 853 B | 0 | 0.0 KB |
| 2026-11-02 13:48:03 | 17 | 15 | 2 | 0 | 0 | 14.8 KB | 891 B | 0 | 0.0 KB |
| 2026-11-02 14:17:03 | 23 | 15 | 2 | 2 | 4 | 19.2 KB | 855 B | 0 | 0.0 KB |
| 2026-11-02 14:18:03 | 23 | 20 | 2 | 1 | 0 | 20.0 KB | 892 B | 0 | 0.0 KB |
| 2026-11-02 14:20:03 | 23 | 20 | 3 | 0 | 0 | 20.0 KB | 890 B | 0 | 0.0 KB |
| 2026-11-02 14:47:03 | 28 | 20 | 3 | 1 | 4 | 23.7 KB | 866 B | 0 | 0.0 KB |
| 2026-11-02 14:48:03 | 28 | 25 | 3 | 0 | 0 | 24.3 KB | 889 B | 0 | 0.0 KB |
| 2026-11-02 15:18:03 | 33 | 25 | 3 | 1 | 4 | 28.2 KB | 874 B | 0 | 0.0 KB |
| 2026-11-02 15:19:03 | 33 | 30 | 3 | 0 | 0 | 28.6 KB | 888 B | 0 | 0.0 KB |
| 2026-11-02 15:48:05 | 39 | 30 | 3 | 2 | 4 | 33.2 KB | 873 B | 0 | 0.0 KB |
| 2026-11-02 15:49:05 | 39 | 35 | 3 | 1 | 0 | 33.9 KB | 890 B | 0 | 0.0 KB |

## 日志扫描

| 文件 | 行数 | 大小 | ERROR | Traceback | 429/412/限流 | WARNING | [error] |
|---|---|---|---|---|---|---|---|
| app.log* | 110 | 14.1 KB | 0 | 0 | 15 | 11 | 0 |
| scheduler.log | 0 | 0.0 KB | 0 | 0 | 0 | 0 | 0 |
| 每任务日志 (38 个) | 863 | 61.7 KB | 0 | 0 | 31 | 0 | 6 |

### 每任务日志中的 error / warn 行（去重，次数）

| 次数 | 内容 |
|---|---|
| 6 | [error] B站风控拦截了投稿列表请求（HTTP 412）。请稍后再试、降低频率，或在设置中提供 B站 Cookie。 |
| 3 | [warn] arc/search 被风控（风控校验失败 (-352)），改用备用接口 |
| 3 | [warn] 平台限流：120 秒内不再启动 哔哩哔哩 的新任务 |
| 3 | [warn] arc/search 被风控（HTTP 412），改用备用接口 |
| 3 | [warn] 平台限流：360 秒内不再启动 哔哩哔哩 的新任务 |
| 1 | [debug] N_N_1.mp4: 11.0 MB，分 4 段并行下载 |
| 1 | [debug] N_N_1.mp4: 12.5 MB，分 4 段并行下载 |
| 1 | [debug] N_N_1.mp4: 227.0 MB，分 4 段并行下载 |

### app.log（110 行，尾 25 行）

```
2026-11-02 15:18:02,525 INFO    omnigrab.scheduler: 开始任务 08c7ec90c7 X / Twitter（https://x.com/NASA）
2026-11-02 15:18:02,526 INFO    omnigrab.gui: 订阅自动更新：已加入 5 个任务，1 个连续失败的订阅暂缓重试
2026-11-02 15:18:02,545 INFO    omnigrab.scheduler: 开始任务 640558b1eb TikTok（https://www.tiktok.com/@nasa）
2026-11-02 15:18:02,545 INFO    omnigrab.scheduler: 开始任务 64076f26f9 微博（https://weibo.com/u/2803301701）
2026-11-02 15:18:05,434 INFO    omnigrab.scheduler: 任务 2f745ebd73 完成：完成：新下载 0，已存在 22（Threads）
2026-11-02 15:18:05,437 INFO    omnigrab.scheduler: 开始任务 6badbc101c Instagram（https://www.instagram.com/nasa/）
2026-11-02 15:18:06,915 INFO    omnigrab.scheduler: 任务 08c7ec90c7 完成：完成：新下载 0，已存在 10（X / Twitter）
2026-11-02 15:18:07,243 INFO    omnigrab.scheduler: 任务 6badbc101c 完成：完成：新下载 0，已存在 18（Instagram）
2026-11-02 15:18:15,698 INFO    omnigrab.scheduler: 任务 64076f26f9 完成：完成：新下载 0，已存在 52（微博）
2026-11-02 15:18:30,295 INFO    omnigrab.scheduler: 任务 640558b1eb 完成：完成：新下载 0，已存在 16（TikTok）
2026-11-02 15:18:30,296 INFO    omnigrab.gui: 订阅自动更新完成：6 个订阅，新增 0 个文件
2026-11-02 15:48:04,848 INFO    omnigrab.scheduler: 开始任务 6d113a4f71 Threads（https://www.threads.com/@nasa）
2026-11-02 15:48:04,851 INFO    omnigrab.scheduler: 开始任务 b9f0cbcb62 X / Twitter（https://x.com/NASA）
2026-11-02 15:48:04,851 INFO    omnigrab.scheduler: 开始任务 7651af4831 TikTok（https://www.tiktok.com/@nasa）
2026-11-02 15:48:04,853 INFO    omnigrab.gui: 订阅自动更新：已加入 6 个任务
2026-11-02 15:48:04,853 INFO    omnigrab.scheduler: 开始任务 e8cfabf8c9 微博（https://weibo.com/u/2803301701）
2026-11-02 15:48:08,146 INFO    omnigrab.scheduler: 任务 6d113a4f71 完成：完成：新下载 0，已存在 22（Threads）
2026-11-02 15:48:08,147 INFO    omnigrab.scheduler: 开始任务 14568eff84 哔哩哔哩（https://space.bilibili.com/528182630）
2026-11-02 15:48:10,791 INFO    omnigrab.scheduler: 任务 b9f0cbcb62 完成：完成：新下载 0，已存在 10（X / Twitter）
2026-11-02 15:48:10,792 INFO    omnigrab.scheduler: 开始任务 1d4a4778a7 Instagram（https://www.instagram.com/nasa/）
2026-11-02 15:48:12,609 INFO    omnigrab.scheduler: 任务 1d4a4778a7 完成：完成：新下载 0，已存在 18（Instagram）
2026-11-02 15:48:19,158 INFO    omnigrab.scheduler: 任务 e8cfabf8c9 完成：完成：新下载 10，已存在 52（微博）
2026-11-02 15:48:29,490 WARNING omnigrab.scheduler: 哔哩哔哩 限流：120 秒内不再启动新任务（任务 14568eff84）
2026-11-02 15:48:29,490 INFO    omnigrab.scheduler: 任务 14568eff84 失败，平台限流，120 秒后自动重试（1/1）：B站风控拦截了投稿列表请求（HTTP 412）。请稍后再试、降低频率，或在设置中提供 B站 Cookie。
2026-11-02 15:48:33,256 INFO    omnigrab.scheduler: 任务 7651af4831 完成：完成：新下载 0，已存在 16（TikTok）
```

## events.log（节选）

```
2026-11-02 12:43:58.614 prepare: exe C:\Users\lvgua\AppData\Local\Temp\og\soak3\exe\OmniGrab.exe  size=13203778 B  mtime=2026-11-02 02:31:21  FileVersion=0.7.1
2026-11-02 12:44:00.372 prepare: git archive HEAD -> C:\Users\lvgua\AppData\Local\Temp\og\soak3\src (used only by prepare_appdata.py, never run)
2026-11-02 12:44:01.432 prepare: --selfcheck rc=0 {"version": "0.7.1", "variant": "full", "webengine": true, "qt": "6.12.0", "ffmpeg": true, "gallery_dl": "1.32.18", "yt_dlp": "2026.10.26", "python": "3.12.10"}
2026-11-02 12:44:01.712 prepare: effective_proxy (global): None
2026-11-02 12:44:01.714 prepare: proxy_for: {"bilibili": null, "douyin": null, "instagram": null, "threads": null, "tiktok": null, "weibo": null, "x": null}
2026-11-02 12:44:03.067 start: GUI pid 36232 (wrapper cmd 49848)  C:\Users\lvgua\AppData\Local\Temp\og\soak3\exe\OmniGrab.exe --tray; cwd=C:\Users\lvgua\AppData\Local\Temp\og\soak3\exe; APPDATA=C:\Users\lvgua\AppData\Local\Temp\og
2026-11-02 13:14:13.358 ---- phase health0 @ +0.5 h
2026-11-02 13:44:14.079 ---- phase douyin_h01 @ +1.0 h
2026-11-02 13:44:32.400 douyin:   [debug] 抖音接口 /aweme/v1/web/aweme/post/ 需要浏览器内核签名 (Blocked by ArgusSecurityPlugin Uifid Not Found)
2026-11-02 13:44:32.402 douyin:   [info] 启动共享的抖音签名服务（内置浏览器内核，仅首次任务需要等待）…
2026-11-02 13:44:32.404 douyin:   [info] 通过共享的签名服务加载抖音页面（作品列表需要浏览器签名）…
2026-11-02 13:44:32.405 douyin:   [total] {'t': 'total', 'n': 1}
2026-11-02 13:44:32.408 douyin:   [total] {'t': 'total', 'n': 2}
2026-11-02 13:44:32.410 douyin:   [info] 已获取 2 个作品 / 1404
2026-11-02 13:44:32.411 douyin:   [debug] 20260625_7655155412253068587_1.mp4: 25.6 MB，分 4 段并行下载
2026-11-02 13:44:32.412 douyin:   [ok] C:\Users\lvgua\AppData\Local\Temp\og\soak3\dl_dy\h01\douyin\抖漫\20250121_7462316782024445184_1.jpg 
2026-11-02 13:44:32.414 douyin:   [ok] C:\Users\lvgua\AppData\Local\Temp\og\soak3\dl_dy\h01\douyin\抖漫\20260625_7655155412253068587_1.mp4 
2026-11-02 13:44:32.416 douyin:   [done] {'t': 'done', 'ok': 2, 'skip': 0, 'fail': 0, 'incomplete': False}
2026-11-02 13:44:32.446 douyin:   dy_service.log: 13:44:17 抖音签名服务已启动 127.0.0.1:49364 (pid 31584, 空闲 600s 后退出)
2026-11-02 13:44:32.477 dyservice: dy_service.json pid=31584 port=49364 started=13:44:17 alive=True
2026-11-02 13:44:32.700 dyservice: service tree: 2 descendant(s), working set total 1,011 MB
2026-11-02 13:44:32.723 dyservice:   dy_service.log: 13:44:17 抖音签名服务已启动 127.0.0.1:49364 (pid 31584, 空闲 600s 后退出)
2026-11-02 13:44:32.945 dyservice: --dy-service processes on the machine: 1
2026-11-02 13:55:33.147 ---- phase dyservice_h01 @ +1.2 h
2026-11-02 13:55:33.166 dyservice: idle exit expected (OG_DY_IDLE 600 s)
2026-11-02 13:55:33.169 dyservice: no dy_service.json (service not running / exited and cleaned up)
2026-11-02 13:55:33.173 dyservice:   dy_service.log: 13:44:17 抖音签名服务已启动 127.0.0.1:49364 (pid 31584, 空闲 600s 后退出)
2026-11-02 13:55:33.175 dyservice:   dy_service.log: 13:54:30 抖音签名服务退出 (idle, 共处理 2 个请求)
2026-11-02 13:55:33.403 dyservice: --dy-service processes on the machine: 0
```

