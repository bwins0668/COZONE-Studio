# OmniGrab 下一大轮研发全案（Studio 8.0 / P1–P10 深度规划）

- **基准版本**：`v0.63.0`（Studio 7.0 工作区状态；`omnigrab/__init__.py` 当前 `__version__ = "0.63.0"`）
- **仓库状况**：`git HEAD` 停留在 `e70cfaca`（`v0.52.0`），当前工作区存在约 **230 个已修改文件 + 95 个未跟踪文件（共 325 项）**，涵盖 `omnigrab/gui/studio/`（20 文件）、`omnigrab/core/` 新网盘/工具模块及 `tests/test_v056*` ~ `tests/test_v069*`。
- **规划目标**：围绕 **UI 精修、动效追加、动效流畅性、观赏性、资源来源拓展、功能拓展、用户体验优化、结构优化** 八大维度，构建 **P1 → P10** 可并行推进、可量化验收的下一大轮（Studio 8.0 / `v0.64.0+`）工程路线图。

---

## 一、现状审计结论（基于源码逐行核查的真实问题清单）

### 1. 动效流畅性与 Qt 渲染性能瓶颈（最影响体感丝滑度）
1. **软件阴影叠加几何动画（帧级高斯模糊重算）**
   - `omnigrab/gui/studio/widgets.py:46-53` 的 `attach_elevation()` 直接对动态浮层挂载 `QGraphicsDropShadowEffect`。
   - 受影响控件：`SlideDrawer`（`widgets.py:603`，同时做 `geometry` 动画）、`IntentPopover`（`omnibar.py:42`）、`_ToastItem`（`widgets.py:730`）、`GlobalCommandPalette`（`widgets.py:982`）、`ClipboardBar`（`widgets.py:1306`）、`FloatingActionDock`（`widgets.py:1453`）、`QuickHelpOverlay`（`mini_pill.py:263`）、`StudioOnboardingOverlay`（`mini_pill.py:404`）。在 Qt Widgets 软渲染下每次位移动画都会重算模糊卷积，直接造成抽屉和浮窗掉帧。
2. **现成高精度 `FrameClock` 未接入 Studio**
   - `omnigrab/gui/frame_clock.py` 已实现基于 Windows `time.perf_counter()`（QPC 精度，规避 15.625ms 系统 tick 步进）、自适应刷新率与离屏保护的 `FrameClock` + `MotionPolicy`，但仅旧版 `main_window.py` / `mw_tasks.py` / `workspace_shell.py` 使用，`omnigrab/gui/studio/` **完全未接入**。
   - `omnigrab/gui/studio/page_transfers.py` 退而使用 `50ms` `QTimer`（仅 20fps）在 `_tick_shimmer` 中调用 `self.list_view.viewport().update()`，**重绘整块视口**，无法做到 60/120fps 及单行局部脏矩形更新。
3. **全模型 Reset + 非虚拟化控件销毁重建**
   - `StudioTransferModel.rebuild()`（`page_transfers.py:280-302`）在每次 `tasks_updated` 时调用 `beginResetModel()` 并配合 `refresh()`（`1037-1057`）重算选区，打断滚动惯性、丢弃悬停热点；`StudioLibraryModel`（`page_library.py:140`）筛选切换同样触发 `beginResetModel()`。
   - `TransfersPage` 批量/归档页、`SubscriptionsPage` 订阅格与关键词监控卡片、`AccountsDialog` 账号行、`ControlCenter` 健康探针格均使用循环 `takeAt()` + `deleteLater()` 全量销毁重建控件；且 `StatusBadge._apply()`（`widgets.py:420-428`）逐实例调用 `setStyleSheet()` 触发 Qt QSS 局部重解析。
   - `NetdiskSearchWidget`（`netdisk_search_widget.py:828`）、`ShareFilePickerDialog`（`share_picker_dialog.py:80`）、`WebScrapePickerDialog`（`web_scrape_dialog.py:82`）与嵌入式 `SimpleCollectionWorkspace`（`simple_collection.py:268`，承载音乐/电子书）仍使用 `QTableWidget` + `ResizeToContents` 或逐行 `setCellWidget()`，数据量上升后筛选/排序明显卡顿。
4. **整窗快照抓取 & 布局抖动**
   - `FadeSlideStack.setCurrentIndex`（`motion.py:353-374`）、`WindowThemeVeil.capture_and_run`（`motion.py:235-268`）及 `_LightboxImageStage`（`page_library.py:1252-1259`）同步调用 `widget.grab()` 进行整块像素拷贝，在 4K / HiDPI 下易产生切页首帧卡顿。
   - `StudioWindow._set_rail_collapsed`（`window.py:480-491`）在动画帧内反复调用 `nav_rail.setFixedWidth`，引起右侧整个 `QStackedWidget` 及当页所有子布局每帧重排（Relayout Thrashing）。
