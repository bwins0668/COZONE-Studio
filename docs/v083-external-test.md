# COZONE v0.83.0 便携版使用与测试说明（全域净源、GitHub 在线自更新与极简视觉统一）

使用 Windows 64 位电脑，将整个 ZIP 解压到一个可写目录。进入解压后的 `COZONE` 文件夹：

- **日常使用**：双击 `COZONE.exe`，无需安装 Python。
- **隔离外测模式**：双击 `Start-COZONE-Test.cmd`，使用独立的测试配置、下载目录与记录，不影响日常配置。

`COZONE.exe`、`_internal` 和 `Start-COZONE-Test.cmd` 必须保持在同一目录。建议先退出旧版，再解压新版（或直接在旧版中点击左侧导航栏「更新」自动升级）。

在 ZIP 所在目录的 PowerShell 中核对完整版与精简包（哈希应与随包的 `SHA256SUMS.txt` 完全一致）：

```powershell
Get-FileHash -LiteralPath .\COZONE-win64-v0.83.0.zip -Algorithm SHA256
Get-FileHash -LiteralPath .\COZONE-win64-lite-v0.83.0.zip -Algorithm SHA256
```

## COZONE v0.83.0 核心体验清单

1. **GitHub Releases 在线一键自更新**：
   - 左侧导航栏在「账号」与「设置」上方新增「更新」按钮（启动 6 秒后静默检查更新，发现新版本自动亮起角标）；设置页同步提供「检查客户端更新 (GitHub)」入口与命令面板快捷项。
   - 自动识别当前运行变体（Full / Lite）并允许手动切换；GitHub API 遭遇 403/429 限流时自动降级解析 GitHub 网页 Release 与 `expanded_assets`。
   - 全流程安全门禁：仅允许 GitHub 官方 HTTPS 域名（逐跳重定向 SSRF 校验）、强制验证 `SHA256SUMS.txt`、防 ZipSlip 路径穿越解压、解压后自动执行新版 `COZONE.exe --selfcheck` 核对版本号，验证通过后自动重启替换（标准安装目录同步刷新桌面快捷方式与 NTFS LZX 透明压缩；自定义便携目录采用 `_bak` 原子替换与异常回滚）。
2. **全界面单色矢量图标统一（告别彩色系统 Emoji）**：
   - 清理工作区切换弹层 `COZONE 采集` 的蓝色 `⬇` Emoji 与直播页按钮上的 `📺 / 📡 / ⚡ / 🌐`，全面切换为 24×24 单色描边 SVG 矢量图标，深浅主题自动适配。
   - 左侧导航栏「直播」（`tv`）与「频道」（`radio`）图标彻底区分，不再出现重复图标。
3. **台港澳命名归一、澳门官方兜底与中英双语本地化**：
   - 地区芯片与元数据统一为 `台湾`、`香港`、`澳门`，并严格保留 `中国大陆 · 卫视` 与 `中国大陆` 不变；新增 `normalize_region_name()` 兼容历史缓存与公开 M3U 国家码。
   - 澳门地区内置「澳广视 TDM 官方直播」与「澳门莲花卫视官网」官方网页兜底入口，点击「澳门」即刻可用。
   - 新增 `localize_channel_name()` 将常见英文频道名（如 `Zhejiang Satellite TV`、`Hunan Satellite TV`、`Dragon TV` 等）自动中文化显示并保留英文搜索与 EPG 别名映射；自动过滤非直播循环片段，并在无公网 IPv6 出口环境下自动跳过纯 IPv6 死链。
4. **全域净源扩充、≤2s 死链快败与 4 跳连续容灾**：
   - 经 4×2.2s（≥8.8s）滑窗实测扩充中国大陆央视/卫视及台湾、香港、日本、韩国、国际可用源池。
   - 首帧加载期间若代理检测到清单 403/404/410/5xx 或网络异常，在 ≤2 秒内触发快速失败，不再等待完整看门狗；「自动换台」升级为最多 4 跳连续容灾（同台备用 → 同地区已验证 → 同分类已验证 → 全局已验证）。
   - 智能优先探活前 72 个核心频道，新增视口滚动 250ms 防抖懒探活（自动补测当前可见未知频道）与一键「隐藏失效」开关。
