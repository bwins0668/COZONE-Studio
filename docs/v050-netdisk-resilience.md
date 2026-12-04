# v0.50.0 — 网盘全家桶 + 网页嗅探探测 + MSE 录制 + 下载韧性（P3a/P5/P6/P3b/c/d/P7）

承接 v0.47（P2 蓝奏）与 v0.48（P3a 夸克/UC 注册）。本版兑现「从 P1 到 P7 全部实现」的授权范围，
并完成前端整合。协议事实来自 Cloudn v1.4.2 静态逆向（AGPL-3.0），全部原创 Python 实现，
关键 file:line 已亲自抽查源码核对（见各节「源码核对」）。

## 一、各阶段交付

### P3a/P3b/c/d 网盘分享（夸克/UC/百度/123/阿里）
- 引擎：`engines/quark_engine.py`（QuarkEngine/UcEngine）、`baidu_engine.py`、`pan123_engine.py`、`aliyun_engine.py`。
- 协议层：`engines/quark.py`、`baidu.py`、`pan123.py`、`aliyun.py`；公共抽象 `engines/netdisk.py`
  （NetdiskResolver/NetdiskHttp/NetdiskFile/NetdiskLink/NetdiskSession）。
- 凭据一律走既有凭据中心 `core/cookies.py`：夸克/UC/百度走 Cookie（`__pus`/`BDUSS`），
  123/阿里走令牌（`login_meta` 的 `authorToken`/`access_token`+`refresh_token`）。
- 百度下载链「转存→取链→即删」自包含；阿里 4011/4012 续期；123 CRC32 签名 + 安卓 UA 取链。
- **源码核对**：百度 `share/verify→BDCLND`、阿里 `auth.alipan.com/v2/account/token` 续期回写新 refresh_token、
  123 `authorToken` 均与 reference 一致；阿里/123 网页令牌存储键经 Cloudn 源码确认
  （`Pan123.swift:15` tokenStorageKey="authorToken"、`Aliyun.swift:19` readScript=localStorage.getItem('token')）。

### P5 通用网页嗅探 + 探测
- `resources/media_observer.js`：HTML 扫描（outerHTML 正则，6MB/10 次上限）+ 最大可见视频自动静音播放。
- `core/media_sniff_probe.py`：HEAD/Range 探测大小/时长/分辨率，HLS 取最高带宽变体，DRM/直播标记，
  正片优先排序（weight=duration×1e9+size），`is_preview`（<30s 或 <2MB）区分预览。
- `gui/media_capture_controller.py`：`start_probe()` 后台线程探测冻结快照、回 GUI 线程按序回发布（无竞态）。
- 前端：候选表「探测大小/时长」按钮；`_format` 显示时长/分辨率（含单 height→「1080p」），
  `_status` 对视频/音频标记「预览片段」（小图片不误标）。

### P6 MSE 录制
- `resources/mse_observer.js`：沿原型链 hook MediaSource/ManagedMediaSource/WebKitMediaSource 的
  SourceBuffer.appendBuffer，整段 base64 经 console 桥回传（1.5MB/段上限），init 段识别/缓存/重发。
- `core/mse_recorder.py`：init 识别（ftyp/moov、EBML）、按轨道聚合、changeType 清空、2GB 上限、run 切分。
- `core/mse_remux.py`：WebM 原样；单视频+音频合并（-c copy -movflags +faststart）；单轨 rebase 时间戳归零。
- `gui/media_capture_browser.py`：MSE 桥（4MB/消息上限）→recorder→stop 时 remux→`recording_saved` 信号。
- 前端：浏览器区「录制播放/停止录制」按钮 + 进度（字节/轨道/上限）+ 保存目录选择。
- ** spike 已验证**：FFmpeg `-c copy` 自动把 fMP4 tfdt 绝对时间戳归零（offset-120s 片段→start=0）。

### P7 下载韧性（调度核心 —— 用户逐字授权「从p1到p7，稳中求进，全部实现，全部授权给你做」）
- **自动换链**：`engines/netdisk.py` `link_refresher` 为六个网盘引擎的每个文件提供刷新钩子；
  `MediaDownloader.add/fetch` 扩展 per-file `refresh`（向后兼容）。被拒过期直链每文件一次重取，
  新旧总长一致才续传、kind 变化全部重来（既有 never-splice 裁决）。`REFUSED_STATUS` 增 412
  （403/410/412；404 仍仅对「带 expire 且已过期」的链接触发，保留 v0.14 冻结契约）。
- **退避/限速**：`core/download_resilience.py` 纯函数（0.8×2^(n-1) 封顶 30s；Retry-After 优先封顶 120s，
  支持秒数/HTTP-date 双格式）；`base.py _retry_sleep` 改指数退避并接收 Retry-After（`_retry_after_of`）。