5. **伪弹簧曲线与已观察到的视觉/动效缺陷**
   - `motion.py:67-71` 的 `spring_curve()` 使用 `QEasingCurve.OutBack` 冒充弹簧，不支持速度继承与连续打断平滑换向。
   - `DropZoneOverlay.show_over`（`widgets.py:1280-1292`）动画驱动 `_veil_t` 从 `0.0 -> 1.0`，但 `DropZoneOverlay` 未实现使用 `_veil_t` 的 `paintEvent`，拖拽遮罩实际上无渐隐过渡。
   - `FloatingActionDock.set_count_text`（`widgets.py:1468-1476`）在 `setVisible(True)` 后立即读几何体做入场动画（布局尚未定型），且隐藏时无退场动效。
   - `StudioTaskDelegate.paint`（`page_transfers.py:608`）把删除按钮写死 `hovered=False`，`CTA`/`日志` 按钮也缺独立悬停反馈。
   - `MiniFloatingPill`（`mini_pill.py:100`）定义了 `self._tracker` 但未驱动，`_RingGauge` 仅按静态固定刻度绘制进度环。
   - `accounts_overlay.py:31` 存在 `credentials_changed = ...` 占位写法；且 `AccountsDialog`、`WebScrapePickerDialog`、`ShareFilePickerDialog` 未接入统一弹窗入场动效（`DialogRevealFilter`）。

### 2. UI 精修与结构割裂问题
1. **三代 GUI 遗留并存 & 嵌套混用**
   - `app.py:676` 与 `__main__.py:889` 已明确 Studio 为唯一桌面外壳，但 `omnigrab/gui/ui/`（v0.53–v0.54 废弃 V3 实验层，14 个文件）仍留在仓库且被 `test_ui_v053_*` / `test_ui_v054_*` 导入。
   - Studio 内部仍直接挂载老式窗口/对话框：`SniffPage` 将 `MediaCaptureDialog`（`QDialog`）直接嵌进 `StudioCard`；`DiscoverHubPage` 内嵌基于老 `QTableWidget` 的 `ResourceSearchWidget`、`MusicWorkspace`、`EbookWorkspace`；`page_library.py` 依赖旧 `ViewerDialog`（1,222 行）与 `library_dialog.py`（3,136 行）的 `_DuplicatesDialog`。
2. **多文件过度膨胀**：`core/scheduler.py`（4,919 行）、`gui/studio/page_library.py`（2,088 行）、`page_transfers.py`（1,963 行）、`widgets.py`（1,845 行）、`netdisk_search_widget.py`（1,766 行）、`core/library.py`（1,796 行）。
3. **网盘与平台列表“多头硬编码漂移”**：
   - `netdisk_search_models.py:10-15` 已拓展到 **15 大网盘 + BT**（`quark, baidu, aliyun, uc, pan123, lanzou, ctfile, xunlei, cloud189, cloud139, pikpak, gofile, pixeldrain, mediafire, gdrive`），`share_probe.py:41-46`、`browser_bridge.py:355`、`engine_host.py:440` 已完整覆写；
   - 但 `engine_host.py:720`、`page_capture.py:780`、`page_transfers.py:1090,1424,1451`、`window.py:745,786`、`omnibar.py:204` 仍硬编码老 8 网盘；`engine_host.py:1039` `_restore_tasks` 甚至只认 **7 个**老网盘；`page_capture.py:807` 只对 5 网盘提示登录；`page_control_center.py:509,866` 文案仍写死 `"6 源搜网盘"`；`resource_direct_selfcheck.py:24-28` 的 `SUPPORTED_PRODUCT_VERSIONS` 停留在 `"0.55.0"`。
4. **主题与矢量绘制微瑕疵**：`theme.py` 的 `_qss_svg_url` 频繁向 `tempdir/omnigrab_studio_svg` 写入 SVG 文件；`page_library.py` 星标仍绘制文本字符 `"★"` / `"☆"`；`ControlCenter.dirty_bar` 使用生硬的 `.show()/.hide()`。

### 3. 资源来源与功能拓展空间（均在合规边界内）
1. **高价值内置来源被界面强制屏蔽**：
   - `page_discover.py:466-469` 的 `_filtered_inventory()` 在音乐标签下强行过滤 `r.get("provider") == "qingmusic"`，屏蔽了 `aggregation_sources.py` 中已实现且有完整测试覆盖的 **6 个公开音频源**（`commons_music`、`archive_music`、`incompetech_music`、`bilibili_music`、`netease_music`、`ccmixter_music`）；在电子书标签下强行过滤 `r.get("id") != "shuge"`，屏蔽了 `shuge_provider.py`（365 行高完成度古籍高清 PDF 适配器）。
2. **自定义聚合源生态未闭环**：`netdisk_search_adapters.py` 已实现 9 种适配器（含 `rss_atom_web`、`discourse_api`、`github_lanzou`、`custom_json`、`wp_json` 等），但缺健康自动降权熔断、用户订阅包签名/白名单校验导入导出，也尚未接入播客 RSS、DOAB/arXiv/标准 OPDS 2.0 及开源模型/发行版直链聚合预设。
3. **全局指令与队列效率**：`GlobalCommandPalette`（`Ctrl+K`）目前硬编码截断为最多 9 条导航动作（`window.py:855-873`，`widgets.py` `>= 9` 截断）；`TransfersPage` 仅依赖全遮罩弹窗 `SlideDrawer` 查看详情；媒体库与音乐播放条未能跨页面无缝接续。

---

## 二、八大维度映射矩阵

