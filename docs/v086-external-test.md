# COZONE v0.86.0 外部验收与智能增量回归报告

## 版本与基线信息
- **版本号**：`v0.86.0`（`omnigrab/__init__.py`）
- **基线提交**：`c87106cd448b970a7fbf11381f1914a4ab637bab`（v0.85.0）
- **变更文件数**：32 个受控变更文件（涵盖顶栏极简瘦身与工作台命名归一、2 列 Bento 投喂台、音乐真实封面引擎与底栏逐句歌词、默认无损 FLAC 与防刷屏去重、CNHiFi 自动加载与整词换行、直播默认日本地区与 10 大标准分类、影院 20+ 聚合片源与 4 大垂直分区动态流、专项回归测试与文档）
- **安全与冻结契约检查**：
  - `requirements.lock.txt`（18 项依赖锁）未改动
  - `omnigrab/core/resource_direct_selfcheck.py` 未改动
  - `omnigrab/core/settings.py` 未改动（默认 `ui_accent == "cobalt"` 契约保持不变）
  - 直播 Live Media Playlist 零缓存契约（`Cache-Control: no-store, no-cache`）与 SSRF 逐跳公网校验全面保留

## 智能增量回归门禁（`scripts/smart_test_gate.py`）实测数据
- **运行命令**：
  ```powershell
  python scripts/smart_test_gate.py --workers 24
  ```
- **AST 逆向依赖图筛选结果**：
  - 仓库测试模块总数：**660**
  - 受本次变更影响 + 新增/变更测试 + 核心门禁（`test_build_environment.py`、`test_v029_resource_direct_selfcheck.py`、`test_contracts_local.py`）：**70** 个模块
  - 跳过未触及历史模块：**590** 个模块
- **执行结果与耗时**：
  - 首次全量受影响集并发运行（24 路独立隔离进程）：**69/70 通过，耗时 83.92s**（仅 1 个历史模块 `test_v062_ui_goal.py` 因 v0.86 对齐后的命令面板顺序更新断言）
  - 最终门禁验收：**70/70 通过，0 失败，耗时 11.81s**（69 个指纹未变绿灯模块命中 `.v081-scratch/pytest_pass_cache.json` 以 0.00s 跳过，`test_v062_ui_goal.py` 4/4 全绿）
  - 全量契约回归（`pytest -n 24 -q tests/test_contracts_*.py`）：**1150 passed, 3 skipped, 0 failed，耗时 40.33s**

## v0.86.0 专项回归覆盖（`tests/test_v086_pm_overhaul.py` — 9/9 通过，4.96s）
1. **版本门禁**：验证 `omnigrab.__version__ == "0.86.0"`。
2. **顶栏瘦身、工作台命名归一与全局交互**：验证移除 `"COZONE "` 前缀（`"影院"` / `"直播"` / `"音乐"` / `"采集"`）；`cmd_btn` 与 `bridge_btn` 永久隐藏；`speed_btn` 与 `notify_btn` 空闲/0 未读自动隐藏、活跃/有未读时显现；`OmniBar.input` 在影院/直播/音乐页隐藏、采集页显示；`Ctrl+F` 聚焦影院与音乐搜索框；`_check_network_recovery()` 非阻塞后台探测。
3. **投喂台 2 列 Bento 工作台**：验证 `CapturePage` 去除 `860px` 最大宽度限制、包含左侧控制台与右侧 `live_queue_card` / `recent_done_card` 双卡，并完整保留既有抓取控件与信号。
4. **音乐真实封面、底栏歌词、默认无损 FLAC 与防刷屏去重**：验证 `MusicLibraryStore.get_preferred_quality() == "lossless"`（旧库 `hires` 自动迁移）；`music_artwork.fetch_cover_bytes` 二进制拉取与 SSRF/体积守卫；`FreeMusicHub` 反垃圾去重过滤 `循环`/`翻唱`/`车载` 与歌单唯一标题去重；`MusicHubPage` 独立封面/歌词/音频 Worker、底栏 `bar_lyric_lbl`、`mode_btn` 播放模式切换与 Hi-Res 播放失败自动回退 `lossless`。
5. **CNHiFi 自动加载真实目录与英文整词换行**：验证 `CnHifiStandalonePage` 在 `logged_in=True` 时自动触发线上目录加载、渲染封面并通过 `_wrap_two_lines` 按英文单词边界换行避免断词与裁切。
6. **直播默认日本、下拉地区切换、10 大分类与多国净源扩充**：验证 `LiveHubPage` 隐藏 `_region_bar`、`source_region_combo` 默认选中 `"jp"`（`日本`）、`STANDARD_LIVE_CATEGORIES` 分类归一化、`REGIONAL_VERIFIED_CHANNELS` 覆盖 `jp/tw/hk/kr/us/gb` 扩充源池与 `search_all_catalogs` 跨源检索。
7. **影院 20+ 片源、动态垂直分区与全库零青蓝/AST 审计**：验证 `len(default_cinema_sources()) >= 20`、4 大垂直分区（`documentary/variety/sports/short_drama`）动态加载支持、全部 `omnigrab/gui/studio/*.py` 零青蓝十六进制与 `rgba(34, 211, 238` 残留，以及全库零 `FnWorker` `.finished_ok`/`.failed` 误用。

## 关键关口模块实测摘要
| 测试模块 / 套件 | 结果 | 耗时 |
|---|---|---|
| `tests/test_v086_pm_overhaul.py` | 9 passed | 4.96s |
| `tests/test_contracts_*.py` (`-n 24`) | 1150 passed, 3 skipped | 40.33s |
| `scripts/smart_test_gate.py --workers 24` | 70/70 passed (0 failed) | 83.92s (首跑) / 11.81s (终验) |
| `tests/test_v085_pearl_and_music.py` | 6 passed | 9.21s |
| `tests/test_v084_flagship.py` | 8 passed | 4.94s |
| `tests/test_v083_update_and_live.py` | 10 passed | 4.55s |
| `tests/test_v082_live_experience.py` | 13 passed | 8.81s |
| `tests/test_v081_live_stability.py` | 18 passed | 17.14s |
| `tests/test_v080_flagship.py` | 8 passed | 4.18s |
| `tests/test_cinema_module.py` | 14 passed | 8.98s |
| `tests/test_cnhifi_music_provider.py` | 20 passed | 4.22s |
| `tests/test_live_catalog.py` | 38 passed | 2.03s |
| `tests/test_live_workspace.py` | 16 passed | 18.40s |
| `tests/test_studio_ui.py` | 17 passed | 30.95s |
| `tests/test_v062_ui_goal.py` | 4 passed | 6.30s |
| `tests/test_v029_resource_direct_selfcheck.py` | 4 passed | 1.37s |
| `tests/test_build_environment.py` (cache) | 13 passed | 0.00s |
