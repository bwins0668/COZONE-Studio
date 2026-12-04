# 抖音签名服务空闲内存（v0.8，F11）

问题：soak 1 / soak 2 里签名服务（`--dy-service` + QtWebEngineProcess）空转 10 分钟占 0.87–1.21 GB（F11）。
目标：一次主页列表之后空闲时整棵进程树 < 400 MB，签名和页面滚动列表不能坏。

## 结论

| | v0.7.1 | v0.8 |
|---|---|---|
| 空闲时进程树私有字节（滚动列表后） | **1255 MB 起，并且一直涨**（60 s 内 +310 MB，约 5 MB/s） | **112 MB**（列表结束 45 s 后） |
| 空闲时进程树工作集 | 1429–1546 MB | **249 MB** |
| 空闲退出 | 600 s | 180 s（之后 0 MB） |
| 释放后的下一个请求（打开页面 + 1 页签名接口） | —（页面一直在） | 8.7 s |
| 冷启动（启动服务 + 打开页面 + 1 页接口） | 8.1–11.8 s | 8.9 s |
| 签名接口 / 页面滚动 | 21 / 21（登录墙） | 21 / 21（登录墙） |
| `--cli <抖音主页> --max 3` | — | 退出码 0、15 s、3 个文件（1 jpg + 2 mp4，46 MB） |

做法：列表结束后空闲 `OG_DY_RELEASE`（默认 45 s）就把隐藏浏览器整个关掉（`DyService._release`，`close`
模式），渲染进程（0.6–1.3 GB）随之退出，服务进程本身降到约 105 MB；下一个请求自动重建浏览器并重新加载页面，
仍持有旧 `ready_url` 的客户端发来的 `get_json` 由服务端先重开上次的页面再签名（`DyService._restore`）。
空闲 180 s（原 600 s）后整个服务退出。因为释放后再请求（8.7 s）和冷启动（8.9 s）几乎一样贵，进程留着没有收益，
所以把退出时间缩短到 180 s 不会让任务变慢。

## 测量方法

`tests/tools/dy_mem_probe.py`（不被 pytest 收集）：从源码启动 `python -m omnigrab --dy-service`，`APPDATA`
重定向到 `%LOCALAPPDATA%\Temp\og\dymem\appdata`；按 `douyin_engine` 的调用顺序对 `PROBE_PROFILE["douyin"]`（匿名，
无 cookies）执行 `open` → 签名的 `/aweme/v1/web/aweme/post/`（翻页到 40 条或接口结束）→ `list_begin / list_next`
（到 40 条或登录墙）→ `list_end`；然后每 2 s 用 Toolhelp + `GetProcessMemoryInfo` 采样一次服务进程树（venv 启动器桩、
解释器、QtWebEngineProcess 子进程、conhost）的私有字节（PrivateUsage）和工作集，采 40–70 s；可选 `--after-release`
（空闲后再请求一次）和 `--restart`（停掉后冷启动一次）。变体用 `--env K=V` 选择。单位 MiB；"空闲均值"取后一半采样。

```powershell
$env:PYTHONPATH = "<root>"
& $py -X utf8 tests\tools\dy_mem_probe.py --label 基线 --env OG_DY_RELEASE=0 --env OG_DY_BLOCK=none --json-out runs.jsonl
& $py -X utf8 tests\tools\dy_mem_probe.py --label 默认 --idle 70 --after-release --restart --json-out runs.jsonl
& $py -X utf8 tests\tools\dy_mem_probe.py --table runs.jsonl
```

本机匿名接口这几天只给 21 条（不是 README 里的 44 条），页面自身的第一页也是 21 条并立刻出现"登录后查看更多作品"，
所以"滚动条数"在所有成功的运行里都是 21（+ 登录墙），这是服务端限制，不是这里的改动造成的。

## 每个想法的结果（2026-11-02，同一台机器、同一主页）

### 原始数据