| 维度 | 核心着力阶段 | 关键工程举措 |
|---|---|---|
| **UI 精修** | P3 · P5 · P6 · P9 | Surface 0–3 分层材质规范、统一 crisp SVG 图标、自绘传输/媒体库 Delegate、Sniff 原生重构、Controls 一致化 |
| **动效追加** | P2 · P4 · P9 | 阻尼物理弹簧、微流光局部重绘、数字滚动/骨架溶解、缩略图淡入、Lightbox 胶片居中滚动、悬浮球速度波环、播控辉光 |
| **动效流畅性** | P2 · P5 · P10 | 接入 QPC `FrameClock`、消灭 `QGraphicsDropShadowEffect`+几何动画、增量 Model Diff 替换 `beginResetModel`、`QTableWidget` 全虚拟化、零循环 `setStyleSheet` |
| **观赏性** | P3 · P4 · P9 | 4 主题语义对比度微调、传输卡片微火花线与左色条、封面柔光卡片、`MiniFloatingPill` 精雕、手机端暗夜面板升级 |
| **资源来源拓展** | P7 | 释放 6 个隐藏音频源 + `shuge` 古籍源、统一 15 网盘+BT、自定义源包校验导入、Podcast RSS / DOAB / arXiv / OPDS2 / 开源软件源预设与熔断器 |
| **功能拓展** | P6 · P7 · P8 · P9 | 全能 `Ctrl+K` 语义检索中心、入队前智能体检与去重提示、规则引擎自动整理/解压密码本/FFmpeg 链路、Lightbox 截图对比与文档预览、LAN 成品安全浏览 |
| **用户体验优化** | P1 · P4 · P6 · P7 · P8 | 消除“0 结果”模糊误导、单源失败一键重试、行内缺码直填气泡、Transfers 可折叠右侧详情分栏、自适应 2–4 列订阅网格、全局快捷键一致化 |
| **结构优化** | P1 · P2 · P5 · P10 | 基线 git 提交固化、`platform_groups.py` 单一真相收口、拆分 1,700–4,900 行巨型文件、隔离清理 `gui/ui/` 与旧对话框嵌入、自动化性能回归门禁 |

---

## 三、P1–P10 分阶段详细实施蓝图

### P1 · 基线固化、平台单一真相与显性缺陷清零（结构底座）
- **目标**：解决 325 项工作区漂移、收口全仓 15 网盘/内容平台配置多头漂移，修复已定位低级 Bug，为后续所有 UI/动效改动建立安全快照与 CI 基线。
- **涉及文件**：
  - Git 历史与版本：`omnigrab/__init__.py`、`omnigrab/core/resource_direct_selfcheck.py`（`SUPPORTED_PRODUCT_VERSIONS` 补齐或改为策略校验）
  - 新增：`omnigrab/core/platform_groups.py`（统一导出 `LEGACY_NETDISK_KEYS`、`ALL_NETDISK_KEYS` (15)、`LOGIN_FREE_NETDISK_KEYS`、`PICKABLE_SHARE_KEYS`、`LOGIN_PROMPT_KEYS`、`CONTENT_PLATFORM_KEYS`、`BUILTIN_NETDISK_SOURCE_COUNT` 等唯一常量与能力谓词）
  - 替换硬编码：`omnigrab/gui/studio/engine_host.py`（`:440, :720, :1039`）、`page_capture.py`（`:780, :807`）、`page_transfers.py`（`:1090, :1424, :1451`）、`window.py`（`:745, :786`）、`omnibar.py`（`:204`）、`page_control_center.py`（`:509, :866` 动态读内置源数量，不再写死 `"6 源"`）、`netdisk_search_models.py`（统一 `LOGIN_FREE_PLATFORMS` 与分级策略）
  - Bug 修复：`accounts_overlay.py:31` 修复 `credentials_changed = Signal()` 合法定义；`widgets.py` `DropZoneOverlay` 补齐读 `_veil_t` 的 `paintEvent`；`mini_pill.py:100` 清理或绑定 `_tracker`。
- **关键验收门禁**：
  1. 仓库工作区建立清晰的 Studio 7.0 基线 commit；`git status` 干净后开启 P2+ 分支；
  2. 新增静态契约测试断言 `gui/studio/` 内零残留 7/8 网盘局部硬编码元组；
  3. 跑通现有 `test_v065`~`test_v069` 及全量单测基线无回退。

---

### P2 · 渲染管线重塑与 60fps+ 流畅性底座（动效流畅性 + 性能优化）
- **目标**：彻底清除 Qt Widgets 高延迟渲染反模式，让高刷屏与大队列（1,000+ 任务 / 5,000+ 媒体库条目）在动画期间稳定低帧耗、零全量 Relayout 抖动。
- **涉及文件**：
  - `omnigrab/gui/frame_clock.py`、`omnigrab/gui/studio/motion.py`（新建 Studio 帧调度桥接与真实弹簧 `PhysicsSpring`）
  - `omnigrab/gui/studio/widgets.py`、`omnibar.py`、`mini_pill.py`、`window.py`、`page_transfers.py`、`page_library.py`
