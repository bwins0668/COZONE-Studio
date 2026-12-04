# COZONE v0.82.0 便携版使用与测试说明（直播深度体验与自愈闭环）

使用 Windows 64 位电脑，将整个 ZIP 解压到一个可写目录。进入解压后的 `COZONE` 文件夹：

- **日常使用**：双击 `COZONE.exe`，无需安装 Python。
- **隔离外测模式**：双击 `Start-COZONE-Test.cmd`，使用独立的测试配置、下载目录与记录，不影响日常配置。

`COZONE.exe`、`_internal` 和 `Start-COZONE-Test.cmd` 必须保持在同一目录。建议先退出旧版，再解压新版。

在 ZIP 所在目录的 PowerShell 中核对完整版与精简包（哈希应与随包的 `SHA256SUMS.txt` 完全一致）：

```powershell
Get-FileHash -LiteralPath .\COZONE-win64-v0.82.0.zip -Algorithm SHA256
Get-FileHash -LiteralPath .\COZONE-win64-lite-v0.82.0.zip -Algorithm SHA256
```

## COZONE v0.82.0 核心体验清单

1. **悬停/聚焦/下一台预热秒切（目标 ≤2 秒）**：
   - 在频道列表悬停、键盘移动焦点或切换频道后，后台自动预热目标频道与下一候选频道：Master 清单自动优选 1080P H.264 变体并预取最新 2 个切片（fMP4 流同步预取 `#EXT-X-MAP` 初始化片）。
   - Live Media Playlist 严格保持零内存缓存（`Cache-Control: no-store, no-cache`），切台时复用已预热的本地代理路由与切片缓存，减少冷启动等待。
   - 外测建议：在精选频道列表中悬停 1 秒后单击切台，或在播放中按 `N` / `P` 连续换台，体验切台速度并按 `I` 观察预取命中率。
2. **分级起播看门狗 + 自适应卡顿阈值 + 三级自愈闭环（≤15 秒）**：
   - 起播看门狗按链路分级：直播直连 8s、开启直播代理 12s、同线重试 4s（影院点播保持 12s）。
   - 播中卡顿阈值根据上游 `EXT-X-TARGETDURATION` 自适应调整，并在代理连续出现切片错误时触发快速失败感知；上游发生 `EXT-X-MEDIA-SEQUENCE` 序号回滚时，代理自动注入 `#EXT-X-DISCONTINUITY` 避免解码器卡死。
   - 遇到播中停顿或解码异常，自动执行三级自愈：`同线重连 → FFmpeg 零落盘 /remux 兼容通道 → 自动切换同台备用线路`（全程 ≤15 秒，需保持「自动换台」开启）。
3. **EPG 实时节目单、台标与频道详情卡（Design #02 单色 + `#22D3EE`）**：
   - 后台流式拉取公开 XMLTV 节目单并落盘缓存（TTL ≥ 6 小时），支持简繁归一化与精选台别名匹配；离线或暂无节目单时平稳降级显示「暂无节目单」，不阻塞切台与列表渲染。
   - 虚拟化频道行展示单色台标占位/台标、当前节目名称、播放进度条与「需代理」提示徽标；右侧舞台区新增当前/下档节目条与频道详情卡（分辨率 / 码率 / 延迟 / 线路状态）。
4. **多备用源池扩充与低频有界健康刷新**：
   - 精选源池新增/补强多备用线路：CNA 亚洲新闻台（三线）、Arirang TV 阿里郎（三线）、Euronews 欧洲新闻（双线）、QVC 日本 1080P、ABC News Live 1080P、DW 德国之声等实测滑窗推进频道。
   - 后台采用低频有界健康刷新，连续播放或探测失败的频道按 `fail_count` 自动降权沉底，确保首屏始终置顶高可用频道。
5. **本地代理与安全边界不降级**：
   - 「直播代理」开关复用用户自配 HTTP/SOCKS 代理，逐跳校验公网目标地址（重定向到内网/回环/元数据地址均直接 403 拦截），未装 PySocks 时明确提示，FFmpeg 兜底通道同步透传 HTTP 代理。

## 本机实测验收记录（2026-11-29，Windows 11 / 24 逻辑核心 / Python 3.12 / PySide6 6.12）

- **精选频道探活预算**：43 个精选频道全量探活 **4.77 秒** 完成（目标 <6 秒），42/43 可达。
- **预热命中换台耗时实测**（offscreen `QMediaPlayer` + `LocalCinemaProxy`，预热复用 `reused_prewarm=True`）：
  - CNA 亚洲新闻台：**0.47 秒**（`seg_hits=2`）✓
  - NHK WORLD-JAPAN（fMP4/CMAF）：**0.97 秒**（`seg_hits=6`）✓
  - TVBS-Asia 1080P：**2.80 秒**（`seg_hits=2`）；3 台平均 **1.41 秒**（≤2 秒目标）。
