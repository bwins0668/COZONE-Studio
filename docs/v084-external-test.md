# COZONE v0.84.0 外部验收与智能增量回归报告

## 版本与基线信息
- **版本号**：`v0.84.0`（`omnigrab/__init__.py`）
- **基线提交**：`90d92ec60ec49c1990ca8a4dbded0865620209a2`（v0.83.0）
- **变更文件数**：45 个文件（含 8 大功能支柱新增/更新模块、智能增量回归脚本与 v0.84 专项回归测试）
- **安全与冻结契约检查**：
  - `requirements.lock.txt`（18 项依赖锁）未改动
  - `omnigrab/core/resource_direct_selfcheck.py` 未改动
  - 直播 Live Media Playlist 零缓存契约（`Cache-Control: no-store, no-cache`、`meta_hits == 0`）与 SSRF 逐跳公网校验全面保留

## 智能增量回归门禁（`scripts/smart_test_gate.py`）实测数据
- **运行命令**：
  ```powershell
  python scripts/smart_test_gate.py --base 90d92ec60ec49c1990ca8a4dbded0865620209a2 --workers 24
  ```
- **AST 逆向依赖图筛选结果**：
  - 仓库测试模块总数：**658**
  - 受本次变更影响 + 新增/变更测试 + 核心门禁（`test_build_environment.py`、`test_v029_resource_direct_selfcheck.py`、`test_contracts_local.py`）：**185** 个模块
  - 跳过未触及历史模块：**473** 个模块
- **执行结果与耗时**：
  - 首次全量受影响集冷跑（24 并发独立隔离进程）：**147.29s**（定位并协同修复 `cinema_proxy.py` 小清单 35% 护栏、`window.py::_refresh_mini_player` 音乐工作区隐藏逻辑及 7 处 v0.84 新结构历史断言）
  - 最终增量复核运行：**185/185 通过，0 失败，总耗时 24.93s**（其中 162 个依赖指纹未变绿灯模块命中 `.v081-scratch/pytest_pass_cache.json` 以 0.00s 跳过，23 个新改/关联模块实时并发执行全绿）

## 8 大核心支柱离线专项覆盖（`tests/test_v084_flagship.py` — 8/8 通过）
1. **主机感悬停引擎与 0% 静默 CPU**：验证 `paint_console_hover`（暗/亮主题、聚焦环、按压态）、`studio_theme.motion_feel`（`fluid` / `snappy` / `reduced`）及 `ConsoleHoverController` `PhysicsSpring` 收敛与隐藏后零占用。
2. **四工作台「COZONE 音乐」与 `@property` 惰性挂载**：验证 `WorkspaceSwitcherPopover._MODULES` 顺序（`cinema / live / music / grab`）、`StudioWindow` 冷启动不构造后台重型页、首次访问透明挂载、`OmniBar.music_search_requested` 与采集发现页 3 分区收口（`magnet / netdisk / ebooks`）。
3. **Hi-Res 模板引擎、cnhires 规范化与无损串流代理**：验证 `canonicalize_cnhires_url`、`CNHIRES_TEMPLATE`、`HiResTemplateStore` 持久化、`parse_album_detail_with_template`、`prepare_auto_download`、`inspect_remote_zip_tracks`（Range EOCD 解析）、`resolve_direct_hires_stream` + `LocalCinemaProxy.register_audio_stream`（HTTP 206 Partial Content）及 SQLite WAL `MusicLibraryStore` + `.lrc` 歌词解析。
4. **点播 HLS 净流去广告与外挂字幕同步**：验证 `rewrite_m3u8_manifest` 跨域名 `#EXT-X-DISCONTINUITY` 插播广告剔除、真实播放列表 >35% 安全护栏、以及 `cinema_subtitles.py` GB18030 自动解码与 `.srt` 二分时间轴偏移检索。
5. **影院豆瓣热榜、5 大分区与短剧隔离**：验证 `cinema_curated.py` 在 `PYTEST_CURRENT_TEST` 下零联网返回内置豆瓣与每日新番周历种子，以及 `is_short_drama_item` 自动隔离短剧。
6. **直播 TVBox `.txt` `#genre#`、全球电台与播客 RSS**：验证 `parse_txt_playlist` / `parse_playlist_auto`（多线路 `#` 解析与内网 SSRF 拦截）、`RADIO_COMPANION_CHANNELS` 及 `podcast_rss.parse_podcast_rss`。
7. **无线遥控 2.0、DLNA 护栏、瘦身管家与 SQLite WAL**：验证 `LanRemoteServer` `/api/remote/state` & `/api/remote/action`（PIN 鉴权）、`dlna_cast.discover_dlna_devices` 测试环境零套接字保护、`app_slimmer.scan_storage_footprint` / `purge_ephemeral_caches` 及 `CinemaStore` WAL 模式。
8. **智能增量回归门禁自测**：验证 `smart_test_gate.py` 合成仓库 AST 传递依赖精准选测与 `PassCache` 指纹命中/依赖变更自动失效机制。

## 关键关口模块实测摘要
| 测试模块 | 结果 | 耗时 |
|---|---|---|
| `tests/test_v084_flagship.py` | 8 passed | 4.90s |
| `tests/test_v083_update_and_live.py` | 10 passed | 4.49s |
| `tests/test_v080_flagship.py` | 8 passed | 4.24s |
| `tests/test_cinema_module.py` | 14 passed | 6.32s |
| `tests/test_live_workspace.py` | 16 passed | 10.05s |
| `tests/test_live_fullscreen_window.py` | 12 passed | 19.58s |
| `tests/test_studio_ui.py` | 17 passed | 17.84s |
| `tests/test_v067_studio70.py` | 15 passed | 5.25s |
| `tests/test_v066_studio60.py` | 4 passed | 4.71s |
| `tests/test_studio90_ia_and_motion.py` | 8 passed | 4.34s |
| `tests/test_v021_result_e2e.py` | 9 passed | 18.97s |
| `tests/test_build_environment.py` (cache) | 13 passed | 0.00s |
| `tests/test_contracts_local.py` (cache) | 65 passed | 0.00s |
| `tests/test_v029_resource_direct_selfcheck.py` (cache) | passed | 0.00s |