- **关键技术改造**：
  1. **Studio 统一接入 QPC `FrameClock`**：窗口级维护单一共享时钟，替代 `TransfersPage._shimmer_timer`（50ms）及其他独立高频率 QTimer。各动效组件仅在可见且活跃时注册回调，并在 callback 内仅调用精确 `update(dirty_rect)`（例如 `TransfersPage` 仅刷新状态为 `RUNNING` 的行矩形）。
  2. **实现真实阻尼谐振物理弹簧 `PhysicsSpring`**：支持 `stiffness`、`damping`、`mass` 参数及当前速度继承，连续点击切换 Tab、抽屉、Pill 时不再重置到终点倒退重放；同步保留 `motion_feel`（`fluid / snappy / reduced`）映射。
  3. **消除 `QGraphicsDropShadowEffect` + 几何动画组合**：引入轻量级矢量软阴影自绘辅助（多圈低 alpha 圆角路径/渐变边距缓存 `QPixmap` 九宫格），从 `SlideDrawer`、`IntentPopover`、`_ToastItem`、`GlobalCommandPalette`、`ClipboardBar`、`FloatingActionDock`、`QuickHelpOverlay`、`StudioOnboardingOverlay` 移除动画态 `QGraphicsDropShadowEffect`。
  4. **数据模型增量 Diff 更新**：改造 `StudioTransferModel.rebuild` 与 `StudioLibraryModel` 刷新逻辑，基于唯一键（`task.id` / `library key`）执行增量 `dataChanged` 与最小范围 `beginInsertRows/beginRemoveRows`，**保留滚动条位置、拖拽状态与行悬停高亮**；`TransfersPage.refresh` 不再 O(N) 全选区重算。
  5. **消灭动画期全量布局抖动与循环 `setStyleSheet`**：
     - `NavRail` 折叠改由固定最小/最大约束配对内部文本透明度退场 + 内容区只收窄一次，避免每帧驱动兄弟 `QStackedWidget` 完整 layout pass；
     - `StatusBadge` / `KpiMetricCard` / `DropZoneOverlay` 取消运行时高频 `setStyleSheet()` 字符串拼接，改用 `QPalette` + `Q_PROPERTY` + `paintEvent` 渲染；
     - `FadeSlideStack` 与 `_LightboxImageStage` 在安全场景使用 `QWidget.render()` 至预分配 `QPixmap` 或透明叠加动画，避免高分屏频繁全尺寸 `.grab()` 阻塞。
- **关键验收门禁**：
  1. 新增 `test_studio_render_budget` 压测：向 `StudioTransferModel` 注入 1,000 条任务并连续触发 20 次进度更新，`beginResetModel` 触发次数 == 0；`FrameClock` 单帧分发均耗时达标且闲置态 active subscriber == 0；
  2. 静态检查断言 `gui/studio/` 动态动画组件不再同时挂载 `QGraphicsDropShadowEffect`；
  3. 离屏 QPA / `reduced_motion=True` 模式下自动退化瞬切，零定时器泄漏。

---

### P3 · 视觉材质精修与控件工业级打磨（UI 精修 + 观赏性）
- **目标**：从“能用的暗色壳”升级为具有精密视觉层次、微高光质感、统一 SVG 语言与清晰信息密度的旗舰桌面客户端。
- **涉及文件**：`omnigrab/gui/studio/theme.py`、`widgets.py`、`page_transfers.py`、`page_library.py`、`omnibar.py`、`mini_pill.py`、`accounts_overlay.py`、`web_scrape_dialog.py`、`share_picker_dialog.py`
- **关键设计项**：
  1. **Surface 0–3 四层材质与 4 主题微调**：重新标定 `obsidian / midnight / alabaster / paper` 在各层级卡片边界对比度（AA+ 文字可读性）、暗色顶部 1px 半透明高光线与浅色极微暖/冷纸质边框，统一圆角家族（外框 14px / 卡片 12px / 控件 8px / 徽章 6px）。
  2. **SVG 渲染内存缓存与全矢量统一**：将 `theme.py` 中 `_qss_svg_url()` 改为按 `(theme, accent)` 哈希增量更新或复用内存像素图标，减少启动磁盘 IO；替换 `page_library.py` 的字符 `"★"/"☆"`、`"新"` 文本标签以及零散旧图标为精确的 HiDPI 矢量 `studio_pixmap`。
  3. **传输卡片 Delegate 精修 (`StudioTaskDelegate`)**：
     - 修复 `hovered=False` 硬编码，通过 `ListView` 鼠标移动事件跟踪行内按钮区域（主 CTA、日志、文件夹定位、删除），实现精确的独立悬停高亮与按下微反馈；
     - 左侧增设 3px 语义状态色条 + 平台圆形徽标；第二行信息区整合“实时速率 · ETA · 大小比 · 内嵌微型实时火花线”。
  4. **统一模态弹窗包装与可及性细节**：`AccountsDialog`、`WebScrapePickerDialog`、`ShareFilePickerDialog`、`AdmissionResults` 全部统一接入 `polish_studio_dialog` + `StudioCard` / `StatusBadge` / `EmptyState` 样式与 `DialogRevealFilter`。
- **关键验收门禁**：
  1. 4 主题 × 6 强调色 × 3 密度 × 4 缩放（288 组组合）生成 QSS 无 Qt 样式警告；
  2. `page_library.py` 委托绘制与 `StudioTaskDelegate` 无 ASCII 装饰符降级，所有图标在 `dpr=1.0/1.5/2.0` 下清晰锐利；
  3. 遍历全部可达 Dialog，100% 通过 `StudioDialogHeader` + `PlainText` + 统一进退场规范检查。

---