| 变体 | 启动→就绪 s | API 条数 | 滚动条数 | 滚动 s | 滚动后私有 / 工作集 MB | 空闲私有 均值 / 末值 MB | 空闲工作集 均值 / 末值 MB | 空闲后再请求 s | 冷重启→就绪 s |
|---|---|---|---|---|---|---|---|---|---|
| v0.7.1 基线（不释放、不拦截） | 8.14 | 21 | 21 (墙) | 7.17 | 1059 / 1283 | 1255 / 1308 | 1429 / 1546 | — | — |
| v0.7.1 基线（第一次，含冷重启） | 8.70 | 21 | 21 (墙) | 8.42 | 1161 / 1397 | 1342 / 1391 | 1504 / 1570 | — | 11.84 |
| (4) 拦截 image,media,font（不释放） | 7.52 | 21 | 21 (墙) | 7.12 | 1123 / 1298 | 1311 / 1372 | 1381 / 1468 | — | — |
| (5) 空闲 20 s 释放 `close` | 6.61 | 21 | 21 (墙) | 6.73 | 1095 / 1279 | 116 / 116 | 250 / 250 | 8.69 | 8.53 |
| (5) 释放 `blank`（about:blank + clearHttpCache） | 6.94 | 21 | 21 (墙) | 7.25 | 1098 / 1285 | 1020 / 999 | 1173 / 1146 | 10.55 | — |
| (6) 释放 `freeze`（隐藏视图 + Frozen） | 11.36 | 21 | 21 (墙) | 7.91 | 1096 / 1263 | 1197 / 1196 | 1262 / 1261 | 7.23 | — |
| (6) 释放 `discard`（隐藏视图 + Discarded） | 11.39 | 21 | 0 * | 40.45 | 1187 / 1235 | 365 / 282 | 425 / 343 | 8.12 | — |
| (2) F0 现有 flags + 20 s close | 11.14 | 21 | 0 * | 39.89 | 1186 / 1229 | 224 / 108 | 343 / 243 | 11.23 | — |
| (2) F1 +`--disable-gpu-compositing --disable-software-rasterizer` | 10.98 | 21 | 0 * | 38.27 | 1187 / 1236 | 227 / 111 | 335 / 235 | 10.31 | — |
| (2) F2 +`--renderer-process-limit=1 --disable-extensions --disable-features=BackForwardCache,MediaRouter,…` `--disk-cache-size=16M` | 10.86 | 21 | 0 * | 39.77 | 1217 / 1243 | 224 / 106 | 321 / 218 | 11.56 | — |
| (2) F3 +`--js-flags=--lite-mode,--max-old-space-size=256` | — | — | — | — | — | — | — | — | — |
| (2) F4 +`--single-process` | 11.75 | 21 | 0 * | 38.33 | 1139 / 1132 | 831 / 781 | 977 / 950 | 23.5 † | — |
| F5 视图 1024×640 + 20 s close | 6.91 | 21 | 21 (墙) | 7.91 | 1029 / 1171 | 219 / 118 | 344 / 254 | 6.83 | — |
| **v0.8 默认（45 s close + 拦截 media，180 s 退出）** | 6.97 | 21 | 21 (墙) | 7.30 | 1004 / 1259 | 421 ‡ / **112** | 576 ‡ / **249** | 8.69 | 8.86 |

\* 页面自身的第一页作品列表连续 3 次 `Sign Invalid`（`list_begin` 的已有重试也失败），40 s 后滚动以 0 条结束；
这在本轮里时有时无、成簇出现（F0→F2 连续三次，随后 F5 / blank / freeze 又都成功），未改动的 v0.7.1 进程内
`DyBrowser` 也复现过（不装任何过滤器），与 flags 无关，判断为匿名 IP 在短时间内反复加载页面触发的风控。
没有做改动的代码路径（`_JS_HOOK` / `__ogReady`）照旧。

† 释放（关闭浏览器）时服务进程崩溃，客户端"连接中断 → 重新连接"后由新服务完成。

‡ 70 s 采样里前 45 s 页面还在（释放前约 1.0–1.2 GB），所以"均值"偏高；释放后恒定 112 / 249 MB。

### 逐项判断