- **≥10 分钟 3 台并发连续播放 Soak**（同一进程经 `LocalCinemaProxy` + `QMediaPlayer` 并发播放 605 秒）：
  - CNA 亚洲新闻台：推进 **+603.2 秒**，最大停顿 **0.0 秒**，**0 错误** ✓
  - NHK WORLD-JAPAN：推进 **+603.2 秒**，最大停顿 **0.0 秒**，**0 错误** ✓
  - TVBS-Asia 1080P：推进 **+577.5 秒**，最大停顿 **6.8 秒**，**0 错误** ✓
  - 期间代理统计：`seg_hits=209`，`meta_hits=0`（Live 清单 10 分钟零内存缓存契约保持）。
- **≥10 分钟直播录制 MP4 与 FFmpeg 全片校验**：
  - 民视新闻台经 `LocalCinemaProxy` + `LiveMP4Recorder` 连续录制 **610.1 秒**，生成 **190.75 MB** 分片安全 MP4；
  - 内置 FFmpeg 7.1 探测时长 **616.2 秒**（`1920x1080 H.264 2464 kbps + AAC 128 kbps`），`ffmpeg -v error -i <mp4> -f null -` 全片零错误解码通过，且 `QMediaPlayer` 实测加载播放正常（`has_video=True, errors=[]`）✓
- **EPG 真实覆盖率与磁盘缓存实测**：
  - 真实拉取社区 XMLTV 源（`broadcastatlas.com` + `epg.pw` TW/HK/SG/JP）耗时 **5.16 秒**；
  - 精选 43 台实测匹配有效节目单 **35 / 43（81.4% ≥ 80%）**，磁盘缓存 TTL = 6 小时（21600s），离线自动降级「暂无节目单」。
- **澳门/香港代理路径与 8.8s 滑窗复核**：
  - 本机无配置代理（直连出口），对 27 条港澳与备用候选执行 4×2.2s（≥8.8s）滑窗实测：CNA CloudFront 1080P（218ms）、QVC 日本 1080P（359ms）、Arirang EdgeSuite ch01（156ms）、ABC News Live 1080P（360ms）、Euronews 备用线（436ms）、DW 德国之声（531ms）6 条通过并纳入精选；澳门 TDM 全系超时、莲花卫视分片 403、RTHK 31~35 / HOY 403 均如实保持地区限制边界。
  - `trusted_proxy` 经本地 `threading` HTTP + `CONNECT` 代理服务器离线全分支回归通过（正常转发、302 重定向逐跳公网校验拦截 `127.0.0.1`/`10.0.0.1`/`169.254.169.254`、私网目标/子切片 403、旧 `public_only+proxy` 拒绝、SOCKS 缺 PySocks 报错、FFmpeg remux 代理透传）。
- **专项与契约回归套件**：
  - `tests/test_v082_live_experience.py`（12 项全离线：预热/分级 watchdog/自适应 stall/序号回退与三级自愈 ≤15s/EPG 与 offscreen UI/HTTP CONNECT 代理 fixture）+ Live/Cinema/构建/自检目标套件共 **281 passed, 0 failed**；
  - 完整 `tests/test_contracts_*.py` 契约全集：**1150 passed, 3 skipped, 0 failed**。
- **全量回归套件**：24 路并发隔离全量运行全部 **638 / 638 测试模块 100% 通过**（12,551 passed, 0 failed, 81 skipped；0 项 v0.82 回归，含全量 11 个时序/压测模块低争用复核全绿，并同步修复 17 个历史遗留离线测试隔离与断言偏差）。

## 已知限制（诚实边界）

- 澳门 TDM 全系与莲花卫视在无澳门本地出口环境下仍持续超时或冻结，v0.82 精选暂不收录澳门直连台；「中国澳门」地区聚合源仍可按需加载，可用性取决于网络与发布方状态。
- 香港 RTHK 32~35 与 HOY TV 在无香港本地出口或代理环境下返回 HTTP 403（地区限制），RTHK 31 滑窗推进较慢仍仅作备用线；本软件不绕过地区限制。
- 公开直播源与社区 XMLTV 节目单可用性由外部发布方与当前网络环境决定，检测结果与节目单覆盖率并非永久保证；海外频道连通率可通过开启「直播代理」并配置自有代理改善。
- 不绕过付费墙、DRM、登录或地区限制；直播代理仅复用用户在设置中自行配置的代理，且所有目标均强制公网 SSRF 校验。