### P4 · 全域动效编排与核心视效追加（动效追加 + 观赏性）
- **目标**：在不打扰高效操作的前提下，用可打断、有物理反馈且恪守帧预算的微动效让每个高频路径“有生命力”。
- **涉及文件**：`motion.py`、`widgets.py`、`page_transfers.py`、`page_library.py`、`page_discover.py`、`page_capture.py`、`page_control_center.py`、`omnibar.py`
- **关键动效追加清单**：
  1. **队列区**：`RUNNING` 行进度条局部 60fps+ 微流光 + `AnimatedProgressTracker` 数值丝滑插值（速度、百分比不再每秒跳数字）；新任务入队轻微下滑动入，完成瞬间状态徽章轻弹性变色；`FloatingActionDock` 多选出现/清空双向弹簧滑入退场（先完成布局或固定锚定后再启动画，修正 P1 几何跳变）。
  2. **发现中心**：四源齐搜 (`search_all_tabs`) 时，各 Tab 计数呈现平滑数字递增；`ShimmerSkeleton` 加载态向结果视图切换增加 160ms 交叉淡入，消除冷硬跳切；搜索完成后局部完成指示微脉冲。
  3. **媒体库与 Lightbox**：异步缩略图到齐后触发单格透明度渐入（0 -> 1 over 140ms，不再闪图）；网格卡片 hover 微提亮与角落快速操作按钮淡入；Collection 工具箱使用 `CollapsibleSection` 平滑展开/折叠；Lightbox 底部胶片缩略图切换自动居中平滑滚动。
  4. **输入与全局反馈**：`DropZoneOverlay` 呈现呼吸微发光边框 + 半透明磨砂渐变遮罩；`ToastBanner` 支持“鼠标悬停暂停自动消失倒计时 + 优雅退场折叠”；`ClipboardBar` 增加滑出入场与消失收起动画；`NavRail` 活跃指示器具备流畅跨距滑移感；`ControlCenter.dirty_bar` 改为底部柔和滑入保存条。
- **关键验收门禁**：
  1. 通过受控高刷/节流 `FrameClock` 单元测试验证：所有动效在切换页面/隐藏组件/触发 `reduced_motion` 时立即注销回调，闲置态 0% CPU；
  2. Lightbox 快速连按左右方向键、NavRail 连续快速切换 Tab 时无残影、无旧 Veil 对象残留或崩溃。

---

### P5 · 大体量组件拆解与 Studio 全表/面板虚拟化（结构优化 + 流畅性 + UI 精修）
- **目标**：攻克 Studio 中隐藏最深的旧技术债——把所有阻塞大列表渲染的 `QTableWidget` 改造为虚拟化 `Model/View`，把几个近 2,000 行巨型 UI 文件模块化拆分，拔除内嵌 `QDialog` 的畸形结构。
- **涉及文件**：
  - 虚拟化改造：`netdisk_search_widget.py`（9 列 `QTableWidget` → `NetdiskHitModel` + `QTableView` + 自绘平台/有效度/复制提取码按钮 Delegate）、`share_picker_dialog.py`、`web_scrape_dialog.py`、`simple_collection.py`（嵌入式 `MusicWorkspace` / `EbookWorkspace` 迁移至虚拟化 `QTableView` + 动作委托）
  - 巨型文件拆分（保持对外公开符号 re-export 兼容老测试）：
    - `page_library.py` (2,088 行) → 拆为 `library_model.py`、`library_delegate.py`、`lightbox.py`、`page_library.py`
    - `page_transfers.py` (1,963 行) → 拆为 `transfers_model.py`、`transfers_delegate.py`、`transfers_inspector.py`、`page_transfers.py`
    - `widgets.py` (1,845 行) → 拆为 `widgets_chrome.py`、`widgets_overlays.py`、`widgets_dialogs.py`、`widgets.py` (兼容重导出)
    - `netdisk_search_widget.py` (1,766 行) → 拆为 `netdisk_search_model.py`、`netdisk_sources_dialog.py`、`netdisk_search_widget.py`
  - 卡片池化/布局自适应：`page_subscriptions.py` 创作者网格改为流式自适应列数（2–4 列随视口宽度计算）+ 仅局部增量变更刷新而非全部 `deleteLater()`。
  - 原生改造预备：`page_sniff.py` 移除直接把 `MediaCaptureDialog(QDialog)` 当子 widget 嵌入的黑魔法，抽离 `MediaCapturePanel(QWidget)`，由 `SniffPage` 直接承载、旧弹窗壳按需复用该 Panel。
- **关键验收门禁**：
  1. 向 `NetdiskSearchWidget` 与 `MusicWorkspace` 注入 2,000 条模拟记录，滚动、输入过滤词、勾选操作在主线程无卡顿，视图层不创建千个 `QPushButton` 实例；
  2. 所有拆分模块的既有测试导入路径（`from omnigrab.gui.studio.page_library import ...` 等）保持 100% 向后兼容通过。

---