- **多连接弹性分片**：既有 `MediaDownloader` 并行分片 + 分片级断点续传（.part.json）+ 慢节点换镜像保留；
  新增 `core/range_scheduler.py`（plan/claim/对半偷取/看门狗抢占，纯算法已单元验证）；
  `base.py _chunk` 接入**单 URL 停滞看门狗**：2s 采样、低于 12KB/s 地板、跑≥15s 剩≥128KB → 抢占重连，
  每片≤3 次、冷却 10s（不计失败预算）。填补单链接网盘下载卡死无恢复的缺口。
- **断点续传**：既有 .part/.part.json（count,length）状态、running→paused/interrupted 保留续传点，回归全绿。

### 令牌登录 UX + 续期回写
- `core/cookies.py`：`parse_pan123_token`（去引号/Bearer）、`parse_aliyun_token`（JSON 或裸 refresh_token）。
- **修复真实缺陷**：`META_KEYS` 原不含令牌字段，`read/write_login_meta` 会把 authorToken/access_token/refresh_token
  过滤掉——令牌平台此前无法真正持久化凭据。本版把三字段纳入白名单。
- `gui/login_dialog.py`：pan123/aliyun 探针读 localStorage（authorToken/token），`has_session` 令牌感知，
  保存时解析回写 login_meta；阿里引擎续期后 `_persist_tokens` 回写新令牌（仅变更非空字段，不新建存储、不写日志）。

## 二、红线执行
- 不绕过授权：付费墙/DRM/配额/风控一律不绕；MSE 仅录本地已接收字节，DRM 内容录不到；SAMPLE-AES/非 identity 拒绝。
- AGPL-3.0：只取端点/字段/头部/流程/公开常量与 localStorage 键名，原创实现，无逐行移植。
- 安全模型：远程 playlist/URL/key/license 不进 FFmpeg；只喂本地字节。
- 凭据不新建存储：一律 `core/cookies.py`；用户 cookie/token 不入文档/日志/提交信息。
- pytest 禁网：协议验证走 SiteServer/本地 fixture + 算法单元向量；实网验证待用户真实链接/登录态。
- P7 改调度核心已获用户单独逐字授权（原话见上）。

## 三、验证（真实计数，输出重定向读回）
本版新增测试：
- `test_v049_mse_capture.py` 4（MSE 桥→recorder→remux 真实 FFmpeg 产出可播放）。
- `test_v049_capture_gui.py` 6（start_probe 后台排序回发布/取消非故障/探测按钮/录制按钮状态机）。
- `test_v050_download_resilience.py` 7（退避封顶/Retry-After 双格式/换链裁决）。
- `test_v050_download_resilience_wiring.py` 8（403/410/412 换链/队列 add 换链/link_refresher 绑定/Retry-After/单 URL 看门狗抢占）。
- `test_v050_token_login.py` 5（令牌解析/login_meta 持久化/阿里回写仅变更）。
- `test_v050_capture_display.py` 3（时长/分辨率/预览标记）。

关联回归（串行 -p no:xdist，真实读回；覆盖本轮改动触及的全部区域 + 晚段区域）：
- 下载核心：187 passed 1 skipped（integrity/chunked/youtube_speed/speed_limit/net_wait/disk_guard/v014 refresh 契约）。
- 网盘引擎 + 调度策略：76 passed（v014/scheduler_policy/夸克/百度/123/阿里/蓝奏引擎）。
- 凭据/登录：139 passed。
- 契约门禁（test_contracts_* 全集）：**1150 passed 3 skipped**。
- 控制器/对话框/探测：86 passed；浏览器：19 passed。
- 订阅/任务/调度可靠/限速：113 passed；登录窗/frozen/e2e/引擎解析/错误映射/gdl：254 passed 49 skipped。
- 库/原生探针/login_guard/首登门禁：93 passed；marker_model：69 passed；媒体发现/流：143 passed。
- 晚段 youtube_change/errors/listing/pace + xhs + updater/hardening：216 passed 5 skipped。
- test_theme 单独：10 passed（全量序挂起属既有竞争，见下）。
- ruff：全部改动文件 All checks passed。
- 构建自检：full/lite 均 exit 0；打包产物含 22 平台 + mse_observer.js。
- **全套契约门禁：1150 passed 3 skipped**（test_contracts_* 全集，含 v017 k1/k2/merge 与 v018_merge）。
- ruff：全部改动文件 All checks passed。
- **全量串行套件**：见交付报告（运行中/最终计数以读回为准）。
  - 已知既有门禁问题（非本轮 P1–P7 引入）：`test_theme.py::test_light_and_dark_palettes_differ_and_have_contrast`
    在全量串行序中于 `theme.py:700 app.setStyleSheet` 处与先前测试残留的 library 工作线程竞争而挂起（3 分钟 faulthandler 超时）；
    单独运行 10 项全绿（1.07s），与交接摘要记录的 test_theme 竞争现象一致。个别用例（resource_selfcheck 子进程案、34% 处一例）
    呈「全量序失败、单独运行通过」的测试隔离/顺序依赖特征。最终以 deselect 该挂起用例的全量跑读回失败清单逐项归类。