| # | 想法 | 结果 | 保留？ |
|---|---|---|---|
| 1 | 空闲退出 600 → 180 s | 释放后进程只剩 ~112 MB；冷启动 8.5–8.9 s 与"释放后再请求"8.7 s 相同（页面加载占绝大部分，服务本身 0.4 s 起来），所以早退出没有代价 | **保留**（`DEFAULT_IDLE = 180`，`OG_DY_IDLE` 仍可改） |
| 2a | `--disable-gpu-compositing --disable-software-rasterizer` | 签名、渲染都正常，内存与 F0 在噪声内（±5 MB） | 不保留（没收益） |
| 2b | `--renderer-process-limit=1`、`--disable-features=BackForwardCache,MediaRouter,OptimizationHints,Translate,SpareRendererForSitePerProcess,AudioServiceOutOfProcess`、`--disable-extensions`、`--disk-cache-size` | 本来就只有 1 个渲染进程 + 1 个 utility，没有可省的；内存在噪声内 | 不保留 |
| 2c | `--js-flags=--lite-mode,--max-old-space-size=256` | **页面加载超时**（抖音 SDK 初始化不完，`sdk` 一直为假） | 拒绝（会坏） |
| 2d | `--single-process` | 关闭浏览器时整个服务崩溃；页面所有内存留在服务进程里无法释放（空闲 780 MB） | 拒绝（会坏） |
| 2e | `--mute-audio`、`--disable-gpu` | 已有 | 维持 |
| 3 | Profile：`MemoryHttpCache` + 16 MB 上限、关拼写检查 | 本来就是 off-the-record（内存缓存），测不出差别；无害 | 保留（防御性，`OG_DY_CACHE_MB`） |
| 4 | `QWebEngineUrlRequestInterceptor` 拦截图片 / 媒体 / 字体 | 过滤器生效（一次页面加载拦下 ~160 张图、~250 个字体、2–4 个媒体请求），**内存不降**（1311 vs 1255 MB，噪声内）：渲染进程的 0.6–1.3 GB 是 152 个脚本的执行堆和页面本身，不是图片 | 只保留 **media**（视频 / 音频永远用不上，避免自动播放的分片下载），图片 / 字体放行，让页面尽量接近真实浏览器（`OG_DY_BLOCK` 可改） |
| 5 | 列表后 about:blank + `clearHttpCache()` | 同一个渲染进程不归还内存：1098 → 1000 MB | 拒绝（保留为 `OG_DY_RELEASE_MODE=blank` 便于复测） |
| 5' | 空闲后关闭整个浏览器（视图 + 页面 + profile） | 渲染进程退出，服务进程 300 → 105 MB，整棵树 **112–116 MB / 249 MB**；下一次请求自动重建 + 重开页面 | **保留**（默认 `close`，`OG_DY_RELEASE=45`） |
| 6 | `setLifecycleState(Frozen)` | Qt 要求视图不可见，隐藏后才生效；冻结只是停止增长（1197 MB 不再涨），不释放 | 拒绝 |
| 6' | `setLifecycleState(Discarded)` | 释放渲染进程：282 MB / 343 MB，比 `close` 多 170 MB（浏览器侧页面对象仍在） | 不作默认（`OG_DY_RELEASE_MODE=discard` 可选） |
| — | 视图 1440×900 → 1024×640 | 活跃时 −70 MB（噪声级），空闲时无差别；改变布局对登录后的滚动有风险 | 不保留（`OG_DY_VIEW` 可改） |

另一个之前没注意到的事实：v0.7.1 的页面在"空闲"时**一直在长**——滚动列表之后 60 s 内私有字节 +310 MB，
这就是 soak 里 10 分钟后 1.07–1.21 GB 的来源；释放页面同时也解决了这个增长。

## 行为细节（`omnigrab/engines/dy_service.py`）

- `DyService(release=…)` / `OG_DY_RELEASE`（秒，0 = 不释放）；`OG_DY_RELEASE_MODE` = `close`（默认）/ `blank` / `freeze` / `discard`。
- 有页面滚动会话（`list_begin` 之后、`list_end` 之前）时至少等 120 s 才释放；释放会结束该会话（之后的
  `list_next` 报"页面滚动列表尚未开始"，引擎保留已获取的作品并提示）。
- 释放只发生一次，直到下一个请求；`ping` 多了 `released` / `n_released`。
- 释放后 `ping` 的 `ready_url` 为空，新客户端会正常 `open()`；老客户端直接 `get_json` 时服务端先重开上次的页面
  （同一代理 / cookies）。
- 服务日志：`空闲 45s，已释放隐藏页面以节省内存（close），下次请求时重新加载` / `重新加载空闲时释放的页面 …`。

实测（`--cli`，13:16:06 启动 → 13:16:15 最后一个请求 → 13:17:00 释放 → 13:19:15 `idle` 退出，状态文件自删）。

## 复现

```powershell
$py = "$env:LOCALAPPDATA\Temp\og\venv\Scripts\python.exe"; $env:PYTHONPATH = "<root>"
& $py -X utf8 tests\tools\dy_mem_probe.py --label 默认 --idle 70 --after-release --restart --json-out final.jsonl
# 其它变体：--env OG_DY_RELEASE=0 --env OG_DY_BLOCK=none（v0.7.1 行为）
#           --env OG_DY_RELEASE_MODE=blank|freeze|discard
#           --env "QTWEBENGINE_CHROMIUM_FLAGS=--disable-gpu --mute-audio ... --renderer-process-limit=1"
```

脚本只测量、只停止自己启动的服务（同一个 APPDATA；进程树以自己 Popen 的 pid 为根）。
