# COZONE v0.85.0 外部验收与智能增量回归报告

## 版本与基线信息
- **版本号**：`v0.85.0`（`omnigrab/__init__.py`）
- **基线提交**：`5df00d1912dc9ac59578571ff871588837f9b45d`（v0.84.0）
- **变更文件数**：26 个受控变更文件（涵盖珍珠白灰视觉系统、按需更新门禁、免登录多源音乐引擎与独立 CNHiFi 专区、专项回归测试与文档）
- **安全与冻结契约检查**：
  - `requirements.lock.txt`（18 项依赖锁）未改动
  - `omnigrab/core/resource_direct_selfcheck.py` 未改动
  - `omnigrab/core/settings.py` 默认 `ui_accent == "cobalt"` 契约保持不变
  - 直播 Live Media Playlist 零缓存契约（`Cache-Control: no-store, no-cache`）与 SSRF 逐跳公网校验全面保留

## 智能增量回归门禁（`scripts/smart_test_gate.py`）实测数据
- **运行命令**：
  ```powershell
  python scripts/smart_test_gate.py --workers 24
  ```
- **AST 逆向依赖图筛选结果**：
  - 仓库测试模块总数：**659**
  - 受本次变更影响 + 新增/变更测试 + 核心门禁（`test_build_environment.py`、`test_v029_resource_direct_selfcheck.py`、`test_contracts_local.py`）：**189** 个模块
  - 跳过未触及历史模块：**470** 个模块
- **执行结果与耗时**：
  - 首次全量受影响集并发运行（24 路独立隔离进程）：**186/189 通过，耗时 294.00s**（3 个高争用并发时间窗口敏感历史模块置入低争用复核）
  - 最终低争用复核与门禁验收：**189/189 通过，0 失败，耗时 60.91s**（186 个指纹未变绿灯模块命中 `.v081-scratch/pytest_pass_cache.json` 以 0.00s 跳过，3 个复核模块全绿）
  - 全量契约回归（`pytest -n 24 -q tests/test_contracts_*.py`）：**1150 passed, 3 skipped, 0 failed，耗时 68.14s**

## v0.85.0 专项回归覆盖（`tests/test_v085_pearl_and_music.py` — 6/6 通过，10.44s）
1. **版本门禁**：验证 `omnigrab.__version__ == "0.85.0"`。
2. **按需更新可见性门禁与 Markdown 渲染**：验证 `StudioWindow.app_update_btn.isHidden() == True` 初始隐藏及无更新保持隐藏、仅 `update_available=True` 时显示；验证 `AppUpdateDialog` 在 `update_available=False` 时隐藏并禁用 `btn_install` / `variant_row_widget` / `progress_bar`，在 `True` 时显示启用，且更新日志通过 `QTextBrowser` 渲染 Markdown（无原始 `## ` / `**`）。
3. **珍珠白灰零蓝静态与像素审计**：扫描全部 `omnigrab/gui/studio/*.py` 确认零 `#22d3ee` / `#67e8f9` / `#06b6d4` / `#102429` 青蓝残留；将 `paint_console_hover` 渲染至 `QImage` 验证中性珍珠白铂金像素（`|R - B| <= 12`，零蓝色光晕）。
4. **全库 AST `FnWorker` 与接口契约审计**：遍历 `omnigrab/**/*.py` 确认零 `.finished_ok` / `.failed` 对 `FnWorker` 的错误绑定、零 CNHiFi/Studio `.is_logged_in()` 误调与零 `CinemaStreamProxy` 拼写错误。
5. **免登录音乐引擎与多档音质阶梯**：验证 `FreeMusicHub.featured_cards()`（15 张精选卡）、`search_tracks()`（QQ 优先排序与歌单 URL 自动识别）、`resolve_stream()` 音质降级阶梯（`hires -> lossless -> exhigh -> standard`）与跨源自动回退（`fallback_used=True`）、`MusicLibraryStore` 偏好音质与收藏持久化，以及 `fetch_lyrics_for_track()` `.lrc` 歌词解析与离线安全降级。
6. **离屏音乐馆与独立 CNHiFi 端到端**：离屏实例化 `StudioWindow`，切换至 `"music"` 工作区，验证 4 项音乐导航（`music_discover` / `music_cnhifi` / `music_player` / `music_library`）及 `"music_sources"` 兼容别名、音质档位切换、底栏 `prev_btn` / `play_btn` / `next_btn` 非空矢量 `QIcon` 与有效几何尺寸，并验证 `CnHifiStandalonePage` 音质切换与详情视图打开。

## 关键关口模块实测摘要
| 测试模块 / 套件 | 结果 | 耗时 |
|---|---|---|
| `tests/test_v085_pearl_and_music.py` | 6 passed | 10.44s |
| `tests/test_contracts_*.py` (`-n 24`) | 1150 passed, 3 skipped | 68.14s |
| `scripts/smart_test_gate.py --workers 24` | 189/189 passed (0 failed) | 60.91s (终验) |
| `tests/test_v084_flagship.py` | 8 passed | 13.56s |
| `tests/test_v083_update_and_live.py` | 10 passed | 12.26s |
| `tests/test_v082_live_experience.py` | 13 passed | 13.23s |
| `tests/test_v081_live_stability.py` | 18 passed | 20.35s |
| `tests/test_v080_flagship.py` | 8 passed | 11.83s |
| `tests/test_cinema_module.py` | 14 passed | 13.77s |
| `tests/test_cnhifi_music_provider.py` | 20 passed | 8.14s |
| `tests/test_live_workspace.py` | 16 passed | 26.32s |
| `tests/test_studio_ui.py` | 17 passed | 54.16s |
| `tests/test_v029_resource_direct_selfcheck.py` | 4 passed | 5.35s |
| `tests/test_build_environment.py` (cache) | 13 passed | 0.00s |