### 本轮修复的回归与既有契约缺口
- P7 给 `_retry_sleep` 增 `retry_after` 参数并两参调用，6 处测试的单参 mock lambda 会 TypeError——
  已把 mock 签名补为 `lambda attempt, retry_after=None: …`（test_bili_opus / test_contracts_v013 / test_youtube_engine / test_disk_guard / test_net_wait），保留各测试原意。
- `_download` 改为「无 refresh 时按旧三参调用 fetch，有 refresh 才传 refresh」，避免破坏以旧签名 mock fetch 的契约测试
  （test_contracts_v013 侧文件 local 标记、test_dash_pool_shutdown / test_incremental_tiktok / test_youtube_engine / test_downloader 均复绿）。
- 补齐 P3a（v0.48 网盘登录平台）遗留的冻结契约：test_contracts_v014 / test_contracts_v016_core 的 LOGIN_PLATFORMS
  与 web/login 派生表按 v017/v018 既有的「窄声明」先例显式追加 V048_KEYS（不改旧基线类别）。
- 补齐 P2/P3 遗留的 test_contracts_v017_merge 平台窗口用例：urls 字典与 kind 判定纳入 lanzou + 五网盘（分享链接用 single）。

## 四、未验证 / 待用户配合
- 实网验收：需用户提供真实分享链接（蓝奏单文件/文件夹/提取码/ilanzou；夸克/UC/百度/123/阿里分享）与网盘登录态。
- 令牌网页捕获：需用户在登录窗口真实登录 123/阿里（localStorage 键已源码核对，捕获逻辑已单元验证）。
- 弹性「对半偷取」运行时并入持久分片表：range_scheduler 算法已交付并单元验证；
  看门狗抢占已并入真实引擎；对半偷取与 .part.json 持久表的深度合并属后续可选增强（当前并行分片+慢节点切换+续传已覆盖多连接韧性）。

## 五、提交与打包
- 工作区混有 v0.45/46 未提交内容；**提交策略由用户决定**，不擅自 git add -A / commit。
- ship.ps1 需干净 commit（git archive）；便携 ZIP/桌面快捷方式待提交决策后执行（build.ps1 可从工作树构建）。
- **资源清单整合（本轮修复）**：`media_observer.js` 因 P5 改动、`mse_observer.js` 为 P6 新增，
  二者须同步打包/自检引脚，否则构建拒绝或浏览器能力被自检禁用：
  - `assets/native/mihomo/distribution.json` runtime_files：更新 media_observer.js 的 sha256/bytes，新增 mse_observer.js 行。
  - `tools/v026_native_assets.py` RUNTIME_PATHS、`tests/test_v027_packaging.py` MEDIA_ASSETS：纳入 mse_observer.js。
  - `omnigrab/__main__.py` MEDIA_ASSET_SHA256：更新 media_observer.js 运行时自检哈希。
  - 自检 worker 的 RESOURCE_FILES（冻结 11 项）不含 mse_observer.js（MSE 为可选能力，浏览器按需加载），不改其计数契约。
  - 已直接调用 `packaging_inputs` 核验：17 项输入收集成功、清单与 RUNTIME_PATHS 一致、两脚本均被收集。
- **构建与便携包（已完成，build.ps1 从工作树构建，未提交）**：
  - full/lite 自检均 exit 0：version 0.50.0；full webengine=true、browser_media_capture=true；
    media_observer.js valid（新哈希 9afa1893…）、observer_protocol/static_parsers/capability_catalog/browser_api 全 true、issues=[]；
    native-probe js full/lite ok=true（deno 2.9.8）。lite webengine=false（精简版无浏览器，符合预期）。
  - 便携 ZIP 已放入桌面 `OmniGrab 便携测试包/v0.50.0/`，附 SHA256SUMS.txt 与测试说明.txt：
    - full `OmniGrab-win64-v0.50.0.zip` 263983825 B，SHA256 cee0d343fd60cca581f1159dfee3e8300ad1817cbaae7874277f8d87ca064a63
    - lite `OmniGrab-win64-lite-v0.50.0.zip` 150194773 B，SHA256 9b36aced08e382e4b0f8c8211995876e5e42e726844f3c85fc6b71880855a159
  - 桌面快捷方式「OmniGrab 最新版.lnk」已更新、「OmniGrab v0.50.0.lnk」已新建，均指向
    `%LOCALAPPDATA%\Programs\OmniGrab-v0.50.0\OmniGrab\OmniGrab.exe`（读回核对目标与工作目录一致；旧 v0.46 快捷方式保留）。
  - 已解包核验产物：support-summary.json 含 22 平台（lanzou/quark/uc/baidu/pan123/aliyun 均在），mse_observer.js 已随包。