5. **频道详情卡元数据拆分与实时回写**：
   - 本地代理实时记录 Master 优选 `selected_bandwidth_bps` 与分片实测 `measured_bitrate_bps`，右侧详情卡「分辨率」仅展示纯净分辨率与编码（如 `1080P · H.264`，不再混入预取进度），「码率」真实展示 `Mbps / kbps` 并回写健康库刷新频道列表徽标。

## 本机实测验收记录（2026-11-29，Windows 11 / 24 逻辑核心 / Python 3.12 / PySide6 6.12）

- **全域净源 4×2.2s（≥8.8s）滑窗核验与频道池扩充**：
  - 24 路并发实网滑窗探活新验证 **126 条**公网 IPv4 活跃直连流（跳过纯 IPv6、私网/回环与非直播循环片段，逐条验证 `EXT-X-MEDIA-SEQUENCE` 推进或 TS `0x47` / fMP4 字节推进）：中国大陆 73 条（CCTV-1..17 / 5+ / 8K / CGTN + 湖南/江苏4K/东方4K/广东/北京/深圳/安徽/河北/湖北/河南/吉林/黑龙江/广西/海南/陕西/山西/厦门卫视）、韩国 14 条、国际 13 条、香港 9 条、日本 9 条、台湾 4 条、新加坡 4 条。
  - 合入后：`FEATURED_LIVE_CHANNELS = 62`（62 个唯一台，较 v0.82 的 43 台显著扩充且 EPG 覆盖率 ≥80%）、`MAINLAND_VERIFIED_CHANNELS = 52`（前置注入 `cn` 中国大陆 · 卫视源）、`REGIONAL_VERIFIED_CHANNELS = 24`（台 2 / 港 5 / 日 7 / 韩 4 / 新 2 / 国际新闻 4）、`MACAU_OFFICIAL_CHANNELS = 2`（澳广视 TDM 与莲花卫视官方网页兜底前置注入 `mo` 澳门源）。
- **专项与契约回归套件**：
  - `tests/test_v083_update_and_live.py`（10 项全离线：地区命名归一与澳门官方兜底、中英双语本地化与 EPG 别名命中、零彩色 Emoji 单色 SVG 图标校验、左侧导航栏「更新」按钮位置/角标与 `AppUpdateDialog` 离屏冒烟、GitHub API + 403 网页限流降级、SSRF 非 GitHub 域名拦截、SHA-256 校验失败拒绝、ZipSlip 路径穿越拦截、`--selfcheck` 版本门禁、标准/便携模式 `dry_run` UTF-8-BOM PS1 生成、直播 ≤2s 死链快败、4 跳连续自动换台与详情卡分辨率/码率拆分）+ Live/Studio 目标回归共 **168 passed, 0 failed**；
  - 完整 `tests/test_contracts_*.py` 契约全集：**1,150 passed, 3 skipped, 0 failed**。
- **24 路并发隔离全量回归套件**：
  - 全部 **639 / 639 测试模块 100% 通过**（**12,419 passed, 0 failed, 81 skipped, 0 errors**，含 11 个 CPU/时序敏感模块 Wave-2 串行复核全绿，0 项 v0.83 回归）。

## 已知限制（诚实边界）

- 公开直播源与社区 XMLTV 节目单可用性由外部发布方与当前网络环境决定，检测结果与节目单覆盖率并非永久保证；海外频道连通率可通过开启「直播代理」并配置自有代理改善。
- 澳门 TDM 与香港部分官方台（如 RTHK 32~35 / HOY TV）受地区出口策略限制，软件不绕过地区限制，澳门区提供官方网页直播入口以便按官方条件观看。
- 在线自更新依赖可访问 GitHub Releases（支持复用软件内已配置的 HTTP/SOCKS 代理），不绕过任何付费墙、DRM、登录或地区限制。