### P6 · 核心页 UX 跃迁：响应式分栏、全能 `Ctrl+K` 与透明错误恢复（用户体验优化 + 功能拓展）
- **目标**：消除用户日常高频痛点——“弹窗遮挡上下文”、“0 结果盲猜”、“缺码/登录失败中断操作流”、“全局定位慢”。
- **涉及文件**：`window.py`、`widgets.py` (`GlobalCommandPalette`)、`page_transfers.py`（及拆分后 `transfers_inspector.py`）、`page_capture.py`、`page_discover.py`、`page_control_center.py`、`discover_admission.py`
- **关键设计项**：
  1. **队列右侧响应式分栏 Inspector**：宽屏（`>= 1240px`）支持在 `TransfersPage` 固定展开可调节宽度右侧详情面板（选中即切换展示速率小图、子文件清单、错误诊断、`继续/打开/定位` 按钮与日志），窄屏自动切回 `SlideDrawer`。
  2. **队列行内轻量修复**：缺提取码/过期链接/需登录失败项支持直接在卡片/Inspector 内弹出轻量气泡填码或一键发起对应平台登录并自动接续（无需手动重建任务）。
  3. **全局命令面板 `Ctrl+K` 升级**：取消 9 条静态命令硬截断，接入实时异步检索供给器：
     - 普通输入同时模糊匹配：`指令` + `当前/历史任务` + `媒体库条目` + `设置项` + `支持平台文档`；
     - 支持前缀过滤：`@` 搜任务、`#` 搜媒体库、`!` 直达控制中心某个具体开关并高亮滚动定位、`?` 查看平台路由与能力示例、`>` 仅执行命令。
  4. **捕获页与发现页透明交互**：
     - `CapturePage` 增加「入队前智能体检条」：粘贴批量文本后非阻塞提示“识别 X 条（含 N 条已入库重复、M 条失效链接、K 条需提取码）”，提供一键勾选去重/挑选网盘内文件；平台矩阵芯片支持点击插入链接模板或弹出该平台能力详情/登录开关；
     - `DiscoverHubPage` 将 `AdmissionResults` 改造为 Studio 原生精致卡片结果列表；所有失败源区分“需开启代理 / 站点限流 / 超时 / 免登结果被隐藏”并提供一键切换/重试。
  5. **ControlCenter 体验精修**：设置检索高亮匹配字段，支持分段“恢复默认配置”，`dirty_bar` 平滑显隐及快捷键 `Ctrl+S` 保存。
- **关键验收门禁**：
  1. `GlobalCommandPalette` 在混合测试数据下可检索返回并跳转任务/媒体库/设置项（不再受限于 `len >= 9`）；
  2. `TransfersPage` 宽/窄窗口切换时分栏与抽屉模式无缝转换且无状态丢失；
  3. 用户按 `Ctrl+F`、`Space`、`Delete`、`Esc` 全主路径键盘闭环测试通过。

---

### P7 · 资源来源拓展：释放隐藏内置源、15 网盘全生态与自定义订阅包（资源来源拓展 + 合规安全）
- **目标**：在不触碰 DRM、CAPTCHA/WAF 绕过与非授权脚本执行红线的前提下，最大化合法、公开、高命中率的资源覆盖与源稳定性。
- **涉及文件**：`omnigrab/gui/studio/page_discover.py`、`omnigrab/core/aggregation_sources.py`、`omnigrab/core/netdisk_search_store.py`、`netdisk_search_adapters.py`、`netdisk_search_models.py`、`netdisk_source_health.py`、`book_providers.py`、`music_providers.py`、`resource_rules.py`、`omnigrab/resources/resource-catalog-extra.json`、`omnigrab/gui/studio/netdisk_search_widget.py`
- **关键扩展方案**：
  1. **立即释放已开发却被 UI 隐藏的高价值内置源**：
     - 音乐页：解除 `page_discover.py:466-467` 对非 `qingmusic` 的强制隐藏！在音乐工作台顶部增加精致来源筛选胶囊：「快捷听歌（青听曲线）」与「开放/公开免费曲库（`commons_music` / `archive_music` / `incompetech_music` / `bilibili_music` / `netease_music` / `ccmixter_music`）」，明确标注每首歌协议与真实音质（绝不虚标无损）。
     - 电子书页：解除 `page_discover.py:469` 对 `shuge` 的隐藏！释放 `shuge_provider.py` 古籍高清/轻量 PDF 入口，并在源栏明确分类（现代公版书 / 中文古籍 / 开放学术 / 自定 OPDS / Z-Library 账号源）。
  2. **学术与标准开放书籍/音频协议拓展（合规开放源）**：
     - 电子书增补 **DOAB（Directory of Open Access Books）**、**arXiv 公开论文/学术专著 PDF 搜索适配器**，并升级 `opds_provider.py` 兼容 OPDS 1.2 & 基础 OPDS 2.0（含局域网用户自建 Calibre Web / Kavita OPDS 书库测试按钮与校验）；
     - 音频增补 **Podcast Index / 标准 RSS 播客与有声读物搜索源**（解析官方公开 RSS `<enclosure>` 直链 + 章节封面）及公开 CC 音频目录。
  3. **网盘与公开聚合源深化 & 健康熔断器**：
     - 新建 `NetdiskSourceCircuitBreaker`（统计 15 分钟内连续超时/报错/无效链接比例，自动把失活源降权到后序或标黄提示“暂时熔断（可手动重测）”）；
     - 扩充合规公开垂直模板预设（例如 **GitHub Releases + Archive.org + 开源镜像软件直链检索源**、优化 **RSS/Atom/Discourse API** 分页参数与提取码近邻扫描准确度）；
     - 支持「资源订阅包（`.ognetsrc.json` 或受白名单校验的 HTTPS 订阅 URL）一键导入/导出与差分合并」，导入前强制执行 SSRF 校验、规则沙箱语法检查、数量上限（`MAX_SOURCES`）与来源签名/哈希提示。
  4. **磁力扩展源分组与代理透明提示**：对 `resource-catalog.json` / `resource-catalog-extra.json`（总源数上限控制于 `MAX_SOURCES=64`）标记分类与代理依赖标签，搜索前提示未开启代理时自动跳过的源并允许“仅搜直连源 / 经代理并发”。
- **关键验收门禁**：
  1. 发现页音乐/电子书源切换开关工作正常，离线 mock 下 `shuge` 与 6 个开放音乐源均可检索、列选项并入队；
  2. 源包导入测试覆盖恶意内网 URL（SSRF 拒绝）、超长字段、重复 ID 合并与失效源熔断降权；
  3. 严守安全红线测试：无任何 `eval`/动态 JS 注入外部站提取，不绕过任何付费/验证码机制。

---

### P8 · 核心功能拓展（一）：规则自动化流水线、智能密码本与后处理链路（功能拓展 + 用户体验优化）
- **目标**：把 OmniGrab 从“把文件下下来”推进到“自动按你的规则整理好、解开、转成你要的最终格式并去重入库”。
- **涉及文件**：`omnigrab/core/post_process.py`、`archive_extract.py`、`dedup_scanner.py`、`keyword_watch.py`、`settings.py`；新增 `omnigrab/core/automation_rules.py`；GUI 对接 `page_transfers.py`、`page_subscriptions.py`、`page_control_center.py`
- **关键功能**：
  1. **规则引擎 (`automation_rules.py`)**：支持用户配置 `IF (平台 / 标题或路径正则 / 扩展名 / 文件大小区间) THEN (归档到指定子目录模板 / 自动附加媒体库标签 / 自动解压 / 执行 FFmpeg 后处理 preset)`；规则执行过程写入任务结果历史并支持“模拟预览（Dry-run）”。
  2. **解压智能密码本 (`archive_extract.py` 增强)**：
     - 任务创建时自动从粘贴全文/网页/搜索命中记录绑定的 `unpack_password` 传入任务元数据（`TaskSpec` 或安全本地索引，脱敏存储）；
     - 集成用户“常用密码本”与最近解压成功密码候选项，失败时按有限安全次数轮询并允许在队列失败气泡中补填一键重新解压。
  3. **FFmpeg 链式后处理管线 (`post_process.py` 增强)**：支持转封装 MP4/MKV、提取纯净音频（MP3/FLAC/M4A）并保留封面+元数据标签（标题/歌手/专辑）、合并外挂字幕，并在 `TransfersPage` 任务行展示“下载中 → 后处理（解压/混流）→ 完成”分阶段状态指示。
  4. **关键词追踪升级 (`keyword_watch.py`)**：订阅页的网盘关键词追更支持配置“仅追踪新出现/特定大小范围/免登优先”，发现命中后通过 `ToastBanner` + 系统托盘通知并可一键入队。
- **关键验收门禁**：
  1. 自动化规则 Dry-run 与真实触发路径单元测试完整覆盖，规则冲突按优先级确定性执行；
  2. 带解压密码压缩包“端到端粘贴（链接+解压码）→ 下载 → 自动解压 → 入库记录验证”通过真实回归测试；
  3. FFmpeg 与 7z 工具缺失时优雅降级并精准提示跳转控制中心 toolchain 指引。

---

### P9 · 核心功能拓展（二）：全局播控联动、Lightbox 深度工作流与无线/扩展协同（功能拓展 + 动效 + 观赏性）
- **目标**：打通音乐播放、本地阅读/预览、悬浮微件、浏览器扩展与手机遥控台之间的体验断层。
- **涉及文件**：`mini_pill.py`、`music_player.py`、`window.py`（`MiniNowPlayingCard`）、`page_library.py`（拆分后的 `lightbox.py`）、`page_sniff.py`、`omnigrab/core/lan_remote.py`、`browser_bridge.py`
- **关键功能**：
  1. **跨页全局音乐播控**：将 `MusicWorkspace.player`（`MusicPlayerBar`）状态双向同步至左下角 `MiniNowPlayingCard` 与桌面胶囊 `MiniFloatingPill`——切到传输页、媒体库或桌面最小化时均可一键上/下一首、暂停与直观查看封面微光。
  2. **悬浮胶囊 `MiniFloatingPill` 焕新**：修复并驱动 `_RingGauge` 动态平滑进度弧（以最近/总活跃进度与实时速率脉冲绘制）与轻量速率微线；支持屏幕边缘磁吸停靠及鼠标悬停展开最近 3 条活跃任务极速预览菜单。
  3. **Lightbox 与媒体库深度增强**：
     - 视频/音频播放补充快捷键（`J/K/L` 快退暂停快进、`S` 当前帧高清截图直接收进媒体库、`C` 复制路径）；
     - 轻量化文档与书籍阅读预览（内置 TXT/Markdown/EPUB 章节目录快速浏览卡片，PDF 首页元数据预览，不重造重型阅读器）；
     - 双图并排对比视图（从去重面板/多选两图直接呼出左右对照删除低分辨率副本）。
  4. **`SniffPage` 原生重塑 + 扩展协同**：移除 `QDialog`-in-`StudioCard` 结构，改为原生自适应卡片式媒体嗅探流面板 + 左侧“伴侣扩展状态仪表”（显示 `127.0.0.1:19765` 心跳、最近接管 10 条历史、一键刷新扩展目录）。
  5. **手机遥控 `LanRemoteServer` 升级 (`lan_remote.py`)**：前端响应式页升级至 15 网盘色彩图标与免登优先过滤开关，任务列表由全量刷新改为增量渲染，并可选开启只读 `out_dir` 安全成品直传手机下载/在线播放（受 PIN + 路径穿越严格防护）。
- **关键验收门禁**：
  1. 音乐跨页切歌/悬浮胶囊暂停/恢复实时同步，无重复音轨或对象销毁野指针；
  2. Lightbox 截图保存正确写入 `Library` 索引并带缩略图淡入；
  3. `LanRemoteServer` 与 `BrowserBridgeServer` 安全测试覆盖越权 PIN、路径穿越 `..`、畸形 JSON 与私有字段脱敏（禁止泄漏敏感 Cookie）。

---

### P10 · 性能守门、遗留代码正式收口、外部实机闭环与发布（结构优化 + 交付）
- **目标**：收尾全部历史债，执行与人类外测等价的打包隔离验证，交付可安心签发版本的 Studio 8.0。
- **涉及工作**：
  1. **拆分 `core/scheduler.py`（4,919 行）**：保持对外 `Scheduler`/`TaskState`/`DONE` 等公开契约不变，拆分出：任务状态与事件机、SQLite/JSON 持久化层、并发工作池与冷却限流策略。
  2. **遗留 GUI 层安全退场**：确认 `omnigrab/gui/ui/`（14 文件 V3 试验层）已无运行时引用；在将 `test_ui_v053_*` / `test_ui_v054_*` 等有效领域契约迁入 `test_studio80_*` 后归档或清理 `gui/ui/`，并逐步剥离不再被 Studio 引用的 `main_window.py` / `mw_*.py` 巨型耦合链，瘦身软件包体积与维护面。
  3. **自动化视觉与流畅度基准测试套**：新增 `test_studio80_perf_motion.py`，覆盖大队列无 Reset、FrameClock 活跃态严格回收、主题热切无泄漏、15 网盘全路径端到端 Mock 跑通、零 QSS 解析错误。
  4. **打包与 `--test-profile` 独立外测闭环**：
     - 同步更新 `omnigrab/__init__.py`、`resource_direct_selfcheck.py` 等版本相关校验清单；
     - 运行全量 pytest（参考工具环境：`F:\og-studio70-validation312\Scripts\python.exe`）；
     - 离线执行 `build.ps1`（Full + Lite）与 `--native-probe js` 隔离探测；
     - 更新 `docs/v064-external-test.md`（升级至目标版本号）、生成便携压缩包与 `SHA256SUMS.txt`、更新桌面 `OmniGrab 最新版.lnk` 并完成目标路径回读校验。

---

## 四、依赖图与并行波次规划

```mermaid
flowchart LR
    P1["P1 基线固化与单一真相"] --> P2["P2 QPC FrameClock 与流畅性底座"]
    P1 --> P5["P5 巨型文件拆分与表视图虚拟化"]
    P1 --> P7["P7 资源来源拓展与健康熔断"]
    P2 --> P3["P3 Surface材质精修与Delegate重制"]
    P3 --> P4["P4 全域动效编排与视效追加"]
    P2 --> P4
    P5 --> P6["P6 响应式分栏与全能Ctrl+K体验跃迁"]
    P3 --> P6
    P4 --> P9["P9 全局播控/胶囊/Lightbox/Sniff联动"]
    P6 --> P9
    P7 --> P8["P8 规则自动化/密码本/FFmpeg流水线"]
    P4 --> P10["P10 性能守门/旧层收口/打包交付"]
    P8 --> P10
    P9 --> P10
```

- **Wave 1（地基与真相）**：先完成 **P1**，立刻解锁多路并行；
- **Wave 2（双核并发）**：Track A（**P2 → P3 → P4** 渲染与视觉动效引擎）与 Track B（**P5** 架构拆解与虚拟化）、Track C（**P7** 资源拓展与适配）三路高度解耦可并行推进；
- **Wave 3（体验与功能合龙）**：**P6**（UX 跃迁，汇聚 P3/P5）、**P8**（规则后处理流水线，基于 P7 元数据与 P1 单一真相）、**P9**（播控/预览/协同联动，汇聚 P4/P6）；
- **Wave 4（收官交付）**：**P10**（`scheduler.py` 拆解、旧层清理、压测、打包与 `--test-profile` 实机冒烟）。

---

## 五、不可逾越的工程与合规红线（交付必查）

1. **法律与内容安全红线**：绝不绕过 DRM、付费墙、人机验证/CAPTCHA、Cloudflare Turnstile/JS WAF 挑战；绝不从 AGPL/非兼容项目直接复制代码；不内置私有盗版脚本或隐秘外传用户凭据，所有诊断日志/错误详情严守凭据脱敏与 `Qt.PlainText`（防富文本/HTML 注入）。
2. **UI 安全与性能红线**：动画不得依赖 `QGraphicsDropShadowEffect` + 几何变动同步重绘；禁止在高频刷新或卡片网格重建中使用无防抖的全量 `deleteLater()` 循环与逐控件 `setStyleSheet()`；`FrameClock` 及所有 `QTimer` 必须在离屏测试及 `reduced_motion=True` 环境下安全停泊、窗口关闭时无悬挂线程或泄漏。
3. **兼容性与测试纪律**：所有新老文件迁移保持关键公开类与测试契约等价通过，任何版本自检/外部隔离测试（`--test-profile`）与真实配置目录（`%APPDATA%\OmniGrab`）完全物理隔离。
